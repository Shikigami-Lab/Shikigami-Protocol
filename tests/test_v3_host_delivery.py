"""Vertical integration: user confirmation -> authorized dialogue -> managed file."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
import httpx

from src.agent.workspace import WorkspaceStore
from src.api import memory, commitments
from src.core.session import Session
from src.memory.engine import EngineRegistry
from src.memory.memory_manager import MemoryManager
from src.memory.v3 import host
from src.memory.v3.budget import BudgetLedger, Limits
from src.memory.v3.commitments import Commitments
from src.memory.v3.turns import TurnLedger


class HostDelivery(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        root = self.home / "profiles" / "lab"
        self.s = Session("lab","lab","Lab",str(root))
        self.addCleanup(self.s.shutdown)
        self.turns = TurnLedger(self.s.conversation_store)
        reg = EngineRegistry(root,"lab")
        reg.activate(reg.ensure(),"v3","f"*32)
        self.m = MemoryManager("lab",str(root),{"enabled":True, "v3_force_turns":1,"v3_min_turns":1})
        self.addCleanup(self.m.shutdown)
        app = self.app = FastAPI()
        app.include_router(memory.router)
        app.include_router(commitments.router)
        app.state.session_manager = NS(get_by_id=lambda pid: self.s if pid=="lab" else None,
                                       get_current=lambda: self.s)
        app.state.memory_managers = {"lab":self.m}
        from src.config.app_config import AppConfig
        app.state.config = AppConfig(default_llm="fixture",llm_presets={"fixture":dict(
            model="fixture",base_url="https://unit.invalid/v1",api_key="test")})
        app.state.config.memory["enabled"] = True
        host_root = self.home / "data" / "agent"
        self.workspace = WorkspaceStore(host_root / "workspaces", profiles_root=self.home/"profiles")
        app.state.memory_commitments = Commitments(host_root, self.workspace)
        self.budget = BudgetLedger(self.home / "budget.db",Limits(global_calls=3),strict=False)
        self.enterContext(patch("src.config.profile_loader.ProfileLoader.load",
                                return_value=dict(profile_id="lab",base_prompt="A visitor.")))
        self.http = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"))
        response = await self.http.get("/memory/lab/version")
        self.http.headers["X-Memory-Version"] = response.headers["X-Memory-Version"]
        self.base = "/memory/lab/v3/commitments"

    def turn(self, text):
        attempt = self.turns.accept("single",[self.turns.instance],None,{"message":text})
        self.s.conversation_store.append("user",text,turn=attempt)
        self.s.conversation_store.append("assistant","OK",turn=attempt,speaker="lab",final_status="completed")

    async def test_resume_second_blocked_window_without_sealing_new_input(self):
        for label in ("triangle", "circle"):
            self.turn(label)
        fail = AsyncMock(side_effect=RuntimeError())
        stall = AsyncMock(return_value={"operations": [], "continue": True})
        first = await host.process(self.app, self.s, reason="reflection", decide=fail)
        self.assertEqual(first["status"], "failed")
        second = await host.process(self.app, self.s, decide=stall)
        self.assertEqual(second["status"], "paused_no_progress")
        with self.m.facts.transaction() as db:
            head, target = [r[0] for r in db.execute("SELECT issued FROM v3_windows ORDER BY id")]
        self.turn("square")
        done = AsyncMock(return_value={"operations": []})
        for status in ("completed", "conflict"):
            result = await host.process(self.app, self.s, reason="manual", expected_job=target, decide=done)
            self.assertEqual(result["status"], status)
        done.assert_awaited_once()
        self.assertEqual(done.await_args.args[0]["key"], target)
        with self.m.facts.transaction() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT issued FROM v3_windows ORDER BY id")],
                             [head, None])

    async def test_scope_change_blocks_same_key_but_not_next_window(self):
        self.turn("triangle")
        self.turn("circle")
        denied = AsyncMock(side_effect=PermissionError())
        first = await host.process(self.app, self.s, reason="reflection", decide=denied)
        self.assertEqual(first["reason"], "scope_changed")
        done = AsyncMock(return_value={"operations": []})
        await host.process(self.app, self.s, decide=done)
        self.assertNotEqual(done.await_args.args[0]["key"], denied.await_args.args[0]["key"])

    async def test_unsubmitted_record_leaves_review_and_retry_after_next_batch(self):
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: True)
        task = (await self.http.post(self.base,json=dict(
            title="Temperature", topic="Gauge", instruction="Readings", fields=["value"]))).json()
        self.turn("Reading 12. I like analog gauges.")
        async def mixed(page, context):
            ref = next(k for k,r in page["rows"].items() if r["role"]=="user")
            return dict(operations=[
                dict(op="add",content="I like analog gauges.",topic="Gauge",evidence=[ref]),
                dict(op="record",commitment_id=task["id"],version=task["version"],evidence=["missing"],values={"value":12})])
        page = host.capture(self.m,self.s,self.app,{},reason="auto")
        result = await host.process(self.app,self.s,work=page,decide=mixed)
        self.assertEqual(result["status"],"partial",result)
        self.assertTrue(result["review"][0]["unsubmitted"])
        self.assertFalse(self.app.state.memory_commitments.preview("lab",self.turns.instance,task["id"])["rows"])
        self.turn("The room is quiet.")
        skip = dict(op="skip_tracking",commitment_id=task["id"],version=task["version"],reason="unrelated")
        self.assertEqual((await host.process(self.app,self.s,decide=AsyncMock(return_value=dict(operations=[skip]))))["status"], "completed")
        async def repair(work, context):
            self.assertEqual(work["key"],page["key"])
            ref = next(k for k,r in work["rows"].items() if r["role"]=="user")
            return dict(operations=[dict(op="record",commitment_id=task["id"],version=task["version"],
                evidence=[ref],values={"value":12},resolves=context["unresolved"][0]["operation_id"])])
        fixed = await host.process(self.app,self.s,reason="manual",expected_job=page["key"],decide=repair)
        self.assertEqual(fixed["status"],"completed",fixed)
        row, = self.app.state.memory_commitments.preview("lab",self.turns.instance,task["id"])["rows"]
        self.assertEqual(row["values"],{"value":12})

    async def test_auto_skips_budget_denial_after_reflection(self):
        from src.memory.v3.budget import BudgetDenied
        self.turn("triangle")
        self.turn("circle")
        deny = AsyncMock(side_effect=BudgetDenied())
        await host.process(self.app, self.s, reason="reflection", decide=deny)
        done = AsyncMock(return_value={"operations": []})
        await host.process(self.app, self.s, decide=done)
        self.assertNotEqual(done.await_args.args[0]["key"], deny.await_args.args[0]["key"])
        self.assertEqual((await host.process(self.app, self.s, decide=done))["status"], "idle")

    async def test_one_local_correction_only_within_request_limit(self):
        for limit, calls in ((1, 1), (5, 2)):
            self.m._cfg["v3_max_requests"] = limit
            self.turn("polygon")
            bad = AsyncMock(return_value={"operations": None})
            result = await host.process(self.app, self.s, reason="reflection", decide=bad)
            self.assertEqual((result["reason"], result["requests"]), ("invalid_decision", calls))
            await host.process(self.app, self.s, decide=bad)
            self.assertEqual(bad.await_count, calls)

    async def test_journal_uses_separate_objective_and_subjective_fields(self):
        from src.memory.recall_service import journal_context
        from src.memory.v3.read_guard import ReadGuard
        self.m._cfg.update(day_summary_enabled=True,v3_diary_enabled=True)
        ctx = NS(session=self.s,user_msg="tile",_memory_source_days=["2026-01-03"],extras={"app":self.app,
                   "read_guard":ReadGuard(self.app,self.s,self.m)})
        rows = [dict(date="2026-01-03",summary="Finished a tile.",diary="The tile feels cozy.")]
        with patch("src.memory.v3.diary.prompt_rows",return_value=rows):
            result = journal_context(ctx,self.m)
        self.assertIn("Finished a tile",result)
        self.assertIn("feels cozy",result)

    async def test_reply_uses_current_portrait_without_saving_it_back_to_card(self):
        from src.prompt.pipeline import build_messages
        from src.memory.v3 import cognition
        profile = dict(profile_id="lab",display_name="Lab",base_prompt="Keep a field journal.")
        self.app.state.config.user_name = "Visitor"
        current = cognition.history(self.m,profile,"portrait")
        result = cognition.manual_edit(self.m,profile,"portrait",dict(content="Prefers ultramarine ink."),
                                       expected_revision=current["revision"])
        self.assertEqual(result["status"],"applied")
        with patch("src.prompt.pipeline._profile_loader.load", return_value=profile):
            messages = build_messages(self.s,"Hello",self.s.conversation_store,app=self.app)
        self.assertIn("ultramarine ink",json.dumps(messages))
        self.assertNotIn("user_portrait",profile)

    async def test_host_only_starts_requested_specialist_on_the_same_ledger(self):
        import sys
        from unittest.mock import AsyncMock
        self.turn("Please remember my preference.")
        hook = AsyncMock(return_value=dict(status="completed",requests=1))
        def respond(request):
            decision = dict(operations=[],cognition=["portrait"])
            return httpx.Response(200,json={"usage":{"prompt_tokens":400,"completion_tokens":20,
                                                       "total_tokens":420},
                "choices":[{"message":{"content":json.dumps(decision)}}]})
        fake = NS(process=hook, effective=lambda m,p:p)
        with patch.dict(sys.modules,{"src.memory.v3.cognition":fake}):
            result = await host.process(self.app,self.s,reason="manual",ledger=self.budget,
                                        transport=httpx.MockTransport(respond))
        self.assertEqual(result["status"],"completed",result)
        self.assertEqual(result["requests"],2)
        hook.assert_awaited_once()
        self.assertEqual(hook.await_args.args[4],["portrait"])
        self.assertIs(hook.await_args.kwargs["ledger"],self.budget)

    async def test_tracking_gate_and_late_delivery(self):
        self.app.state.agent_runtime = NS(tools_allowed=lambda pid: pid == "lab")
        task = (await self.http.post(self.base,json=dict(
            title="Samples", topic="Samples", instruction="Log sizes.", fields=["size"]))).json()
        rt = self.app.state.agent_runtime
        self.assertTrue(host.tracking_enabled(self.app, self.s))
        self.m._cfg["enabled"] = False
        self.assertFalse(host.get_mandates(self.app, self.s))
        self.m._cfg["enabled"] = True
        self.turn("Size 13")
        async def decide(page, context):
            rt.tools_allowed = lambda _: False
            rt.autonomy_allowed = lambda _: True
            return dict(operations=[dict(op="record", commitment_id=task["id"], version=task["version"],
                evidence=[next(iter(page["rows"]))], quote="Size 13", values={"size":13})])
        result = await host.process(self.app,self.s,decide=decide)
        self.assertEqual(result["status"], "conflict")
        self.assertFalse(host.get_mandates(self.app,self.s))
        self.assertEqual((await self.http.get(self.base+"/"+task["id"]+"/preview")).json()["rows"], [])
        self.app.state.agent_runtime = None
        self.assertFalse(host.tracking_enabled(self.app, self.s))

    async def test_profile_override_changes_only_effective_gate(self):
        import threading
        from src.api import agent, tools
        from src.agent.capabilities import resolve_setting
        state = self.app.state
        state.config.agent = {"enabled":True}
        request = NS(app=self.app, headers={})
        self.enterContext(patch.object(tools, "_PROFILES_DIR", str(self.home)))
        tools._save_profile("lab", {"tool_configs":{"agent":{"enabled":False}}})
        rt = state.agent_runtime = NS(root=self.home, settings=state.config.agent,
            tools_allowed=lambda pid: resolve_setting(state.config.agent,tools._load_profile(pid),"enabled"),
            _runs={}, _state_lock=threading.RLock())
        async def override(**cfg):
            await tools.patch_tool_config("lab", tools.ToolConfigPatch(tool_id="agent",config=cfg),request)
        for enabled in (False, True):
            await agent.patch_settings(request, agent.SettingsPatch(enabled=enabled))
            rt.settings = state.config.agent
        await override(autonomy_independent=True, autonomy_enabled=True)
        self.assertFalse(host.tracking_enabled(self.app,self.s))
        self.assertFalse(hasattr(self.m,"v3_tracking_since"))
        self.turn("Size 51")
        await override(enabled=None)
        self.assertTrue(host.tracking_enabled(self.app,self.s))
        page = host.capture(self.m,self.s,self.app,{},reason="manual")
        self.assertFalse(page["tracking_enabled"])
        before = self.m.v3_tracking_since
        await override(enabled=True)
        self.assertEqual(before,self.m.v3_tracking_since)
        await override(enabled=False)
        self.assertGreater(self.m.v3_tracking_since,before)
        self.assertFalse(host.tracking_enabled(self.app,self.s))

    async def test_global_toggle_during_decision_invalidates_proposal(self):
        import threading
        from src.api import agent
        state = self.app.state
        state.config.agent = {"enabled":True}
        rt = state.agent_runtime = NS(root=self.home, settings=state.config.agent,
            tools_allowed=lambda _: state.config.agent["enabled"], _runs={}, _state_lock=threading.RLock())
        self.turn("Track sample counts")
        async def decide(page, context):
            for enabled in (False, True):
                await agent.patch_settings(NS(app=self.app), agent.SettingsPatch(enabled=enabled))
                rt.settings = state.config.agent
            return dict(operations=[dict(op="propose_tracking",title="Samples",topic="Counts",
                instruction="Keep counts",fields=["count"],evidence=[next(iter(page["rows"]))],
                quote="Track sample counts")])
        result = await host.process(self.app,self.s,reason="manual",decide=decide)
        self.assertEqual(result["status"],"conflict",result)
        self.assertEqual((await self.http.get(self.base)).json()["tasks"],[])

    async def test_reflection_with_autonomy_only_sends_no_tracking_material(self):
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: False, autonomy_allowed=lambda _: True)
        task = (await self.http.post(self.base,json=dict(
            title="Samples", topic="Samples", instruction="Log sizes.", fields=["size"]))).json()
        self.turn("Size 48")
        sent = []
        def respond(request):
            sent.extend(json.loads(request.content)["messages"])
            return httpx.Response(200,json={"usage":{"prompt_tokens":400,"completion_tokens":20,
                                                      "total_tokens":420},
                "choices":[{"message":{"content":'{"operations":[]}'}}]})
        result = await host.process(self.app,self.s,reason="reflection",ledger=self.budget,
                                    transport=httpx.MockTransport(respond))
        self.assertEqual(result["status"],"completed",result)
        self.assertNotIn("propose_tracking",sent[0]["content"])
        self.assertNotIn(task["id"],str(sent))
        self.assertIn("Size 48",sent[-1]["content"])
        self.assertEqual(json.loads(sent[-1]["content"])["mandates"],[])

    async def test_disabled_tail_is_memory_only_after_reopening(self):
        await self.http.post(self.base,json=dict(
            title="Samples", topic="Samples", instruction="Log sizes.", fields=["size"]))
        self.m._cfg.update(v3_force_turns=10,v3_min_turns=10)
        rt = self.app.state.agent_runtime = NS(tools_allowed=lambda _: False)
        self.turn("Size 27")
        self.assertIsNone(host.capture(self.m,self.s,self.app,{}))
        rt.tools_allowed = lambda _: True
        self.turn("Size 29")
        async def decide(page, context):
            self.assertFalse(page["mandates"])
            self.assertFalse(page["tracking_enabled"])
            ref = next(iter(page["rows"]))
            return dict(operations=[dict(op="add",content="Size 27",topic="Samples",
                evidence=[ref],quote="Size 27"),dict(op="propose_tracking",title="Trial",
                topic="Samples",instruction="Log sizes.",fields=["size"],evidence=[ref],quote="Size 27")])
        result = await host.process(self.app,self.s,reason="manual",decide=decide)
        self.assertEqual(result["page_status"], "completed",result)
        self.assertEqual(len(self.m.facts.get_all()),1)
        self.assertEqual(len((await self.http.get(self.base)).json()["tasks"]),1)
        page = host.capture(self.m,self.s,self.app,{},reason="manual")
        self.assertEqual(len(page["mandates"]),1)
        self.assertNotIn("27",str([r["content"] for r in page["rows"].values()]))

    async def test_one_update_across_chat_reflection_and_periodic_check(self):
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: True)
        req = dict(title="Catalog readings",topic="Firing",instruction="Record confirmed readings.",
                   fields=["value"])
        res = await self.http.post(self.base,json=req)
        self.assertIn(res.status_code,(200,201),res.text)
        item = res.json()
        path = self.base + "/" + item["id"]
        self.turn("The reading was 42.")
        observed = []
        correction = {}
        def respond(request):
            body = json.loads(json.loads(request.content)["messages"][-1]["content"])
            task, = body["mandates"]
            if correction and not task["entry_page"]:
                self.assertFalse(task["recent_entries"])
                read = dict(name="entry_page", query=task["id"] + ":1")
                return httpx.Response(200, json={"usage":{"prompt_tokens":400,"completion_tokens":20,
                    "total_tokens":420},"choices":[{"message":{"content":json.dumps(dict(operations=[],reads=[read]))}}]})
            if correction:
                preview, = task["recent_entries"]
                self.assertEqual(preview["entry_id"],correction["entry_id"])
                self.assertEqual(preview["version"],correction["expected_version"])
                self.assertEqual(preview["values"],{"value":42})
            else:
                self.assertFalse(task.get("recent_entries"))
            ref, row = next((k,v) for k,v in body["rows"].items() if v["role"]=="user")
            observed.append(row["content"])
            row_key = ({"entry_id": preview["entry_id"], "expected_version": preview["version"]}
                       if correction else {})
            order = dict(op="record",commitment_id=task["id"],version=task["version"],
                         evidence=[ref],quote=row["content"],values={"value":37 if correction else 42},
                         **row_key)
            return httpx.Response(200,json={"usage":{"prompt_tokens":400,"completion_tokens":20,
                                                      "total_tokens":420},
                "choices":[{"message":{"content":json.dumps({"operations":[order]})}}]})
        async def fire(reason):
            return await host.process(self.app,self.s,reason=reason,ledger=self.budget,
                                      transport=httpx.MockTransport(respond))
        with patch("asyncio.create_subprocess_exec",side_effect=AssertionError("no container")):
            result = await fire("auto")
            self.assertEqual("completed",result["status"],result)
            for reason in ("reflection", "manual", "auto"):
                self.assertEqual((await fire(reason))["status"],"idle")
        before = (await self.http.get(path+"/preview")).json()
        row, = before["rows"]
        self.assertEqual(row["values"], {"value":42})
        correction.update(entry_id=row["entry_id"],expected_version=row["version"])
        self.turn("Correction: the reading was 37.")
        result = await fire("reflection")
        self.assertEqual(result["status"], "completed",result)
        corrected, = (await self.http.get(path+"/preview")).json()["rows"]
        self.assertEqual(corrected["entry_id"],row["entry_id"])
        self.assertEqual(corrected["values"],{"value":37})
        self.assertEqual(len(observed),2)
        current = (await self.http.get(self.base)).json()["tasks"][0]
        r = await self.http.post(path+"/revoke",json={"version":current["version"]})
        self.assertEqual(r.status_code,200,r.text)
        self.assertFalse(host.get_mandates(self.app,self.s))
        self.assertEqual((await self.http.get(path+"/preview")).json()["rows"], [corrected])
        self.assertFalse(self.workspace.list_files("lab"))

    async def test_activity_only_attaches_to_eligible_work_and_is_rechecked(self):
        item = dict(notification_id="note", object_type="skill", title="Sample technique", state="verified")
        seen = []
        permitted = [True]
        async def observe(work, context):
            seen.append(work.get("state", {}).get("activities"))
            permitted.clear()
            return {"operations":[]}
        with patch("src.memory.v3.activity.ingest", return_value=[item]) as ingest, \
             patch("src.memory.v3.activity.check", side_effect=lambda *args: bool(permitted)):
            idle = await host.process(self.app,self.s,reason="auto",decide=observe)
            self.assertEqual(idle["status"],"idle")
            ingest.assert_not_called()
            self.turn("First round")
            active = await host.process(self.app,self.s,reason="manual",decide=observe)
            self.assertEqual(seen,[[item]])
            self.assertEqual(active["status"],"conflict")
        self.assertEqual(len(self.budget.rows()),0)

    async def test_unverified_already_recorded_does_not_close_empty_log(self):
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: True)
        task = (await self.http.post(self.base,json=dict(
            title="Trial log",topic="Trial",instruction="Keep sizes",fields=["size"]))).json()
        self.turn("The size was 31.")
        async def skip(work, context):
            return dict(operations=[dict(op="skip_tracking",commitment_id=task["id"],
                                         version=task["version"],reason="already_recorded")])
        result = await host.process(self.app,self.s,reason="manual",decide=skip)
        self.assertEqual(result["status"], "paused_no_progress", result)

    async def test_unknown_log_page_is_a_read_result_not_a_failed_batch(self):
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: True)
        task = (await self.http.post(self.base, json=dict(
            title="Samples", topic="Materials", instruction="Track mass", fields=["mass"]))).json()
        self.turn("Weighed the sample this morning.")
        calls = []
        def respond(request):
            data = json.loads(json.loads(request.content)["messages"][-1]["content"])
            calls.append(data)
            log, = data["mandates"]
            if len(calls) == 1:
                answer = dict(operations=[], reads=[dict(name="entry_page", query="missing:2")])
            else:
                self.assertEqual(data["context"]["reads"][0]["error"], "unknown_log_page")
                self.assertEqual(log["recent_entries"], [])
                self.assertNotIn("next_read", log)
                answer = dict(operations=[dict(op="skip_tracking", commitment_id=task["id"],
                                               version=task["version"], reason="insufficient_evidence")])
            return httpx.Response(200, json={"usage":{"prompt_tokens":400, "completion_tokens":20,
                "total_tokens":420}, "choices":[{"message":{"content":json.dumps(answer)}}]})
        result = await host.process(self.app, self.s, reason="auto", ledger=self.budget,
                                    transport=httpx.MockTransport(respond))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(len(calls), 2)

    async def test_correct_import_after_two_older_pages(self):
        import threading
        self.app.state.agent_runtime = NS(workspaces=self.workspace,_state_lock=threading.RLock(),_runs={},
                                          tools_allowed=lambda _: True)
        self.workspace.write_file("lab","log.json",json.dumps([
            dict(note="a"*600, size=i) for i in range(1,12)]).encode())
        spec = dict(title="Trial log",topic="Trial",instruction="Keep sizes",path="log.json")
        plan = await self.http.post(self.base+"/import/preview",json=spec)
        self.assertEqual(plan.status_code,200,plan.text)
        task = (await self.http.post(self.base+"/import/confirm",
            json=dict(confirm=True,preview_token=plan.json()["preview_token"]))).json()
        self.turn("First reading corrected to 14.")
        pages = []
        def respond(request):
            data = json.loads(json.loads(request.content)["messages"][-1]["content"])
            mandate, = data["mandates"]
            page = mandate["entry_page"]
            pages.append(page)
            if not page:
                self.assertFalse(mandate["recent_entries"])
                decision = dict(operations=[], reads=[mandate["next_read"]])
            elif mandate["has_older_entries"]:
                self.assertNotIn("truncated", mandate["recent_entries"][0])
                self.assertEqual(mandate["recent_entries"][0]["values"]["note"], "a"*600)
                self.assertIn("size", mandate["recent_entries"][0]["values"])
                decision = dict(operations=[], reads=[mandate["next_read"]])
            else:
                self.assertNotIn("next_read", mandate)
                first = mandate["recent_entries"][0]
                ref, row = next((k,v) for k,v in data["rows"].items() if v["role"]=="user")
                decision = dict(operations=[dict(op="record",commitment_id=task["id"],version=task["version"],
                     entry_id=first["entry_id"],expected_version=first["version"],evidence=[ref],
                     quote=row["content"],values={"size":14})])
            return httpx.Response(200,json={"usage":{"prompt_tokens":400,"completion_tokens":20,
                                                      "total_tokens":420},
                "choices":[{"message":{"content":json.dumps(decision)}}]})
        result = await host.process(self.app,self.s,reason="manual",ledger=self.budget,
                                    transport=httpx.MockTransport(respond))
        self.assertEqual(result["status"],"completed",result)
        self.assertEqual(pages,[0,1,2])
        rows = (await self.http.get(self.base+"/"+task["id"]+"/preview")).json()["rows"]
        self.assertEqual([r["values"]["size"] for r in rows],[14,*range(2,12)])
        self.assertEqual(rows[0]["values"]["note"],"a"*600)

    async def test_read_more_than_five_entries_in_one_requested_page(self):
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: True)
        task = (await self.http.post(self.base,json=dict(
            title="Trial log", topic="Trial",instruction="Keep measured sizes.", fields=["size"]))).json()
        service = self.app.state.memory_commitments
        self.budget = BudgetLedger(self.home/"budget.db",Limits(global_calls=8),strict=False)
        query = {"name":"entry_page","query": task["id"]+":1"}
        calls = []
        def respond(request):
            data = json.loads(json.loads(request.content)["messages"][-1]["content"])
            ref, row = next((k,v) for k,v in data["rows"].items() if v["role"]=="user")
            calls.append(row["content"])
            mandate, = data["mandates"]
            if len(calls)==7:
                self.assertEqual(mandate["recent_entries"], [])
                decision = dict(operations=[],reads=[query])
            else:
                operation = dict(op="record",commitment_id=task["id"],version=task["version"],
                                 evidence=[ref], quote=row["content"], values={"size":len(calls)})
                if len(calls)==8:
                    self.assertEqual([r["values"]["size"] for r in mandate["recent_entries"]], list(range(1,7)))
                    first = mandate["recent_entries"][0]
                    self.assertEqual(first["values"],{"size":1})
                    operation.update(entry_id=first["entry_id"],expected_version=first["version"])
                decision = dict(operations=[operation])
            return httpx.Response(200,json={"usage":{"prompt_tokens":400,"completion_tokens":20,
                                                      "total_tokens":420},
                "choices":[{"message":{"content":json.dumps(decision)}}]})
        for number in (1,2,3,4,5,6,8):
            self.turn(f"Measurement {number}." if number != 8 else "First reading corrected to 8.")
            result = await host.process(self.app,self.s,reason="manual",ledger=self.budget,
                                        transport=httpx.MockTransport(respond))
            self.assertEqual(result["status"],"completed",result)
        rows = service.preview("lab",self.m.engine_version.profile_instance,task["id"])["rows"]
        self.assertEqual([row["values"]["size"] for row in rows],[8,2,3,4,5,6])
        self.assertEqual(len(calls),8)
        with self.assertRaises(ValueError):
            host.memory_read(self.m,self.s,query)

    async def test_activity_is_only_a_reference_in_chat(self):
        from src.memory.recall_service import directory_context
        from src.memory.v3.read_guard import ReadGuard
        entry = dict(notification_id="n1",object_type="project",state="paused", title="Texture archive",
                     private_detail="do not echo",visibility="visible")
        guard = ReadGuard(self.app,self.s,self.m)
        ctx = NS(session=self.s,user_msg="texture",store=self.s.conversation_store,extras={"app":self.app,"read_guard":guard})
        from src.memory.recall_service import _chat_view
        _chat_view(ctx,self.m).topic_hits = ["t_example"]
        with patch("src.memory.v3.activity.related", return_value=[entry]), \
             patch("src.memory.v3.activity.check", return_value=True) as check:
            body = directory_context(ctx,self.m)
            self.assertIn("Texture archive",body)
            self.assertNotIn("do not echo",body)
            self.assertTrue(guard.current())
            check.return_value = False
            self.assertFalse(guard.current())
