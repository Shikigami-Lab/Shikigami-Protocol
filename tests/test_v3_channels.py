"""A single withdrawal must apply to every automatic consumer."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from src.commands.fact_cmds import handle_list
from src.commands.memory_cmds import handle_recall
from src.core.session import Session
from src.memory.engine import EngineRegistry
from src.memory.long_term_store import fact_action_revision
from src.memory.memory_manager import MemoryManager
from src.memory.source_policy import SourcePolicy
from src.memory.v3.host import process, memory_read
from src.memory.v3.turns import TurnLedger
from src.prompt import pipeline
from src.prompt.segment_config import SegmentConfig
from src.prompt.segments.long_term_facts import LongTermFactsSegment


class Channels(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = self.enterContext(TemporaryDirectory())
        self.root = Path(self.temp) / "profiles" / "example"
        self.session = Session("example","example","Example",str(self.root))
        self.addCleanup(self.session.shutdown)
        self.chat = self.session.conversation_store
        self.ledger = TurnLedger(self.chat)
        registry = EngineRegistry(self.root,"example")
        registry.activate(registry.ensure(),"v3","d"*32)
        cfg = dict(enabled=True,allow_forget=True,vector_enabled=False)
        self.manager = MemoryManager("example",str(self.root),cfg)
        self.addCleanup(self.manager.shutdown)
        self.app = NS(state=NS(config=NS(get_memory_config=lambda:cfg),
                               memory_managers={"example": self.manager},
                               session_manager=NS(get_by_id=lambda _: self.session)))
        card = {"profile_id":"example","memory_config":cfg}
        self.enterContext(patch("src.config.profile_loader.ProfileLoader.load",return_value=card))
        self.enterContext(patch.object(pipeline,"get_registered",return_value=[LongTermFactsSegment]))
        self.enterContext(patch.object(pipeline,"load_segment_config",return_value=SegmentConfig()))
        self.enterContext(patch.object(pipeline,"_segment_instances",{}))

    async def change(self, text, **op):
        attempt = self.ledger.accept("single",[self.ledger.instance],None,{"message":text})
        mid = self.chat.append("user",text,turn=attempt)
        self.chat.append("assistant","Recorded.",turn=attempt,speaker="example",final_status="completed")
        async def decide(work, context):
            ref = next(key for key, row in work["rows"].items() if row["id"]==mid)
            return {"operations":[dict(op,quote=text,evidence=[ref])]}
        result = await process(self.app,self.session,reason="manual",decide=decide)
        self.assertEqual(result["status"],"completed",result)
        return mid

    async def snapshot(self):
        query = "violet"
        m = self.manager
        # Controlled semantic hit; authorization must still be checked by every caller.
        m._cfg.update(vector_enabled=True, embedding=dict(provider="local", local_model="fixture"))
        ids = [f.id for f in m.facts.get_all()]
        self.enterContext(patch("src.memory.v3.vectors.recall_hits", return_value=(ids, [])))
        self.enterContext(patch("src.memory.v3.vectors.hits", return_value=ids))
        messages = pipeline.build_messages(self.session,query,self.chat,app=self.app)
        return dict(
            chat=json.dumps(messages,ensure_ascii=False),
            reflection=str(m.get_reflection_context_facts(query=query,min_weight=0)),
            listed=(await handle_list("all",self.session,self.app)).context_for_llm,
            recalled=(await handle_recall(query,self.session,self.app)).context_for_llm,
            read=str(memory_read(m,self.session,{"name":"memory_search","query":query})["items"]))

    async def test_secondary_quote_survives_a_numeric_correction_in_chat(self):
        from src.memory.v3 import decision, queries
        def say(text):
            turn = self.ledger.accept("single", [self.ledger.instance], None, {"message":text})
            mid = self.chat.append("user", text, turn=turn)
            self.chat.append("assistant", "OK", turn=turn, speaker="example", final_status="completed")
            return mid

        def prompt():
            self.chat.reset_context()
            messages = pipeline.build_messages(self.session, "Orchard", self.chat, app=self.app)
            return " ".join(m["content"] for m in messages if m["role"] == "system")

        primary = say("Orchard harvest 18kg.")
        secondary = say("I was thrilled.")

        async def write(work, context):
            refs = {r["id"]: key for key, r in work["rows"].items()}
            return decision._parse(json.dumps({"operations":[dict(
                op="add", kind="event", topic="Orchard", event_status="completed", event_date="2020-05-11",
                evidence=[refs[primary]], quote="18kg", quotes={refs[secondary]:"I was thrilled."},
                content="Orchard harvest 18kg. I was thrilled.", emotional_note="Thrilled",
                metrics=[dict(name="harvest", value=18, unit="kg")])]}))

        result = await process(self.app, self.session, reason="manual", decide=write)
        self.assertEqual(result["status"], "completed", result)
        f, = self.manager.facts.get_active()
        correction = await self.change("Actually 16kg.", op="update", id=f.id,
                                       expected_revision=fact_action_revision(f), topic="Orchard",
                                       event_date=f.event_date, event_status="completed",
                                       content="Orchard harvest 16kg. I was thrilled.")
        row, = queries.timeline(self.manager, "Orchard")["items"]
        self.assertEqual(row["source_message_ids"], [correction, primary, secondary])
        self.assertEqual(row["metrics"][0]["value"], 16)
        text = prompt()
        for mid in (primary, secondary, correction):
            self.assertIn(f"[single:{mid}]", text)
        self.assertNotIn("18kg", text)
        SourcePolicy(self.root).restrict("single", secondary, "deny_model")
        self.assertNotIn("thrilled", prompt())
        self.assertFalse(queries.timeline(self.manager, "Orchard")["items"])

    async def test_independent_link_rechecks_its_own_source(self):
        from src.memory.v3 import recall, maintenance, visibility, topics
        from datetime import date
        await self.change("Etching", op="add", content="Etching", topic="Art")
        await self.change("Marble", op="add", content="Marble", topic="Supplies")
        m = self.manager
        a, b = sorted(m.facts.get_active(), key=lambda f: f.content)
        mid = await self.change("These belong to the same exhibition.", op="link",
                                id=a.id, expected_revision=fact_action_revision(a),
                                target_id=b.id, target_revision=fact_action_revision(b))

        def verify(linked):
            rows, _, trace = recall.ranked(m, "Etching", limit=3)
            self.assertEqual([f.id for f in rows], [a.id, b.id] if linked else [a.id])
            self.assertEqual(b.id in trace["links"], linked)
            visible = visibility.authorized(m, active=True)
            self.assertEqual(len(visible), 2)
            with m.facts.transaction() as db:
                catalog = topics.directory(db, facts=visible)
                _, review, _ = maintenance.select(db, visible, catalog, [], "rule", date.today(),
                                                   verify=visible.verify, review_all=True)
            self.assertEqual(bool(review["links"]), linked)

        verify(True)
        with m.facts.transaction() as db:
            db.execute("UPDATE v3_undo SET undone=1 WHERE change_id IN "
                       "(SELECT operation_id FROM v3_changes WHERE action='link')")
        verify(False)
        with m.facts.transaction() as db:
            db.execute("UPDATE v3_undo SET undone=NULL")
        verify(True)
        SourcePolicy(self.root).restrict("single", mid, "deny_model")
        verify(False)

    async def test_explicit_vector_distance_is_authoritative(self):
        from src.config.memory_v3 import DEFAULTS, resolve_settings
        self.assertEqual(self.manager._cfg["semantic_distance"], DEFAULTS["semantic_distance"])
        self.assertEqual(resolve_settings({"semantic_distance": .45}, {})["semantic_distance"], .45)
        self.assertEqual(resolve_settings({"semantic_distance": .45},
                         {"memory_config": {"semantic_distance": 0}})["semantic_distance"], 0)

    async def test_source_hidden_after_completing_window(self):
        secret = "violet-pigment-41"
        mid = await self.change(secret,op="add",content=secret,kind="stable",topic="Pigments")
        for name, value in (await self.snapshot()).items():
            self.assertIn(secret,value,name)
        SourcePolicy(self.root).restrict("single",mid,"deny_model")
        for name, value in (await self.snapshot()).items():
            self.assertNotIn(secret,value,name)

    async def test_inflight_background_reads_stop_on_revocation_or_switch(self):
        from src.memory.v3.read_guard import background_read
        from src.memory.v3.visibility import authorized
        owner = NS(_app=self.app)
        mid = await self.change("I select violet.",op="add",content="Selected violet.",topic="Color")
        profile = self.session
        registry = self.manager.engine_registry
        @background_read
        async def read(engine, session, kind, *, memory_valid=None):
            self.assertTrue(memory_valid())
            authorized(self.manager)
            if kind == "release":
                SourcePolicy(self.root).restrict("single",mid,"deny_model")
            else:
                registry.activate(registry.inspect(),"classic","legacy")
            self.assertFalse(memory_valid())
        await read(owner, profile,"release")
        await read(owner, profile,"switch")

    async def test_same_query_before_archive_after_restore_and_after_forget(self):
        tag = "violet-sample-53"
        await self.change(tag,op="add",content=tag,kind="stable",topic="Paint")
        self.assertIn(tag,(await self.snapshot())["chat"])
        fact, = self.manager.facts.get_active()
        await self.change("Move that to history.",op="archive",id=fact.id,
                          expected_revision=fact_action_revision(fact))
        for name, value in (await self.snapshot()).items():
            self.assertNotIn(tag,value,name)
        from src.usage.context import scope
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: True,
            access_for=lambda _: dict(memory_enabled=True, history_enabled=True))
        with scope("example","chat"):
            explicit = await handle_recall("--history Paint", self.session, self.app)
            self.assertIn(tag,explicit.context_for_llm)
            from src.agent.business_tools import call_business_tool
            after = await call_business_tool(self.app,self.session,"memory_search",
                dict(query="Paint",timeline=True,history=True))
            self.assertNotIn(tag, str(after))
        archived = self.manager.facts.get_by_id(fact.id)
        self.manager.facts.restore_version(fact.id,0,fact_action_revision(archived))
        restored = self.manager.facts.get_by_id(fact.id)
        self.assertIn(tag,(await self.snapshot())["chat"])
        await self.change("Forget the sample.",op="forget",id=fact.id,
                          expected_revision=fact_action_revision(restored))
        for name, value in (await self.snapshot()).items():
            self.assertNotIn(tag,value,name)
        request = {"name":"history_search","query":"single:1"}
        self.assertNotIn(tag, str(memory_read(self.manager, self.session, request)))
        self.assertIn(tag, self.chat.get_all()[0].content)
        self.assertEqual(len(self.chat.get_all()),6)

    async def test_host_index_hooks_after_committed_changes(self):
        m = self.manager
        with patch("src.memory.v3.vectors.sync", return_value={"status":"ready","facts_indexed":1}) as sync, \
             patch("src.memory.v3.vectors.prune", return_value={"vectors_removed":1}) as prune, \
             patch("src.memory.v3.vectors.status", return_value={"vector_count":1}) as status:
            m._cfg["vector_enabled"] = True
            await self.change("Colored ink",op="add",content="Colored ink",topic="Paper")
            row, = m.facts.get_active()
            sync.assert_called_once()
            self.assertEqual(sync.call_args.args,(m,))
            self.assertEqual(sync.call_args.kwargs["changed_ids"],[row.id])
            self.assertTrue(sync.call_args.kwargs["allow_remote"])
            await m.reembed_fact(row.id)
            self.assertEqual(sync.call_count,2)
            self.assertEqual(sync.call_args.kwargs["changed_ids"],[row.id])
            self.assertEqual(m.status()["vector_count"],1)
            status.assert_called_once()
            self.assertEqual((await m.maintain_fact_index())["vectors_removed"],1)
            prune.assert_called_once_with(m)
            self.assertIsNone(m.vectors)

    async def test_over_one_thousand_never_forces_archive(self):
        from src.memory.v3.store import load_facts, save_facts
        from src.memory.long_term_store import LongTermFact
        with self.manager.facts.transaction() as db:
            original = [LongTermFact(content=f"Distinct texture {i}",id=f"m_{i}")
                        for i in range(1000)]
            save_facts(db,original)
        await self.change("I prefer silk.",op="add",content="I prefer silk.",topic="Texture")
        with self.manager.facts.transaction() as db:
            recorded = load_facts(db)
        self.assertEqual(len(recorded),1001)
        self.assertTrue(all(f.is_active() for f in recorded))

    async def test_projection_failure_is_repaired_on_an_idle_tick_after_restart(self):
        from unittest.mock import AsyncMock
        self.manager._cfg.update(vector_enabled=True, embedding={"provider":"local"})
        self.turn_no = self.ledger.accept("single",[self.ledger.instance],"s-1",{"message":"amber"})
        self.chat.append("user","amber",turn=self.turn_no)
        self.turn_no.finish("failed")
        async def decide(work, ctx):
            ref = next(iter(work["rows"]))
            return {"operations":[dict(op="add",content="amber",topic="Pigments",
                                       evidence=[ref], quote="amber")]}
        with patch("src.memory.v3.vectors.sync", side_effect=[
                {"status":"degraded","facts_indexed":0},
                {"status":"ready","facts_indexed":1}]) as sync:
            first = await process(self.app,self.session,reason="manual",decide=decide)
            self.assertTrue(first["index_pending"],first)
            self.assertEqual(first["status"], "completed")
            cold = MemoryManager("example", str(self.root), app_memory_cfg=self.manager._cfg)
            self.addCleanup(cold.shutdown)
            self.app.state.memory_managers["example"] = cold
            no_generation = AsyncMock()
            later = await process(self.app,self.session,decide=no_generation)
            self.assertEqual(later["status"],"idle")
            self.assertFalse(later["index_pending"])
            self.assertEqual(sync.call_count,2)
            self.assertEqual(len(cold.facts.get_all()),1)
            no_generation.assert_not_called()

    async def test_real_projection_repair_uses_only_the_encoder_on_restart(self):
        from src.memory.v3 import vectors
        from unittest.mock import AsyncMock
        m = self.manager
        m._cfg.update(vector_enabled=True,embedding={"provider":"local","local_model":"fixture"})
        with patch.object(vectors,"_local") as local:
            local.return_value.embed.side_effect = OSError("encoder offline")
            await self.change("This glaze is amber.",op="add",content="This glaze is amber.",topic="Color")
            self.assertEqual(vectors.status(m)["vector_count"],0)
            self.assertGreater(vectors.status(m)["vector_pending"],0)
            cold = MemoryManager("example",str(self.root),app_memory_cfg=m._cfg)
            self.addCleanup(cold.shutdown)
            self.app.state.memory_managers["example"] = cold
            local.return_value.embed.side_effect = lambda texts: [[1.0,0.0] for _ in texts]
            never = AsyncMock()
            result = await process(self.app,self.session,decide=never)
            self.assertEqual((result["status"],result["facts_indexed"]),("idle",1))
            self.assertEqual(vectors.status(cold)["vector_count"],1)
            self.assertEqual(vectors.status(cold)["vector_pending"],0)
            active = cold.facts.get_active()
            self.assertEqual(vectors.hits(cold,"amber",active), [active[0].id])
            self.chat.delete_by_id(1)
            await cold.maintain_fact_index()
            self.assertEqual(vectors.hits(cold,"amber",active), [active[0].id])
            self.chat._read_scope()[0].restrict("single", 1, "deny_model")
            self.assertEqual(vectors.hits(cold,"amber",active), [])
            await cold.maintain_fact_index()
            self.assertEqual(vectors.status(cold)["vector_count"],0)
            never.assert_not_called()

    async def test_numeric_evidence_to_corrected_totals_after_real_ingestion(self):
        from src.memory.v3.queries import timeline
        def measurement(text, value):
            return dict(content=text, kind="event", event_date="2024-06-03",date_basis="explicit",
                        event_status="completed",activity="pour",topic="Glaze",
                        metrics=[{"name":"volume","value":value,"unit":"ml"}])
        for text, value in [("2024-06-03 poured 40 ml.",40),("2024-06-03 poured another 30 ml.",30)]:
            await self.change(text, op="add", **measurement(text,value))
        page = timeline(self.manager,"Glaze",activity="pour",limit=1)
        self.assertEqual((page["completed"],page["days"]), (2,1))
        self.assertEqual(page["measurement_sums"][0]["value"],70)
        second, = [f for f in self.manager.facts.get_active() if "another" in f.content]
        replacement = "2024-06-03 second pour was actually 20 ml."
        await self.change(replacement,op="update",id=second.id, expected_revision=fact_action_revision(second),
                          **measurement(replacement,20))
        with self.assertRaises(ValueError):
            timeline(self.manager,"Glaze",activity="pour",cursor=page["cursor"])
        last = memory_read(self.manager,self.session,{"name":"timeline","query":"Glaze"})
        self.assertEqual(last["measurement_sums"][0]["value"],60)
        self.assertEqual(last["total"],2)
        self.assertNotIn("30 ml", str(last))
        self.chat.delete_by_id(5)
        retained = timeline(self.manager,"Glaze",activity="pour")
        self.assertEqual(retained["measurement_sums"][0]["value"],60)
        self.chat._read_scope()[0].restrict("single", 5, "deny_model")
        latest = timeline(self.manager,"Glaze",activity="pour")
        self.assertEqual(latest["measurement_sums"][0]["value"],40)
        self.assertEqual(latest["total"],1)
