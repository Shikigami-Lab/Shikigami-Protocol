import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from src.agent.action_evidence import for_plan, for_reply
from src.agent.runtime import AgentRuntime
from src.agent.task_search import TaskSearchArgs, search_tasks
from src.agent.todo_tools import reflection_plan_context
from src.api.sessions import router
from src.core.reflection import _action_evidence
from src.memory.conversation_store import ConversationStore
from src.prompt.segments.proactive_activity import ProactiveActivitySegment
from src.tools.todo.store import TodoStore


class Continuity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = FastAPI()
        self.app.include_router(router)
        self.config = dict(enabled=True, history_enabled=True, workspace_enabled=True, todo_enabled=True)
        self.app.state.config = NS(agent=self.config)
        self.session = NS(profile_id="alpha", id="alpha", storage_root=str(self.root / "profiles/alpha"))
        self.session.conversation_store = ConversationStore(self.session.storage_root)
        self.addCleanup(self.session.conversation_store.close)
        self.app.state.session_manager = NS(get_by_id=lambda _: self.session)
        self.open_runtime()

    def open_runtime(self):
        self.runtime = AgentRuntime(self.app, root=self.root, profile_loader=lambda _: {})
        self.addAsyncCleanup(self.runtime.close)
        self.app.state.agent_runtime = self.runtime
        self.links = self.runtime.store

    def run_record(self, name, profile="alpha", state="completed", reply=None):
        rid = str(uuid.uuid4())
        self.links.begin_run(rid, profile, rid, origin="reflection" if not reply else "user")
        if reply:
            self.links.bind_messages(rid, assistant_message_id=reply)
        files = [f for f in self.runtime.workspaces.list_files(profile) if f["path"] == name]
        self.links.append_event(rid, {"type": "status", "result": {
            "terminal_type": state, "artifacts": files}})
        self.links.finish_run(rid, state, publish_result=True, outcome={"summary": name})
        return rid

    def projected(self):
        ctx = NS(session=self.session, extras={"app": self.app, "include_workspace_catalog": True})
        chat = ProactiveActivitySegment().build(ctx)
        return ["".join(m["content"] for m in chat.messages), _action_evidence(self.runtime, "alpha")]

    async def test_real_delete_route_invalidates_only_one_profile(self):
        mid = self.session.conversation_store.append("user", "sample note")
        self.run_record("ceramic")
        self.run_record("copper", "beta")
        self.links.acknowledge_results([r["id"] for r in self.links.peek_results("alpha")])
        for text in self.projected():
            self.assertIn("ceramic", text)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test") as client:
            with patch("src.agent.link_store.time.time", return_value=time.time()+7200):
                resp = await client.delete(f"/sessions/alpha/messages/by-id/{mid}")
                self.assertEqual(resp.status_code, 200)
        self.run_record("porcelain")
        await self.runtime.close()
        self.open_runtime()
        for text in self.projected():
            self.assertNotIn("ceramic", text)
            self.assertNotIn("copper", text)
            self.assertIn("porcelain", text)
        self.assertIn("copper", _action_evidence(self.runtime, "beta"))
        self.assertEqual(search_tasks(self.links, self.session, TaskSearchArgs(query="ceramic"),
                                      include_artifacts=True)["matches"], [])

    async def test_plan_edit_preserves_evidence_and_rechecks_version(self):
        path = self.runtime.workspaces.directory("alpha") / "colors.txt"
        path.write_text("red")
        first = self.run_record(path.name, state="failed")
        todos = TodoStore(self.session.storage_root)
        item = todos.add("mix paint", owner="ai", due_date=1800000000, priority=5)
        todos.update(item.id, evidence_path=path.name, last_run_id=first)
        later = self.run_record("changed title")
        todos.update(item.id, content="mix pigments", last_run_id=later)
        plan = TodoStore(self.session.storage_root).get_by_id(item.id)
        self.assertEqual(plan.evidence_run_id, first)
        def status():
            return for_plan(self.runtime, "alpha", [plan])[item.id]
        self.assertEqual(status()["association_state"], "failed")
        self.assertEqual(status()["plan_update_state"], "completed")
        self.assertEqual(status()["file_state"], "metadata_match")
        text = reflection_plan_context(self.runtime, self.session)
        self.assertIn("due_date", text)
        self.assertIn("colors.txt", text)
        path.write_text("blue")
        self.assertEqual(status()["file_state"], "changed")
        path.unlink()
        self.assertEqual(status()["file_state"], "missing")
        self.config["workspace_enabled"] = False
        self.assertNotIn("colors.txt", reflection_plan_context(self.runtime, self.session))

    async def test_message_binding_is_scoped(self):
        rid = self.run_record("caption", reply=23)
        self.assertEqual(for_reply(self.runtime, "alpha", 23)["run_id"], rid)
        self.assertIsNone(for_reply(self.runtime, "beta", 23))
        self.links.invalidate("alpha")
        self.assertIsNone(for_reply(self.runtime, "alpha", 23))

    async def test_recall_by_id_survives_scan_window_and_checks_current_file(self):
        from src.agent.action_recall import recall
        path = self.runtime.workspaces.directory("alpha") / "sample.tsv"
        path.write_text("a")
        rid = self.run_record(path.name)
        for i in range(7):
            self.run_record("other" + str(i))
        path.write_text("longer")
        with patch("src.agent.task_search.SCAN_LIMIT", 2):
            match, = recall(self.runtime, self.session, TaskSearchArgs(query=rid),
                            include_artifacts=True)["matches"]
        self.assertEqual(match["file_states"][path.name], "changed")
        self.links.invalidate("alpha")
        self.assertFalse(recall(self.runtime, self.session, TaskSearchArgs(query=rid),
                                include_artifacts=True)["matches"])
