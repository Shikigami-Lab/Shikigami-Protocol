"""End-to-end host contracts with real streams, control files and a fake model."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch, AsyncMock

from src.core.session import Session
from src.memory.engine import EngineRegistry
from src.memory.long_term_store import fact_action_revision
from src.memory.memory_manager import MemoryManager
from src.memory.v3.turns import TurnLedger
from src.memory.v3.host import process, capture, memory_read, is_v3


class HostLifecycle(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "profiles" / "studio"
        self.session = Session("studio", "studio", "Studio", str(self.root))
        self.addCleanup(self.session.shutdown)
        self.chat = self.session.conversation_store
        self.ledger = TurnLedger(self.chat)
        registry = EngineRegistry(self.root, "studio")
        initial = registry.ensure()
        self.version = registry.activate(initial, "v3", "b" * 32)
        self.cfg = {"enabled": True, "vector_enabled": False, "allow_forget": True}
        self.manager = MemoryManager("studio", str(self.root), self.cfg)
        self.addCleanup(self.manager.shutdown)
        self.card = {"profile_id": "studio", "base_prompt": "Inspect ceramic tiles.", "memory_config": self.cfg}
        self.app = NS(state=NS(memory_managers={"studio":self.manager}, config=NS(),
                                session_manager=NS(get_by_id=lambda p: self.session)))
        self.enterContext(patch("src.config.profile_loader.ProfileLoader.load", return_value=self.card))

    def turn(self, text):
        attempt = self.ledger.accept("single", [self.ledger.instance],
                                     str(self.chat.memory_tail_id()), {"message":text})
        self.chat.append("user", text, turn=attempt)
        self.chat.append("assistant", "Noted.", turn=attempt, speaker="studio", final_status="completed")

    async def apply(self, op, *, reason="manual"):
        async def decide(work, context):
            key, row = next((k, v) for k, v in work["rows"].items() if v["role"]=="user")
            choice = dict(op, evidence=[key], quote=row["content"]) if op else None
            return {"operations": [choice] if choice else []}
        result = await process(self.app, self.session, reason=reason, decide=decide)
        self.assertEqual(result["status"], "completed", result)

    async def test_state_update_reinforce_and_forget_in_correct_profile(self):
        self.turn("I prefer matte glaze.")
        await self.apply(dict(op="add", content="I prefer matte glaze.", category="preference",topic="Tile glaze"))
        fact, = self.manager.facts.get_active()
        self.assertTrue(is_v3(self.manager))
        self.assertFalse((self.root/"long_term_facts.json").exists())
        self.turn("I still prefer matte glaze.")
        await self.apply(dict(op="reinforce",id=fact.id,expected_revision=fact_action_revision(fact)))
        reinforced, = self.manager.facts.get_active()
        self.assertEqual(reinforced.id, fact.id)
        self.turn("I prefer a glossy finish now.")
        await self.apply(dict(op="update",id=fact.id,expected_revision=fact_action_revision(reinforced),
                              content="I prefer a glossy finish now."))
        updated, = self.manager.facts.get_active()
        self.assertEqual(updated.id, fact.id)
        self.assertIn("glossy", updated.content)
        self.assertIn("glossy", str(memory_read(self.manager, self.session, {"name":"memory_search","query":updated.id})))
        self.assertNotIn("matte", str(memory_read(self.manager, self.session, {"name":"memory_search","query":"matte"})))
        self.turn("Forget my preference for a glossy finish.")
        await self.apply(dict(op="forget",id=fact.id,expected_revision=fact_action_revision(updated)))
        self.assertFalse(self.manager.facts.get_active())
        self.assertFalse(memory_read(self.manager, self.session, {"name":"memory_search","query":updated.id})["items"])
        self.assertEqual(len(self.chat.get_all()),8)

    async def test_reset_freezes_source_not_next_turn(self):
        self.turn("Initial batch")
        work = capture(self.manager,self.session,self.app,self.card,reason="reset")
        self.chat.reset_context()
        self.turn("Subsequent batch")
        seen = []
        async def observe(job, context):
            seen.append([r["content"] for r in job["rows"].values() if r["role"]=="user"])
            return {"operations":[]}
        for frozen in (work, None):
            result = await process(self.app,self.session,reason="manual",decide=observe,work=frozen)
            self.assertEqual(result["status"],"completed",result)
        self.assertEqual(seen, [["Initial batch"],["Subsequent batch"]])
        self.assertFalse(self.manager.facts.get_all())

    async def test_model_reads_evidence_persists_correction_and_survives_reopening(self):
        import json
        import httpx
        from src.memory.v3.budget import BudgetLedger, Limits
        env = self.app.state
        env.config = NS(get_active_llm_preset=lambda:dict(model="test", type="openai_compat",
                        base_url="https://unit.invalid/v1", api_key="fixture"))
        ledger = BudgetLedger(self.root / "billing.db", Limits(global_calls=3), strict=False)
        sent = []
        def reply(request):
            messages = json.loads(request.content)["messages"]
            materials = json.loads(messages[-1]["content"])
            sent.append(messages)
            ref, row = next((k, v) for k, v in materials["rows"].items() if v["role"] == "user")
            op = dict(evidence=[ref], quote=row["content"], content=row["content"], topic="Surface")
            if len(sent) == 1:
                body = {"operations":[dict(op,op="add",kind="stable",category="preference")]}
            elif len(sent) == 2:
                body = {"operations":[], "reads":[{"name":"memory_search","query":self.manager.facts.get_active()[0].id}]}
            else:
                found = materials["context"]["reads"][0]["items"][0]
                body = {"operations":[dict(op,op="update",id=found["id"],expected_revision=found["revision"])]}
            return httpx.Response(200,json={
                "id":request.headers["x-attempt-id"],"model":"test",
                "choices":[{"message":{"content":json.dumps(body)}}],
                "usage":{"prompt_tokens":60, "completion_tokens":20, "total_tokens":80}})
        self.turn("I prefer cobalt.")
        for index in range(2):
            result = await process(self.app,self.session,reason="manual",ledger=ledger,
                                   transport=httpx.MockTransport(reply))
            self.assertEqual(result["status"],"completed",result)
            if index == 0:
                self.turn("I now prefer ivory.")
        self.assertEqual(len(sent), 3)
        self.assertEqual(len(ledger.rows()), 3)
        self.assertIn(self.card["base_prompt"], str(sent[0]))
        with self.manager.facts.transaction() as db:
            jobs = db.execute('SELECT template_id, finished_at FROM runner_jobs').fetchall()
        self.assertEqual(len(jobs), 2)
        self.assertTrue(all(len(row[0]) == 64 and row[1] > 0 for row in jobs))
        again = MemoryManager("studio", str(self.root), self.cfg)
        self.addCleanup(again.shutdown)
        item, = again.facts.get_active()
        self.assertIn("ivory",item.content)
        self.assertIn("cobalt",str(item.versions))

    async def test_failed_request_does_not_retry_on_periodic_ticks(self):
        self.manager._cfg["v3_force_turns"] = 1
        self.manager._cfg["v3_min_turns"] = 1
        self.turn("Trial order")
        fail = AsyncMock(side_effect=RuntimeError("test"))
        first = await process(self.app,self.session,decide=fail)
        self.assertEqual(first["status"], "failed")
        for _ in range(2):
            await process(self.app,self.session,decide=fail)
        self.assertEqual(fail.await_count, 1)

    async def test_timeout_is_not_retried_by_reset_reflection_or_manual_reentry(self):
        self.turn("Do not send twice.")
        fail = AsyncMock(side_effect=TimeoutError())
        first = await process(self.app, self.session, reason="manual", decide=fail)
        self.assertEqual(first["status"], "interrupted")
        for reason in ("auto","reset","reflection","daily","manual","commitment"):
            retry = await process(self.app, self.session, reason=reason, decide=fail)
            self.assertIn(retry["status"], ("idle","interrupted"))
        self.assertEqual(fail.await_count,1)

    async def test_last_send_fence_checks_actual_profile_and_lease(self):
        self.turn("Check access")
        states = []
        async def probe(work, context):
            check = work["_admit_send"]
            states.append(check())
            with self.manager.facts.transaction() as db:
                db.execute("UPDATE runner_lease SET expires=0")
            states.append(check())
            return {"operations":[]}
        await process(self.app, self.session, reason="manual", decide=probe)
        self.assertEqual(states, [True, False])

    async def test_reset_queued_before_disconnect_cannot_replay_a_paid_attempt(self):
        from src.memory.v3.transport import SendError
        self.turn("Delayed job")
        queued = []
        async def disconnect(*args):
            queued.append(capture(self.manager,self.session,self.app,self.card,reason="reset"))
            raise SendError("network_error")
        callback = AsyncMock(side_effect=disconnect)
        result = await process(self.app,self.session,reason="manual",decide=callback)
        self.assertEqual(result["status"],"failed")
        self.assertTrue(queued[0])
        replay = await process(self.app,self.session,reason="reset",work=queued[0],decide=callback)
        self.assertEqual(callback.await_count,1)
        self.assertEqual(replay["status"],"failed")

    async def test_remaining_work_and_revocation_during_send(self):
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: True)
        self.manager._cfg.update(v3_min_turns=1, v3_force_turns=1, v3_mandate_page_size=1)
        current = [{"id":str(i), "version":1} for i in range(3)]
        self.enterContext(patch("src.memory.v3.host.get_mandates",
                                side_effect=lambda *args: [dict(x) for x in current]))
        self.turn("A sample for all three.")
        observed = []

        async def respond(work, context):
            observed.append(work["mandates"][0]["id"])
            if len(observed) == 1:
                current.pop(0)
            return {"operations":[dict(op="skip_tracking", commitment_id=t["id"], version=t["version"],
                                        reason="unrelated") for t in work["mandates"]]}

        first = await process(self.app,self.session,decide=respond)
        self.assertIn(first["status"], ("cancelled","conflict"))
        second = await process(self.app,self.session,decide=respond)
        self.assertEqual(second["status"], "partial", second)
        self.assertEqual(second["uncovered"], 1)
        last = await process(self.app,self.session,decide=respond)
        self.assertEqual((last["status"],last["uncovered"]), ("completed",0))
        self.assertEqual(observed,["0","1","2"])

    async def test_reset_and_recall_refuse_restricted_evidence(self):
        from src.memory.source_policy import SourcePolicy
        self.turn("Quoted phrase")
        q = {"name": "history_search", "query":"single:1"}
        self.assertIn("Quoted", str(memory_read(self.manager,self.session,q)))
        SourcePolicy(self.root).restrict("single", 1, "deny_model")
        self.assertNotIn("Quoted", str(memory_read(self.manager,self.session,q)))

    async def test_denied_source_blocks_fact_topic_and_next_prompt(self):
        from src.memory.source_policy import SourcePolicy
        from src.memory.v3.decision import _materials
        from datetime import datetime
        note = "The rare slip is coral-trace."
        self.turn(note)
        await self.apply(dict(op="add",content=note,topic="Ceramic method"))
        req = {"name":"memory_search","query":self.manager.facts.get_active()[0].id}
        self.assertIn("coral-trace",str(memory_read(self.manager,self.session,req)))
        SourcePolicy(self.root).restrict("single",1,"deny_model")
        self.assertNotIn("coral-trace",str(memory_read(self.manager,self.session,req)))
        self.assertNotIn("Ceramic method",str(memory_read(self.manager,self.session,
            {"name":"topic_read","query":"Ceramic method"})))
        self.turn("Where is the coral detail?")
        batch = capture(self.manager,self.session,self.app,self.card,reason="manual")
        data = _materials(self.manager,self.card,batch,{},datetime.now().astimezone(), None)
        self.assertNotIn("coral-trace",str(data))
        self.assertNotIn("Ceramic method",str(data))

    async def test_repeated_observations_remain_independent_after_consolidation(self):
        from src.memory.v3 import topics
        for text in ("2024-01-01 First inspection of tile 4.", "2024-01-01 Another inspection of tile 4."):
            self.turn(text)
            await self.apply(dict(op="add",content=text,kind="event",event_status="completed",
                                  event_date="2024-01-01",date_basis="explicit",topic="Inspection",activity="check"))
        before = self.manager.facts.get_active()
        self.assertEqual(len(before),2)
        self.turn("Both inspections were completed.")
        await self.apply(dict(op="consolidate",content="Two inspections.",
                              member_ids=[f.id for f in before],
                              member_revisions={f.id:fact_action_revision(f) for f in before}))
        with self.manager.facts.transaction() as db:
            view = topics.directory(db)
        self.assertIn("Two inspections", str(view))
        self.assertEqual(len(self.manager.facts.get_all()),2)
        self.assertEqual(len(self.manager.facts.get_active()),0)

    async def test_legacy_triggers_excluded_and_idle_requires_no_provider(self):
        from src.api import chat
        from src.core import daily_memory_job
        pending = AsyncMock(return_value={"status":"idle"})
        with patch.object(self.manager, "auto_extract", new_callable=AsyncMock) as old, \
             patch("src.memory.v3.host.process", pending):
            chat._fire_memory_tasks(self.session, self.chat, self.app)
            chat._fire_portrait_burst_check(self.session, self.app)
            chat._fire_persona_evolution_check(self.session, self.app)
            await asyncio.sleep(0)
            old.assert_not_called()
            self.assertTrue(pending.called)
        with patch("src.memory.v3.decision.make_decider") as provider:
            result = await process(self.app,self.session)
            self.assertEqual(result["status"],"idle")
            provider.assert_not_called()

    async def test_chat_entry_to_budget_transport_and_exactly_one_authoritative_change(self):
        import json
        import httpx
        from src.api import chat
        from src.memory.v3.budget import BudgetLedger, Limits
        from src.memory.v3 import decision

        self.manager._cfg.update(v3_min_turns=1, v3_force_turns=1, vector_enabled=False)
        self.app.state.config = NS(get_active_llm_preset=lambda: dict(
            model="fixture", api_key="fake", base_url="https://unit.invalid/v1"))
        ledger = BudgetLedger(self.root / "control-cost.db", Limits(global_calls=1), strict=False)
        observed = []
        async def answer(messages):
            yield "Reply."
        def respond(request):
            data = json.loads(json.loads(request.content)["messages"][-1]["content"])
            observed.append([r["role"] for r in data["rows"].values()])
            ref, row = next((k, v) for k, v in data["rows"].items() if v["role"] == "user")
            reply = dict(operations=[dict(op="add", content=row["content"], kind="stable",
                                         topic="Surface", evidence=[ref], quote=row["content"])])
            return httpx.Response(200, json={"usage":{"prompt_tokens":130, "completion_tokens":15},
                "choices":[{"message":{"content":json.dumps(reply)}}]})
        make = decision.make_decider
        self.enterContext(patch("src.memory.v3.host._ledger", return_value=ledger))
        self.enterContext(patch.object(decision, "make_decider", side_effect=lambda m, p, a, l, **kw:
            make(m,p,a,l,transport=httpx.MockTransport(respond))))
        self.enterContext(patch.object(chat,"get_provider",return_value=NS(stream_chat=answer)))
        self.enterContext(patch.object(chat,"get_effective_max_history_turns",return_value=5))
        self.enterContext(patch.object(chat,"build_messages",return_value=[{"role":"user","content":"Request"}]))
        self.enterContext(patch("src.core.broadcast.broadcast.push"))
        self.enterContext(patch.object(self.manager, "auto_extract",side_effect=AssertionError("duplicate")))
        for name in ("log_chat_request", "log_llm_call", "log_llm_response"):
            self.enterContext(patch.object(chat, name))
        body = chat.ChatRequest(session_id="studio",message="I favor opaque surfaces.",request_id="receipt")
        for _ in range(2):
            stream = await chat.chat_endpoint(NS(app=self.app),body)
            frames = [json.loads(frame[6:]) async for frame in stream.body_iterator]
            self.assertTrue(frames[-1].get("done"),frames)
            self.assertNotIn("error",frames[-1])
            await asyncio.gather(*list(self.app.state.memory_v3_tasks.values()))
        self.assertEqual(observed,[["user","assistant"]])
        self.assertEqual(len(ledger.rows()),1)
        self.assertEqual(len(self.chat.get_all()),2)
        self.assertEqual([f.content for f in self.manager.facts.get_active()],[body.message])

    async def test_cross_generation_rejects_stale_completion(self):
        self.turn("This batch is retired.")
        async def switch(work, context):
            self.manager.engine_registry.activate(self.version,"classic","legacy")
            return {"operations":[{"op":"add","content":"wrong engine"}]}
        result = await process(self.app,self.session,reason="manual",decide=switch)
        self.assertIn(result["status"],("cancelled","conflict","interrupted"))
        self.assertFalse((self.root/"long_term_facts.json").exists())

    async def test_revoke_prior_evidence_during_second_request(self):
        from src.memory.source_policy import SourcePolicy
        self.turn("The sample is violet.")
        await self.apply({"op":"add","content":"The sample is violet.","topic":"Color"})
        self.turn("Use the sample.")
        async def decide(work, context):
            if not context["reads"]:
                return {"operations":[],"reads":[{"name":"memory_search","query":self.manager.facts.get_active()[0].id}]}
            self.assertIn("violet",str(context["reads"]))
            SourcePolicy(self.root).restrict("single",1,"deny_model")
            return {"operations":[]}
        outcome = await process(self.app, self.session, reason="manual", decide=decide)
        self.assertIn(outcome["status"], ("conflict", "cancelled"))

    def test_external_actions_not_available_to_internal_reader(self):
        for name in ("bash","web_search","edit","skill_view","read_file"):
            with self.assertRaises(ValueError):
                memory_read(self.manager,self.session,{"name":name, "query":"sample"})

    async def test_reflection_schema_has_a_separate_opt_in(self):
        from src.core.reflection import _parse_reflection_response
        for raw, expected in [('true', True), ('"true"', False), ('false', False)]:
            thought = await _parse_reflection_response(
                '{"thought":"Recall recent materials","memory_review":' + raw + '}')
            self.assertEqual(thought.get("memory_review"), expected)

    async def test_scheduled_maintenance_routes_once_without_old_judges(self):
        from src.core import daily_memory_job as jobs
        self.app.state.session_manager.list_sessions = lambda: [self.session]
        with patch.object(jobs, "_run_daily_curation", new_callable=AsyncMock) as old, \
             patch.object(jobs, "run_portrait_refresh_for_profile", new_callable=AsyncMock) as portrait, \
             patch("src.memory.v3.host.process", new_callable=AsyncMock, return_value={"status":"idle"}) as check:
            await jobs._run_scheduled_curation(self.session, self.app)
            await jobs.run_daily_for_profile("studio", "2030-01-01", self.app)
            old.assert_not_awaited()
            portrait.assert_not_awaited()
            self.assertEqual([a.kwargs["reason"] for a in check.await_args_list], ["auto", "daily"])
