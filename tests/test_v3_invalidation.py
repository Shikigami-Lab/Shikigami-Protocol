"""R13: synthetic sessions, real host stores, no transport."""
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.agent.projects.service import Decision
from src.agent.runtime import AgentRuntime
from src.api import chat, sessions, settings_ext
from src.core.session import Session


class InvalidationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pid = "sample"
        self.folder = self.root / "profiles" / self.pid
        self.folder.mkdir(parents=True)
        self.session = Session(self.pid, self.pid, "Sample", str(self.folder))
        self.addCleanup(self.session.shutdown)
        self.store = self.session.conversation_store
        sm = SimpleNamespace(get_by_id=lambda _: self.session, _current_id=None,
                             _sessions={self.pid: self.session}, remove_session=Mock())
        config = SimpleNamespace(agent=dict(enabled=True, workspace_enabled=True, skills_enabled=True,
            projects_enabled=True, autonomy_enabled=True, todo_enabled=True, history_enabled=True),
            get_active_llm_preset=lambda: dict(base_url="https://test.invalid", model="offline", api_key="fake"))
        state = SimpleNamespace(config=config, session_manager=sm)
        self.app = SimpleNamespace(state=state)
        self.request = SimpleNamespace(app=self.app, headers={})
        self.rt = state.agent_runtime = AgentRuntime(self.app, root=self.root, profile_loader=lambda _: {})
        self.addAsyncCleanup(self.rt.close)
        self.enterContext(patch("src.core.broadcast.broadcast.push", new_callable=AsyncMock))
        self.enterContext(patch("src.config.profile_loader.load_profile_card", return_value={}))
        self.mgr = Mock()
        self.mgr.rolling_compaction_enabled.return_value = False
        self.enterContext(patch("src.api.memory.get_or_create_manager", return_value=self.mgr))

    def start(self):
        return self.rt.prepare(self.session, [dict(role="system", content="test"),
            dict(role="user", content="sort")], self.rt.tool_model_preset())

    async def skill(self, label):
        source = self.start()
        mid = self.store.append("user", label)
        self.rt.store.bind_messages(source.id, user_message_id=mid)
        await self.rt._publish(source, dict(type="completed"))
        row = self.rt.skills.propose(self.pid, dict(title=label, when="sorting",
            avoid="missing values", steps="sort by size", source_run=source.id), {source.id})
        use = self.start()
        from src.agent.worker_mount import WorkerMount
        use.worker_mount = WorkerMount(self.rt.workspaces, self.pid, use.id)
        target = label + ".txt"
        await self.rt.execute_tool(use.id, "skill_view",
            dict(skill_id=row["id"], version=1, target=target), "read")
        (use.worker_mount.path / target).write_text("1")
        await self.rt._publish(use, dict(type="completed"))
        self.assertEqual(self.rt.skills.db.get(self.pid, row["id"])["state"], "verified")
        return source, mid

    async def check_reset(self, compress=False, stream=False):
        source, mid = await self.skill("sizes")
        projects = self.rt.projects
        active, paused = [projects.create(self.session, Decision(op="create", title=label,
            intent="sample", step="sort")) for label in ("a", "b")]
        paused = projects.control(self.session, paused["id"], paused["version"], "pause")
        chat_stream = await self.open_chat()
        self.assertIn("delayed", await anext(chat_stream))
        pending = self.start()
        self.mgr.rolling_compaction_enabled.return_value = compress
        self.mgr.rolling_data_for.return_value = {}
        self.mgr.rolling_covers.side_effect = [False, True] if stream else [True]
        self.mgr.maybe_update_rolling_summary = AsyncMock(return_value=True)
        if stream:
            self.request.headers["accept"] = "application/x-ndjson"
        result = await sessions.clear_session_history(self.pid, self.request, type="recent")
        if stream:
            result = [json.loads(frame) async for frame in result.body_iterator][-1]
        self.assertEqual(result, {"ok": True, "compacted": compress})
        frames = [json.loads(s.removeprefix("data: ")) async for s in chat_stream]
        self.assertTrue(frames[-1]["discard_partial"])
        self.assertEqual(self.store.count_all(), 2)
        self.assertFalse(self.rt.context_valid(pending))
        self.assertTrue(pending.stopped.is_set())
        self.assertFalse(self.rt.context_valid(source))
        self.assertTrue(self.store.get_memory_source_message(mid))
        self.assertEqual(self.store.get_recent(), [])
        self.assertEqual([r["state"] for r in self.rt.skills.directory(self.pid)], ["verified"])
        self.assertEqual([r["id"] for r in projects.context(self.session)], [active["id"]])
        self.assertEqual(projects.db.get(self.pid, paused["id"]), paused)
        with self.assertRaises(ValueError):
            self.rt.store.task_context(self.pid, source.id)
        self.assertTrue(self.rt.context_valid(self.start()))

    async def test_plain_reset(self):
        await self.check_reset()

    async def test_compression(self):
        await self.check_reset(compress=True)

    async def test_streaming_compression(self):
        await self.check_reset(compress=True, stream=True)

    async def test_delete_only_linked_evidence(self):
        first, mid = await self.skill("sizes")
        other, _ = await self.skill("colors")
        await sessions.delete_message_by_id(self.pid, mid, self.request)
        self.assertFalse(self.rt.store.is_current(first.id, self.pid))
        self.assertTrue(self.rt.store.is_current(other.id, self.pid))
        self.assertEqual(self.rt.store.task_context(self.pid, other.id)["run_id"], other.id)
        self.assertEqual([r["title"] for r in self.rt.skills.directory(self.pid)], ["colors"])

    async def test_index_deletion_follows_continuation_and_suffix(self):
        parent, _ = await self.skill("sizes")
        child = self.start()
        self.rt.store.set_parent(child.id, parent.id)
        await self.rt._publish(child, dict(type="completed"))
        other, _ = await self.skill("colors")
        await sessions.delete_message(self.pid, 0, self.request)
        self.assertFalse(self.rt.store.is_current(child.id, self.pid))
        self.assertTrue(self.rt.store.is_current(other.id, self.pid))
        await sessions.delete_messages_from(self.pid, 0, self.request)
        self.assertFalse(self.rt.store.is_current(other.id, self.pid))

    async def test_unbound_history_does_not_resurface_through_bound_continuation(self):
        links = self.rt.store
        mid = self.store.append("user", "temporary")
        followup = self.store.append("user", "continue")
        links.begin_run("legacy", self.pid, "initial")
        links.finish_run("legacy", "completed")
        links.begin_run("followup", self.pid, "later")
        links.set_parent("followup", "legacy")
        links.bind_messages("followup", user_message_id=followup)
        links.finish_run("followup", "completed", publish_result=True, outcome={"summary": "derived"})
        self.assertTrue(links.task_search_records(self.pid, 1, exact_id="followup"))
        await sessions.delete_message_by_id(self.pid, mid, self.request)
        self.assertEqual(links.task_search_records(self.pid, 1, exact_id="followup"), [])
        self.assertEqual(links.peek_results(self.pid), [])
        self.assertTrue(self.store.get_memory_source_message(followup))

    async def test_unbound_report_is_withdrawn_without_revoking_independent_skill(self):
        links = self.rt.store
        mid = self.store.append("user", "temporary")
        links.begin_run("sample-run", self.pid, "probe", origin="reflection")
        links.append_event("sample-run", {"type": "status", "result": {"terminal_type": "completed"}})
        links.finish_run("sample-run", "completed", publish_result=True, outcome={"summary": "old report"})
        self.rt.skills.propose(self.pid, dict(title="Sort", when="ordering",
            avoid="empty input", steps="sort by size", source_run="sample-run"), {"sample-run"})
        self.assertIn("old report", str(links.peek_results(self.pid)))
        await sessions.clear_session_history(self.pid, self.request, type="recent")
        self.assertIn("old report", str(links.recent_autonomous_activity(self.pid, include_outcomes=True)))
        await sessions.delete_message_by_id(self.pid, mid, self.request)
        self.assertEqual(links.peek_results(self.pid), [])
        self.assertEqual(links.pending_task_runs(self.pid), [])
        self.assertEqual(links.evidence_records(self.pid, runs=["sample-run"]), [])
        self.assertEqual(links.task_search_records(self.pid, 1, exact_id="sample-run"), [])
        self.assertEqual(links.recent_autonomous_activity(self.pid, include_outcomes=True), [])
        self.assertEqual([r["title"] for r in self.rt.skills.directory(self.pid)], ["Sort"])
        await sessions.clear_session_history(self.pid, self.request, type=None)
        self.assertEqual(self.rt.skills.directory(self.pid), [])

    async def test_failed_compression_does_not_cancel(self):
        pending = self.start()
        self.store.append("user", "sort")
        self.mgr.rolling_compaction_enabled.return_value = True
        self.mgr.maybe_update_rolling_summary = AsyncMock(return_value=False)
        self.mgr.rolling_covers.return_value = False
        result = await sessions.clear_session_history(self.pid, self.request, type="recent")
        self.assertEqual(result.status_code, 409)
        self.assertTrue(self.rt.context_valid(pending))
        self.assertEqual(len(self.store.get_recent()), 1)

    async def test_reset_preserves_discovery_expiry_and_full_clear_revokes(self):
        links = self.rt.store
        source, _ = await self.skill("sizes")
        links.begin_run("discovery", self.pid, "probe", origin="proactive")
        links.finish_run("discovery", "completed")
        with patch("src.agent.link_store.time.time", return_value=100):
            self.assertTrue(links.remember_discovery(self.pid, {"run_id": "discovery"}))
        await sessions.clear_session_history(self.pid, self.request, type="recent")
        with patch("src.agent.link_store.time.time", return_value=101):
            self.assertIsNotNone(links.pending_discovery(self.pid))
        with patch("src.agent.link_store.time.time", return_value=86501):
            self.assertIsNone(links.pending_discovery(self.pid))
        await sessions.clear_session_history(self.pid, self.request, type=None)
        self.assertFalse(links.is_current(source.id, self.pid))
        self.assertEqual(self.rt.skills.directory(self.pid), [])
        self.assertEqual(self.store.count_all(), 0)

    async def open_chat(self):
        async def reply(messages):
            yield "delayed"

        for guard in (
            patch("src.api.agent._same_origin"),
            patch.object(chat, "build_messages", return_value=[dict(role="user", content="sort")]),
            patch.object(chat, "get_effective_max_history_turns", return_value=4),
            patch.object(chat, "get_provider", return_value=SimpleNamespace(stream_chat=reply)),
            patch.object(chat, "log_chat_request"), patch.object(chat, "log_llm_call"),
        ):
            self.enterContext(guard)
        response = await chat.chat_endpoint(self.request, chat.ChatRequest(
            session_id=self.pid, message="sort", conversation_only=True))
        stream = response.body_iterator
        self.assertIn("message_id", await anext(stream))
        return stream

    async def test_late_chat_without_tools(self):
        self.app.state.agent_runtime = None
        stream = await self.open_chat()
        await sessions.clear_session_history(self.pid, self.request, type="recent")
        frames = [json.loads(s.removeprefix("data: ")) async for s in stream]
        self.assertTrue(frames[-1].get("cancelled"), frames)
        self.assertEqual(self.store.count_all(), 1)

    async def test_retire_before_drain_then_recreate(self):
        self.enterContext(patch.object(settings_ext, "_PROFILES_DIR", str(self.folder.parent)))
        card = self.folder.with_suffix(".json")
        card.write_text("{}")
        await self.skill("sizes")
        old = self.start()
        stream = await self.open_chat()
        observed = []
        handles = []

        async def stop(pid):
            observed.append(self.rt.context_valid(old))
            transient = Session(pid, pid, "Temporary", str(self.folder))
            self.addCleanup(transient.shutdown)
            handles.append(transient)
            transient.conversation_store.count_all()

        self.app.state.ase_engine = SimpleNamespace(stop_session=stop)
        await settings_ext.delete_profile(self.pid, self.request)
        card.write_text("{}")
        new = Session(self.pid, self.pid, "New", str(self.folder))
        self.addCleanup(new.shutdown)
        new.conversation_store.append("user", "new")
        frames = [json.loads(s.removeprefix("data: ")) async for s in stream]
        self.assertTrue(frames[-1]["cancelled"])
        with self.assertRaises(ValueError):
            self.rt.store.bind_messages(old.id, assistant_message_id=1)
        self.assertEqual(observed, [False])
        self.assertIsNone(handles[0]._store)
        self.assertNotEqual(self.session.runtime_instance, new.runtime_instance)
        self.assertFalse(self.session.save_runtime_state())
        with self.assertRaises(RuntimeError):
            self.session.conversation_store.append("assistant", "late")
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(self.rt.skills.list(self.pid), [])
        self.assertEqual(self.rt.workspaces.versions(self.pid, "sizes.txt"), [])
        self.assertEqual(new.conversation_store.count_all(), 1)

    async def test_replaced_card_during_drain_aborts_cleanup(self):
        self.enterContext(patch.object(settings_ext, "_PROFILES_DIR", str(self.folder.parent)))
        card = self.folder.with_suffix(".json")
        card.write_text("{}")
        replacement = card.with_suffix(".new")
        replacement.write_text('{"display_name":"replacement"}')

        async def replace(pid):
            replacement.replace(card)

        self.app.state.ase_engine = SimpleNamespace(stop_session=replace)
        with self.assertRaises(settings_ext.HTTPException) as caught:
            await settings_ext.delete_profile(self.pid, self.request)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("replacement", card.read_text())

    async def test_cleanup_retry_only_touches_detached_directory(self):
        self.enterContext(patch.object(settings_ext, "_PROFILES_DIR", str(self.folder.parent)))
        card = self.folder.with_suffix(".json")
        card.write_text("{}")
        marker = self.folder / "item.txt"
        marker.write_text("old")
        remove = shutil.rmtree

        def busy(path):
            if Path(path) == self.folder:
                raise PermissionError()
            remove(path)

        async def recreate(delay):
            self.assertFalse(self.folder.exists())
            self.folder.mkdir()
            card.write_text("{}")
            marker.write_text("new")

        with patch.object(settings_ext.shutil, "rmtree", side_effect=busy), \
                patch.object(settings_ext.asyncio, "sleep", side_effect=recreate):
            await settings_ext.delete_profile(self.pid, self.request)
        self.assertEqual(marker.read_text(), "new")
        self.assertFalse(list(self.folder.parent.glob(".retired-*")))
