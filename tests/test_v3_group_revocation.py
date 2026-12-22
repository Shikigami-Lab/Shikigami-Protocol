import asyncio
from contextlib import ExitStack
from datetime import date
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.core.group_manager import GroupManager
from src.memory.conversation_store import ConversationStore
from src.memory.merged_history import get_merged_messages_for_date, get_merged_recent_messages, memory_extraction_sources
from src.memory.source_policy import SourcePolicy


class GroupRevocationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.mgr = GroupManager(storage_root=self.root)
        self.app = SimpleNamespace(state=SimpleNamespace(group_manager=self.mgr))
        self.members = [{"profile_id": pid, "name": pid} for pid in ("a", "b")]
        self.gid = self.mgr.create_group("test", self.members)["group_id"]
        self.group = self.mgr.get_conversation_store(self.gid)
        self.addCleanup(self.group.close)
        self.stream = "group:" + self.gid
        self.mid = self.group.append("user", "FIRST")
        self.sessions = {}
        for pid in ("a", "b", "c"):
            root = self.root / "profiles" / pid
            store = ConversationStore(root)
            self.addCleanup(store.close)
            self.sessions[pid] = SimpleNamespace(storage_root=root, profile_id=pid, conversation_store=store)

    def recent(self, pid, merge=True):
        profile = {"memory_config": {"group_chat_merge_into_history": merge}}
        return [m["content"] for m in get_merged_recent_messages(self.sessions[pid], self.app, profile, 5)]

    def test_group_removed_before_or_during_summary(self):
        import asyncio
        from datetime import date
        from src.memory.memory_manager import MemoryManager
        calls = []
        session = self.sessions["a"]
        day = date.today().isoformat()
        card = {"memory_config": {"group_chat_merge_into_history": True}}
        self.app.state.config = SimpleNamespace(get_active_llm_preset=lambda: {"model": "fake"})
        mgr = MemoryManager("a", str(session.storage_root),
                            {"enabled": True, "day_summary_enabled": True})
        self.addCleanup(mgr.shutdown)
        batch = get_merged_messages_for_date(session, self.app, card, day)
        self.assertTrue(batch)

        async def fake_stream(messages):
            calls.append(True)
            self.mgr.update_group(self.gid, {"participants": self.members[1:]})
            yield "Unpublishable"

        with patch("src.llm.registry.get_provider", return_value=SimpleNamespace(stream_chat=fake_stream)):
            for _ in range(2):
                value = asyncio.run(mgr.generate_day_summary(day, session.conversation_store,
                    card, self.app, day_msgs_override=batch, force=True))
                self.assertIsNone(value)
        self.assertEqual(calls, [True])
        self.assertFalse(mgr.day_store.has_summary_for(day))

    def test_switching_off_merge_prevents_commit_even_after_reenable(self):
        from datetime import date
        from src.api.settings_ext import save_profile_memory_config, ProfileMemoryConfigBody
        from src.memory.memory_manager import MemoryManager
        import asyncio
        import json
        root = self.root / "profiles"
        session = self.sessions["a"]
        day = date.today().isoformat()
        card = {"memory_config": {"group_chat_merge_into_history": True}}
        (root / "a.json").write_text(json.dumps(card), encoding="utf-8")
        self.app.state.config = SimpleNamespace(get_active_llm_preset=lambda: {"model": "fake"})
        mgr = MemoryManager("a", str(session.storage_root),
                            {"enabled": True, "day_summary_enabled": True})
        self.addCleanup(mgr.shutdown)
        self.app.state.memory_managers = {"a": mgr}
        batch = get_merged_messages_for_date(session, self.app, card, day)
        calls = []

        async def change_during_send(messages):
            for value in (False, True):
                await save_profile_memory_config("a",
                    ProfileMemoryConfigBody(group_chat_merge_into_history=value),
                    SimpleNamespace(app=self.app))
            calls.append(True)
            yield "Outdated"

        with patch("src.api.settings_ext._PROFILES_DIR", str(root)), patch(
                "src.llm.registry.get_provider", return_value=SimpleNamespace(stream_chat=change_during_send)):
            for _ in range(2):
                result = asyncio.run(mgr.generate_day_summary(day, session.conversation_store,
                    card, self.app, day_msgs_override=batch, force=True))
                self.assertIsNone(result)
        self.assertEqual(calls, [True])
        self.assertFalse(mgr.day_store.has_summary_for(day))

    def test_switch_during_backfill_stops_next_date(self):
        import asyncio
        from datetime import date, datetime, timedelta
        from src.memory.memory_manager import MemoryManager
        session = self.sessions["a"]
        mgr = MemoryManager("a", str(session.storage_root), {"enabled": True})
        self.addCleanup(mgr.shutdown)
        yesterday = date.today() - timedelta(days=1)
        with patch("src.memory.conversation_store.time.time",
                   return_value=datetime.combine(yesterday, datetime.min.time()).timestamp()+3600):
            self.group.append("user", "EARLIER")
        self.app.state.config = SimpleNamespace(get_active_llm_preset=lambda: {"model": "fake"})
        sent = []

        async def stream(messages):
            sent.append(True)
            SourcePolicy(session.storage_root).merge_changed()
            yield "No access"

        with patch("src.llm.registry.get_provider", return_value=SimpleNamespace(stream_chat=stream)):
            result = asyncio.run(mgr.generate_day_summaries_range(
                yesterday.isoformat(), 2, session.conversation_store, {}, self.app, session=session))
        self.assertEqual(sent, [True])
        self.assertFalse(result["generated"])
        self.assertTrue(result["cancelled"])

    def test_group_prompt_with_contribution_from_another_group(self):
        session = self.sessions["a"]
        policy = SourcePolicy.for_session(session)
        snapshot = policy.snapshot("group:other")
        with snapshot.capture():
            self.assertEqual(self.recent("a"), ["FIRST"])
        policy.merge_changed()
        self.assertFalse(snapshot.current())
        own = policy.snapshot(self.stream)
        with own.capture():
            self.assertEqual(self.recent("a"), ["FIRST"])
        policy.merge_changed()
        self.assertTrue(own.current())

    def test_leave_and_rejoin(self):
        self.assertEqual(self.recent("a"), ["FIRST"])
        self.assertEqual(self.recent("a", False), [])
        self.assertEqual(self.recent("a"), ["FIRST"])
        self.mgr.update_group(self.gid, {"participants": self.members[1:]})
        self.group.append("user", "GAP")
        self.mgr.update_group(self.gid, {"participants": self.members})
        self.group.append("user", "NEW")
        self.assertEqual(self.recent("a"), ["NEW"])
        self.assertEqual(self.recent("b"), ["FIRST", "GAP", "NEW"])

    def policy(self, pid):
        return SourcePolicy(self.sessions[pid].storage_root, "fixture-" + pid)

    def test_reverse_index_restart_and_old_generation(self):
        a, b, c = (self.policy(pid) for pid in "abc")
        for policy in (a, b):
            for gen in ("old", "new"):
                policy.register_evidence(gen, "entry", self.stream, self.mid)
        a.register_evidence("new", "entry", "single", 9, independent=True)
        b.register_evidence("new", "entry", "single", 9)
        c.register_evidence("old", "entry", "single", 9)
        self.assertEqual(a.visible_evidence("new", "entry", merge_enabled=False), [("single", 9)])
        self.assertEqual(len(a.visible_evidence("new", "entry")), 2)
        self.mgr.update_group(self.gid, {"participants": self.members[1:]})
        self.assertEqual(a.visible_evidence("old", "entry"), [])
        self.assertEqual(a.visible_evidence("new", "entry"), [("single", 9)])
        self.assertEqual(b.visible_evidence("old", "entry"), [(self.stream, self.mid)])
        self.mgr.update_group(self.gid, {"participants": self.members})
        self.assertEqual(a.visible_evidence("old", "entry"), [])
        with patch.object(self.mgr.source_policy, "resume_cleanup", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.mgr.delete_group(self.gid)
        self.assertFalse((self.root / "groups" / self.gid).exists())
        restarted = GroupManager(storage_root=self.root)
        self.assertIsNone(self.policy("b").filter_content(self.stream, self.mid, "FIRST", purpose="explicit"))
        self.assertEqual(self.policy("b").visible_evidence("old", "entry"), [])
        self.assertEqual(b.visible_evidence("new", "entry"), [])
        self.assertEqual(c.visible_evidence("old", "entry"), [("single", 9)])
        receipts = []
        self.assertEqual(restarted.source_policy.resume_cleanup(cleanup=lambda *r: receipts.append(r)), 2)
        self.assertEqual({(r[0], r[2]) for r in receipts}, {("b", "old"), ("b", "new")})
        self.assertEqual(restarted.source_policy.resume_cleanup(self.stream), 0)
        with self.assertRaises(ValueError):
            b.register_evidence("old", "late", self.stream, self.mid)

    def test_api_member_patch_and_message_withdrawal(self):
        from src.api.groups import UpdateGroupBody, delete_group_message, update_group
        req = SimpleNamespace(app=self.app)
        a = self.policy("a")
        second = self.group.append("user", "SECOND")
        a.register_evidence("old", "first", self.stream, self.mid)
        a.register_evidence("old", "second", self.stream, second)
        asyncio.run(delete_group_message(req, self.gid, 0))
        self.assertEqual(a.visible_evidence("old", "first"), [])
        self.assertEqual(a.visible_evidence("old", "second"), [(self.stream, second)])
        asyncio.run(update_group(req, self.gid, UpdateGroupBody(display_name="renamed")))
        self.assertEqual(self.recent("a"), ["SECOND"])
        asyncio.run(update_group(req, self.gid, UpdateGroupBody(participants=[])))
        self.assertEqual(self.recent("a"), [])
        self.assertEqual(a.visible_evidence("old", "second"), [])

    def test_cached_reader_scoped_by_profile_and_rechecked(self):
        session = self.sessions["a"]
        sources = memory_extraction_sources(session, self.app, {})
        reader = sources[self.stream]
        row = reader.memory_messages_after(0, 1)[0]
        self.policy("a").restrict(self.stream, self.mid, "deny_model")
        self.assertFalse(reader.has_memory_evidence(row))
        self.assertEqual(reader.memory_messages_after(0, 1), [])
        self.assertEqual(self.recent("a"), [])
        self.assertEqual(self.recent("b"), ["FIRST"])
        self.assertEqual(get_merged_messages_for_date(session, self.app, {}, date.today().isoformat()), [])
        self.assertEqual(self.group.get_all()[0].content, "FIRST")

    def run_chat(self, stream, *, merge=False):
        from src.api import groups
        for session in self.sessions.values():
            session.save_runtime_state = lambda: None
        self.app.state.session_manager = SimpleNamespace(get_by_id=self.sessions.get)
        self.app.state.config = SimpleNamespace(get_active_llm_preset=lambda: {"model": "mock"})

        async def run():
            response = await groups.group_chat(self.gid, SimpleNamespace(app=self.app),
                                               groups.GroupChatRequest(message="INPUT"))
            return [event async for event in response.body_iterator]

        def build(session, msg, reader, **kw):
            if merge:
                return get_merged_recent_messages(session, self.app, {}, 5)
            return reader.get_recent()

        with ExitStack() as stack:
            for name in ("log_chat_request", "log_llm_call", "log_llm_response"):
                stack.enter_context(patch.object(groups, name))
            stack.enter_context(patch.object(groups.broadcast, "push"))
            stack.enter_context(patch.object(groups, "get_effective_max_history_turns", return_value=3))
            stack.enter_context(patch.object(groups, "preset_config_missing", return_value=False))
            stack.enter_context(patch("src.api.chat._fire_memory_tasks"))
            stack.enter_context(patch.object(groups, "build_messages", side_effect=build))
            stack.enter_context(patch.object(groups, "get_provider", return_value=SimpleNamespace(stream_chat=stream)))
            return asyncio.run(run())

    def test_empty_member_reply_never_creates_a_placeholder(self):
        self.mgr.update_group(self.gid, {"orchestrator": "fixed"})
        store = self.mgr.get_conversation_store(self.gid)
        async def empty(messages):
            yield ""
        with patch.object(store, "append", wraps=store.append) as append:
            frames = self.run_chat(empty)
        self.assertTrue(any("empty or error response" in frame for frame in frames))
        self.assertFalse(any(c.args[0] == "assistant" for c in append.call_args_list))

    def test_multiple_speakers_with_group_lookup_only(self):
        self.mgr.update_group(self.gid, {"orchestrator": "fixed"})
        self.app.state.group_manager = SimpleNamespace(get_group=self.mgr.get_group,
                                                       get_conversation_store=self.mgr.get_conversation_store)
        from src.memory.v3.turns import TurnLedger
        for pid in "ab":
            session = self.sessions[pid]
            session.profile_instance = TurnLedger(session.conversation_store).instance
        member = self.sessions["a"]
        SourcePolicy.for_session(member).restrict(self.stream, self.mid, "deny_model")
        calls = []

        async def stream(messages):
            calls.append([m["content"] for m in messages])
            yield "OUTPUT"

        self.run_chat(stream)
        self.assertEqual(calls, [["INPUT"], ["FIRST", "INPUT", "OUTPUT"]])
        self.assertEqual([r.sender for r in self.group.get_all()[-2:]], ["a", "b"])

    def test_group_stream_ignores_deletion_of_unused_group(self):
        self.mgr.update_group(self.gid, {"max_replies_per_turn": 1})
        unused = self.mgr.create_group("unused", self.members)["group_id"]

        async def stream(messages):
            yield "INITIAL "
            self.mgr.delete_group(unused)
            yield "FINAL"

        events = self.run_chat(stream)
        self.assertIn("FINAL", str(events))
        self.assertEqual(self.group.get_all()[-1].content, "INITIAL FINAL")

    def test_group_stream_rechecks_another_group_in_the_prompt(self):
        self.mgr.update_group(self.gid, {"max_replies_per_turn": 1})
        other = self.mgr.create_group("linked", self.members)["group_id"]
        store = self.mgr.get_conversation_store(other)
        self.addCleanup(store.close)
        store.append("user", "LINKED_SOURCE")
        calls = []

        async def stream(messages):
            calls.append(messages)
            self.mgr.delete_group(other)
            yield "REVOKED"

        events = self.run_chat(stream, merge=True)
        self.assertIn("LINKED_SOURCE", str(calls))
        self.assertNotIn("REVOKED", str(events))
        self.assertEqual([r.content for r in self.group.get_all()], ["FIRST", "INPUT"])

    def test_leave_during_stream_drops_response_before_commit(self):
        self.mgr.update_group(self.gid, {"participants": self.members[:1]})
        calls = []

        async def stream(messages):
            calls.append(messages)
            self.mgr.update_group(self.gid, {"participants": []})
            yield "STALE"

        events = self.run_chat(stream)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("STALE", str(events))
        self.assertEqual([r.content for r in self.group.get_all()], ["FIRST", "INPUT"])
