"""Synthetic permission boundaries. No worker, model transport or live profile."""
from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from src.agent.runtime import AgentRuntime
from src.agent.projects.service import Decision
from src.agent.settings import normalize_settings
from src.api import agent, workspace
from src.core.session import Session
from src.memory.engine import EngineRegistry
from src.memory.memory_manager import MemoryManager
from src.memory.v3 import host
from src.memory.v3.turns import TurnLedger


class Permissions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = root / "profiles" / "grid"
        self.session = Session("grid", "grid", "Grid", str(folder))
        self.addCleanup(self.session.shutdown)
        registry = EngineRegistry(folder, "grid")
        registry.activate(registry.ensure(), "v3", "a" * 32)
        self.m = MemoryManager("grid", str(folder), {"enabled": True})
        self.addCleanup(self.m.shutdown)
        self.overrides = {}
        self.card = {"profile_id": "grid", "tool_configs": {"agent": self.overrides}}
        self.enterContext(patch("src.config.profile_loader.ProfileLoader.load", return_value=self.card))
        self.defaults = dict(enabled=False, autonomy_enabled=True, workspace_enabled=True,
                             history_enabled=True, projects_enabled=True, todo_enabled=True)
        self.reflection = {"enabled": True}
        self.preset = dict(model="fixture", base_url="https://unit.invalid/v1")
        cfg = NS(agent=self.defaults, get_reflection_config=lambda: self.reflection,
                 get_active_llm_preset=lambda: self.preset)
        sessions = NS(get_current=lambda: self.session, get_by_id=lambda pid: self.session)
        self.app = NS(state=NS(config=cfg, memory_managers={"grid": self.m}, session_manager=sessions))
        self.rt = AgentRuntime(self.app, root=root, profile_loader=lambda pid: self.card)
        self.app.state.agent_runtime = self.rt
        self.request = NS(app=self.app)
        self.addAsyncCleanup(self.rt.close)
        self.enterContext(patch.object(self.rt, "_probe", return_value={"available": True}))

    def prepare(self, origin="reflection"):
        messages = [{"role": "system", "content": "Inspect shapes"}, {"role": "user", "content": "Count"}]
        return self.rt.prepare(self.session, messages, self.preset, origin=origin)

    async def test_legacy_dormant_until_explicit_patch(self):
        self.assertFalse(self.rt.autonomy_allowed("grid"))
        self.assertTrue((await self.rt.status())["legacy_autonomy_dormant"])
        await agent.patch_settings(self.request, agent.SettingsPatch(timeout_seconds=100))
        self.assertFalse(self.rt.autonomy_allowed("grid"))
        await agent.patch_settings(self.request, agent.SettingsPatch(autonomy_independent=True))
        status = await self.rt.status()
        self.assertFalse(status["effective_enabled"])
        self.assertTrue(status["effective_autonomy_enabled"])
        self.assertTrue(status["autonomy_capabilities"]["projects_enabled"])
        self.assertFalse(status["effective_capabilities"])
        self.assertNotIn("autonomy_independent", self.rt.access_for("grid"))
        run = self.prepare()
        self.rt._authorize(run)
        await agent.patch_settings(self.request, agent.SettingsPatch(autonomy_enabled=False))
        self.assertTrue(run.terminal)

    def test_global_persona_matrix_and_reflection_veto(self):
        for key in ("enabled", "autonomy_enabled", "autonomy_independent", "workspace_enabled"):
            for default in (True, False):
                for override in (None, True, False):
                    self.defaults.update(enabled=False, autonomy_independent=True,
                                         autonomy_enabled=True, workspace_enabled=True)
                    self.defaults[key] = default
                    self.overrides.clear()
                    self.overrides[key] = override
                    value = default if override is None else override
                    with self.subTest(key=key, default=default, override=override):
                        self.assertEqual(self.rt.tools_allowed("grid"), key == "enabled" and value)
                        autonomous = value if key.startswith("autonomy_") else True
                        self.assertEqual(self.rt.autonomy_allowed("grid"), autonomous)
                        self.assertEqual(self.rt.autonomy_access_for("grid")["projects_enabled"],
                                         autonomous and (key != "workspace_enabled" or value))
        self.overrides.clear()
        self.card["engine_overrides"] = {"reflection": {"enabled": False}}
        self.assertFalse(self.rt.autonomy_allowed("grid"))
        with self.assertRaises(ValueError):
            normalize_settings({"autonomy_independent": 1})

    async def test_autonomous_project_without_chat_and_recheck(self):
        self.defaults.update(enabled=True, web_enabled=True, autonomy_independent=True)
        self.overrides.update(enabled=False)
        with self.assertRaises(ValueError):
            self.prepare("user")
        self.assertTrue(self.rt.projects.enabled("grid"))
        with patch.object(self.rt.autonomy, "_build_messages", return_value=[
                {"role": "system", "content": "Inspect"}, {"role": "user", "content": "Sort"}]):
            run = await self.rt.autonomy._admit(self.session, "Sort blocks", "cycle", "reflection")
        self.assertIsNotNone(run)
        self.assertFalse(run.timer_enabled or run.access["web_enabled"])
        self.assertTrue(run.access["workspace_enabled"])
        self.rt._authorize(run)
        result = await self.rt.execute_tool(run.id, "todo_add", {"content": "Sort circles"}, "step")
        self.assertEqual(result["owner"], "ai")
        with self.assertRaises(ValueError):
            await self.rt.execute_tool(run.id, "todo_add", {"content": "Sort", "owner": "user"}, "foreign")
        self.overrides["workspace_enabled"] = False
        with self.assertRaises(ValueError):
            await self.rt.execute_tool(run.id, "task_context", {}, "call")
        self.overrides.clear()
        self.reflection["enabled"] = False
        self.assertFalse(self.rt.permissions_valid(run))

    def test_disabled_routes_expose_no_effective_resources(self):
        self.assertFalse(any(self.rt.access_for("grid").values()))
        self.defaults.update(autonomy_independent=True)
        self.assertTrue(self.rt.access_for("grid")["projects_enabled"])
        self.reflection["enabled"] = False
        self.assertFalse(any(self.rt.access_for("grid").values()))

    def test_foreign_engine_binding_denies_admission(self):
        self.defaults.update(enabled=True)
        self.app.state.memory_managers["grid"] = NS(
            engine_version=NS(profile_id="other", profile_instance="token"))
        self.assertFalse(self.rt.tools_allowed("grid") or self.rt.autonomy_allowed("grid"))
        with self.assertRaises(ValueError):
            self.prepare("user")
        self.assertEqual(self.rt.store.list_runs("grid"), [])

    async def test_disabled_memory_revokes_only_memory_capable_runs(self):
        self.defaults.update(enabled=True, memory_enabled=True, memory_write_enabled=True)
        run = self.prepare("user")
        self.assertTrue(run.access["memory_write_enabled"])
        self.m._cfg["enabled"] = False
        self.assertFalse(self.rt.permissions_valid(run))
        await self.rt.cancel(run.id, "grid")
        other = self.prepare("user")
        self.assertFalse(other.access["memory_enabled"] or other.access["memory_write_enabled"])
        self.assertTrue(other.access["workspace_enabled"])
        self.rt._authorize(other)

    async def test_autonomous_lookup_requires_a_live_run_not_a_label(self):
        from src.agent.business_tools import approved_history, call_business_tool
        from src.usage.context import scope

        self.defaults.update(autonomy_independent=True, memory_enabled=True)
        run = self.prepare()
        self.session.conversation_store.append("user", "A hexagon has six sides.")
        args = {"query": "hexagon"}
        with scope("grid", "tools_reflection", run.id):
            result = await call_business_tool(self.app, self.session, "history_search", args)
            self.assertFalse(result["ok"])
        history = await self.rt.execute_tool(run.id, "history_search", args, "history")
        self.assertIn("six sides", str(history["messages"]))
        memory = await self.rt.execute_tool(run.id, "memory_search", args, "memory")
        self.assertTrue(memory["ok"])
        with scope("grid", "chat"), approved_history(self.app, self.session, **args):
            with self.assertRaises(ValueError):
                await self.rt.execute_tool(run.id, "memory_search", dict(args, history=True), "archive")
        self.overrides.update(autonomy_enabled=False, enabled=True)
        with self.assertRaises(ValueError):
            await self.rt.execute_tool(run.id, "history_search", args, "revoked")
        with scope("grid", "tools_reflection", run.id):
            result = await call_business_tool(self.app, self.session, "history_search", args)
            self.assertFalse(result["ok"], "revoked reflection must not inherit the chat grant")

    async def test_revoked_during_autonomous_read_discards_result(self):
        from src.agent.business_tools import call_business_tool
        self.defaults.update(autonomy_independent=True)
        run = self.prepare()
        def revoke(*args):
            self.overrides.update(autonomy_enabled=False, enabled=True)
            return {"ok": True, "messages": ["late"]}
        with patch("src.agent.business_tools._history_search", side_effect=revoke) as search:
            result = await call_business_tool(self.app, self.session, "history_search",
                                              {"query": "test"}, run=run)
        search.assert_called_once()
        self.assertFalse(result["ok"])
        self.assertNotIn("late", str(result))

    async def test_instance_change_invalidates_run_and_pending_workspace_write(self):
        self.defaults.update(enabled=True)
        run = self.prepare()
        self.app.state.memory_managers["grid"] = NS(engine_version=NS(profile_instance="replacement"))
        self.assertFalse(self.rt.permissions_valid(run))
        run.autonomy_summary = "Discard this result"
        await self.rt.cancel(run.id, "grid")
        self.assertFalse(self.rt.reflection_results("grid"))
        self.app.state.memory_managers["grid"] = self.m
        perform = workspace._file_operation(self.request, "grid")
        self.app.state.memory_managers.clear()
        with self.assertRaises(HTTPException) as caught:
            perform(lambda store: self.fail("stale write"))
        self.assertEqual(caught.exception.status_code, 409)

    async def test_project_access_and_revocation_at_publish(self):
        self.overrides.update(enabled=False, autonomy_independent=True)
        project = self.rt.projects.create(self.session, Decision(
            op="create", title="Grid", intent="Compare tiles", step="Count corners"))
        entry, = self.rt.projects.context(self.session)
        self.assertEqual(entry["step"], "Count corners")
        run = self.prepare()
        run.project = self.rt.projects.reserve(run, (project["id"], project["version"], 0))
        self.rt._authorize(run)
        paused = self.rt.projects.control(self.session, project["id"], run.project[1], "pause")
        self.assertFalse(self.rt.permissions_valid(run))
        await self.rt._publish(run, {"type": "completed"})
        self.assertEqual(self.rt.store.get_run(run.id)["state"], "cancelled")
        body = workspace.GrowthControl(profile_id="grid", kind="project", item=project["id"],
                                       version=paused["version"], op="resume")
        self.overrides["autonomy_enabled"] = False
        with self.assertRaises(HTTPException):
            await workspace.update_growth(self.request, body)
        self.assertFalse(self.rt.projects.context(self.session))
        self.overrides.clear()
        self.overrides.update(autonomy_independent=True)
        self.app.state.memory_managers.clear()
        self.assertFalse((await workspace.growth(self.request, "grid"))["projects"])
        with self.assertRaises(HTTPException):
            await workspace.update_growth(self.request, body.model_copy(update={"op": "unmute"}))

    async def test_no_receipt_after_autonomy_revoked(self):
        self.defaults.update(autonomy_independent=True)
        run = self.prepare()
        await self.rt._publish(run, {"type": "reply_delta", "text": "Polygon count"})
        await self.rt._publish(run, {"type": "completed"})
        self.assertIn("Polygon count", str(self.rt.reflection_results("grid")))
        self.app.state.memory_managers.clear()
        self.assertFalse(self.rt.reflection_results("grid"))
        self.app.state.memory_managers["grid"] = self.m
        self.overrides["autonomy_enabled"] = False
        self.assertFalse(self.rt.reflection_results("grid"))

    def test_receipts_filter_owner_and_revoked_grants_before_limit(self):
        store = self.rt.store
        instance = self.m.engine_version.profile_instance
        self.defaults.update(autonomy_independent=True)
        store.begin_run("old", "grid", "old", profile_instance="other")
        store.enqueue_result("grid", "old", "timer", {"tool": "timer_expired"})
        store.finish_run("old", "completed")
        store.begin_run("blocked", "grid", "blocked", origin="reflection", profile_instance=instance)
        for n in range(20):
            store.enqueue_result("grid", "blocked", str(n), {"tool": "agent_task", "result": {
                "outcome": {"profile_instance": instance, "required": ["web_enabled"], "summary": "hidden"}}})
        store.finish_run("blocked", "completed")
        store.begin_run("live", "grid", "live", profile_instance=instance)
        allowed = store.enqueue_result("grid", "live", "timer", {"tool": "timer_expired"})
        store.finish_run("live", "completed")
        self.assertEqual([row["id"] for row in self.rt.reflection_results("grid")], [allowed])
        self.assertEqual(len(store.peek_results("grid")), 22)

    async def test_authorized_record_is_not_a_workspace_grant(self):
        self.defaults.update(workspace_enabled=False, autonomy_independent=True)
        grant = self.rt.workspaces.policy.create("grid", self.m.engine_version.profile_instance,
            "job", {"count": 1}, read_fields={"count"}, write_fields={"count"})
        self.assertEqual(self.rt.workspaces.policy.read(grant), {"count": 1})
        self.assertFalse(self.rt.autonomy_access_for("grid")["workspace_enabled"])
        self.overrides.update(workspace_enabled=True)
        self.assertFalse((await workspace.files(self.request, "grid"))["files"])
        with self.assertRaises(HTTPException):
            await workspace.file(self.request, "grid", ".managed/" + grant.file_id + ".json")

    async def test_group_session_has_no_agent_or_workspace_access(self):
        self.defaults.update(enabled=True, autonomy_independent=True)
        self.session = NS(id="group", profile_id="grid")
        for origin in ("user", "reflection", "proactive"):
            with self.assertRaises(ValueError):
                self.prepare(origin)
        self.assertFalse(self.rt.autonomy.enabled(self.session))
        with self.assertRaises(HTTPException):
            await workspace.files(self.request, "grid")

    async def test_memory_without_chat_reflection_worker_or_workspace(self):
        self.reflection["enabled"] = False
        self.defaults.update(autonomy_enabled=False, workspace_enabled=False)
        chat = self.session.conversation_store
        ledger = TurnLedger(chat)
        attempt = ledger.accept("single", [ledger.instance], str(chat.memory_tail_id()), {"message": "Test"})
        chat.append("user", "I prefer round tokens.", turn=attempt)
        chat.append("assistant", "Recorded.", turn=attempt, speaker="grid", final_status="completed")

        async def decide(work, context):
            ref = next(k for k, row in work["rows"].items() if row["role"] == "user")
            return {"operations": [dict(op="add", content="I prefer round tokens.", category="preference",
                                        topic="Tokens", evidence=[ref], quote="I prefer round tokens.")]}

        with patch.object(self.rt, "prepare", side_effect=AssertionError), \
             patch("asyncio.create_subprocess_exec", side_effect=AssertionError):
            outcome = await host.process(self.app, self.session, reason="manual", decide=decide)
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(len(self.m.facts.get_active()), 1)
        self.assertFalse(self.rt.store.list_runs("grid"))
        self.rt._probe.assert_not_called()
        self.assertFalse(self.rt.tools_allowed("grid") or self.rt.autonomy_allowed("grid"))
        self.reflection["enabled"] = True
        self.defaults.update(autonomy_independent=True, autonomy_enabled=True, memory_enabled=True)
        run = self.prepare()
        recalled = await self.rt.execute_tool(run.id, "memory_search", {"query": self.m.facts.get_active()[0].id}, "lookup")
        self.assertIn("I prefer round tokens.", str(recalled["facts"]))
        self.m._cfg["enabled"] = False
        disabled = await host.process(self.app, self.session, reason="manual", decide=decide)
        self.assertEqual(disabled["status"], "disabled")
