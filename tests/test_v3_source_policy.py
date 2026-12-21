import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.agent.business_tools import HistoryContextArgs, HistorySearchArgs, _history_context, _history_search
from src.memory.conversation_store import ConversationStore
from src.memory.merged_history import memory_extraction_sources
from src.memory.source_policy import SourcePolicy


class SourcePolicyTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = ConversationStore(root)
        self.addCleanup(self.store.close)
        self.session = SimpleNamespace(id="p", storage_root=root, _store=self.store, conversation_store=self.store,
                                       profile_id="p")
        self.policy = SourcePolicy(root)

    def test_filter_before_search_paging_and_neighbors(self):
        a = self.store.append("user", "VISIBLE BLOCKED")
        b = self.store.append("user", "BLOCKED")
        c = self.store.append("user", "ANCHOR")
        self.policy.restrict("single", a, "deny_model", content="VISIBLE BLOCKED", start=8, end=15)
        self.policy.restrict("single", b, "deny_model")
        for order in ("oldest", "relevance"):
            result = _history_search(self.session, HistorySearchArgs(query="BLOCKED", order=order))
            self.assertEqual(result["messages"], [])
        page = _history_search(self.session, HistorySearchArgs(offset=1, limit=1))
        self.assertEqual([m["content"] for m in page["messages"]], ["VISIBLE "])
        self.assertFalse(page["has_more"])
        context = _history_context(self.session, HistoryContextArgs(message_id=c, before=1))
        self.assertEqual([m["id"] for m in context["messages"]], [a, c])
        self.assertNotIn("BLOCKED", str(context))
        self.assertFalse(_history_context(self.session, HistoryContextArgs(message_id=b))["ok"])
        self.assertEqual(self.store.get_all()[0].content, "VISIBLE BLOCKED")

    def test_instance_fallback_stale_content_and_in_flight_read(self):
        mid = self.store.append("user", "abc")
        first = SourcePolicy(self.store.storage_root, "one")
        second = SourcePolicy(self.store.storage_root, "two")
        self.assertFalse(first.path.exists())
        self.assertEqual(self.store.get_recent()[0]["content"], "abc")
        self.assertFalse(first.path.exists())
        with self.assertRaisesRegex(sqlite3.OperationalError, "policy changed"):
            with self.store.model_messages():
                first.restrict("single", mid, "deny_model", content="abc", start=1, end=2)
        self.assertEqual(self.store.get_recent()[0]["content"], "ac")
        self.assertIsNone(first.filter_content("single", mid, "abcd", purpose="explicit"))
        self.assertEqual(second.filter_content("single", mid, "abc", purpose="automatic"), "abc")
        self.policy.restrict("single", mid, "deleted")
        self.assertIsNone(second.filter_content("single", mid, "abc", purpose="explicit"))
        self.assertFalse(hasattr(self.session, "profile_instance"))

    def test_explicit_only_is_not_reextracted(self):
        for intent in ("forgotten", "archive", "no_proactive", "no_record", "no_record_current_ok"):
            mid = self.store.append("user", intent)
            self.policy.restrict("single", mid, intent)
        rows = _history_search(self.session, HistorySearchArgs(order="oldest"))["messages"]
        self.assertEqual([r["content"] for r in rows], ["forgotten", "archive", "no_proactive"])
        from src.usage.context import scope
        with scope("p", "tools_reflection"):
            self.assertEqual(_history_search(self.session, HistorySearchArgs())["messages"], [])
            self.assertFalse(_history_context(self.session, HistoryContextArgs(message_id=1))["ok"])
        self.assertEqual(self.policy.filter_content("single", mid, "text", purpose="current"), "text")
        self.assertEqual(self.store.memory_turn_batch_after(0, 5), [])
        self.assertEqual(self.store.get_recent_with_ts(), [])
        self.assertEqual(self.store.rolling_range(1, mid), [])

    def test_provider_requests_and_legacy_reopen(self):
        from src.memory.memory_manager import MemoryManager
        from src.prompt.segments.history import HistorySegment

        root = self.session.storage_root
        mid = self.store.append("user", "ALLOWED BLOCKED")
        before = self.store.source_revision
        self.policy.restrict("single", mid, "deny_model", content="ALLOWED BLOCKED", start=8, end=15)
        self.assertNotEqual(self.store.source_revision, before)
        self.store.append("user", "TAIL")
        calls = []

        async def stream(messages):
            calls.append(messages)
            yield "[]"

        app = SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(
            user_name="U", get_active_llm_preset=lambda: {"model": "mock"})))
        with patch("src.memory.memory_manager.log_memory_startup"), patch(
                "src.llm.registry.get_provider", return_value=SimpleNamespace(stream_chat=stream)):
            manager = MemoryManager("p", root, profile_memory_cfg={
                "enabled": True, "rolling_summary_enabled": True, "extraction_frequency": 1})
            manager.rolling.update("BLOCKED", mid, source_revision=before)
            self.assertIsNone(manager.rolling_data_for(self.store))
            with patch.object(manager, "_rolling_segment_enabled", return_value=True):
                asyncio.run(manager.maybe_update_rolling_summary(self.store, {}, app, force_all=True))
            self.assertEqual(len(calls), 1)
            sources = memory_extraction_sources(self.session, app, {})
            asyncio.run(manager.auto_extract(sources, {}, app, first_message=("single", mid)))
            self.assertEqual(len(calls), 2)
        legacy = ConversationStore(root)
        self.addCleanup(legacy.close)
        self.session.conversation_store = legacy
        ctx = SimpleNamespace(extras={}, session=self.session, profile={}, n_history_turns=5, user_msg="NEXT")
        calls.append(HistorySegment().build(ctx).messages)
        for request in calls:
            self.assertIn("ALLOWED", str(request))
            self.assertNotIn("BLOCKED", str(request))

    def test_proactive_candidates_and_material(self):
        from src.core.topics.sources.conversation_recall import ConversationRecallTopicSource
        from src.memory.conversation_store import Message

        text = "I finished sorting ALLOWED BLOCKED"
        self.store.save_all([Message("user", text, (datetime.now() - timedelta(days=4)).timestamp(), id=7)])
        topic = ConversationRecallTopicSource()
        ctx = SimpleNamespace(session=self.session, profile_id="p", recently_used=[], memory_manager=None)
        old = topic.get_candidates(ctx)[0]
        self.policy.restrict("single", 7, "deny_model", content=text, start=text.index("BLOCKED"), end=len(text))
        self.assertIsNone(topic.resolve(old.item_id, ctx))
        candidate = topic.get_candidates(ctx)[0]
        material = topic.resolve(candidate.item_id, ctx)
        self.assertIn("ALLOWED", material.material)
        self.assertNotIn("BLOCKED", str((candidate, material)))
        from src.prompt.segments.ase.scene_context import AseSceneContextSegment
        ctx.extras = {"ase_chosen_topic": {"material": material.material}}
        messages = AseSceneContextSegment().build(ctx).messages
        self.assertIn("ALLOWED", str(messages))
        self.assertNotIn("BLOCKED", str(messages))


class ChatSourcePolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from src.api import chat
        from src.core.group_manager import GroupManager
        from src.core.session import Session
        from src.prompt import pipeline
        from src.prompt.segment_config import SegmentConfig
        from src.prompt.segments.history import HistorySegment

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.session = Session("p", "p", "P", str(root / "profiles" / "p"))
        self.store = self.session.conversation_store
        self.addCleanup(self.store.close)
        self.manager = GroupManager(storage_root=root)
        state = SimpleNamespace(group_manager=self.manager,
                                session_manager=SimpleNamespace(get_current=lambda: self.session),
                                config=SimpleNamespace(get_active_llm_preset=lambda: {"model": "mock"}))
        self.request = SimpleNamespace(app=SimpleNamespace(state=state))
        self.calls = []
        self.prompts = []

        async def stream(messages):
            self.calls.append(messages)
            yield "REPLY"

        def build(*args, **kwargs):
            messages = pipeline.build_messages(*args, **kwargs)
            self.prompts.append(messages)
            return messages

        self.enterContext(patch.object(pipeline._profile_loader, "load", return_value={}))
        self.enterContext(patch.object(pipeline, "load_segment_config", return_value=SegmentConfig()))
        self.enterContext(patch.object(pipeline, "get_registered", return_value=[HistorySegment]))
        self.enterContext(patch.object(pipeline, "_segment_instances", {}))
        self.enterContext(patch.object(chat, "build_messages", side_effect=build))
        self.enterContext(patch.object(chat, "get_provider", return_value=SimpleNamespace(stream_chat=stream)))
        self.enterContext(patch.object(chat, "preset_config_missing", return_value=[]))
        self.enterContext(patch.object(chat, "get_effective_max_history_turns", return_value=5))
        for name in ("log_chat_request", "log_llm_call", "log_llm_response", "log_error",
                     "_fire_memory_tasks", "_fire_portrait_burst_check", "_fire_persona_evolution_check"):
            self.enterContext(patch.object(chat, name))
        self.enterContext(patch("src.core.broadcast.broadcast.push"))
        self.enterContext(patch("src.api.memory.get_or_create_manager"))
        self.enterContext(patch("src.utils.debug_logger.log_build_timings"))

    async def send(self, key, message, **options):
        from src.api import chat
        response = await chat.chat_endpoint(self.request, chat.ChatRequest(
            message=message, request_id=key, **options))
        return response.body_iterator

    def seed_group(self):
        gid = self.manager.create_group("test", [{"profile_id": "p"}])["group_id"]
        group = self.manager.get_conversation_store(gid)
        self.addCleanup(group.close)
        group.append("user", "GROUP_PRIVATE")
        return gid

    async def test_profile_deletion_revokes_before_drain_and_rejoin_starts_at_tail(self):
        from src.api import settings_ext
        from src.core.session import Session
        from src.memory.merged_history import get_merged_recent_messages

        gid = self.seed_group()
        group = self.manager.get_conversation_store(gid)
        root = Path(self.store.storage_root)
        card = root.with_suffix(".json")
        card.write_text("{}")
        policy = SourcePolicy(root, "prior")
        source = "group:" + gid
        policy.register_evidence("old", "item", source, 1)
        state = self.request.app.state
        state.session_manager._current_id = None
        state.session_manager.remove_session = lambda pid: None
        observed = []

        async def drain(pid):
            observed.append((card.exists(), self.manager.get_group_ids_for_profile(pid),
                             policy.visible_evidence("old", "item")))
            # An independent edit during shutdown cannot grant the next instance access.
            self.manager.update_group(gid, {"participants": [{"profile_id": pid, "muted": True}]})

        state.ase_engine = SimpleNamespace(stop_session=drain)
        with patch.object(settings_ext, "_PROFILES_DIR", str(root.parent)):
            await settings_ext.delete_profile("p", self.request)
        card.write_text("{}")
        replacement = Session("p", "p", "P", str(root))
        self.addCleanup(replacement.shutdown)
        group.append("user", "BETWEEN")

        def history():
            return [row["content"] for row in get_merged_recent_messages(replacement, self.request.app, {}, 5)]

        self.assertEqual(observed, [(True, [], [])])
        self.assertEqual(self.manager.get_group_ids_for_profile("p"), [])
        self.assertEqual(history(), [])
        self.manager.update_group(gid, {"participants": [{"profile_id": "p"}]})
        group.append("user", "AFTER")
        self.assertEqual(history(), ["AFTER"])
        self.assertEqual(policy.visible_evidence("old", "item"), [])

    async def test_unrelated_group_deletion_does_not_cancel_single_reply(self):
        self.seed_group()
        unrelated = self.manager.create_group("elsewhere", [{"profile_id": "other"}])["group_id"]
        policy = SourcePolicy(self.store.storage_root)
        version = policy.version()
        stream = await self.send("independent", "INPUT")
        await anext(stream)
        self.assertIn("GROUP_PRIVATE", str(self.prompts))
        self.assertTrue(self.manager.delete_group(unrelated))
        rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertEqual([r.content for r in self.store.get_all()], ["INPUT", "REPLY"])
        self.assertFalse(rest[-1].get("cancelled"))
        self.assertEqual(policy.version(), version)

    async def test_disabled_merge_ignores_own_group_deletion(self):
        from src.prompt import pipeline
        gid = self.seed_group()
        profile = {"memory_config": {"group_chat_merge_into_history": False}}
        with patch.object(pipeline._profile_loader, "load", return_value=profile):
            stream = await self.send("single-only", "INPUT")
            await anext(stream)
            self.assertNotIn("GROUP_PRIVATE", str(self.prompts))
            self.manager.delete_group(gid)
            rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertFalse(rest[-1].get("cancelled"))
        self.assertEqual(len(self.calls), 1)

    async def test_empty_member_group_deletion_does_not_cancel_reply(self):
        gid = self.manager.create_group("empty", [{"profile_id": "p"}])["group_id"]
        stream = await self.send("empty-group", "INPUT")
        await anext(stream)
        self.assertTrue(self.manager.delete_group(gid))
        rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertFalse(rest[-1].get("cancelled"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([row.content for row in self.store.get_all()], ["INPUT", "REPLY"])

    async def test_filtered_and_capped_groups_do_not_bind_the_prompt(self):
        from src.prompt import pipeline
        capped = self.seed_group()
        hidden = self.seed_group()
        SourcePolicy(self.store.storage_root).restrict("group:" + hidden, 1, "deny_model")
        kept = self.manager.create_group("test", [{"profile_id": "p"}])["group_id"]
        group = self.manager.get_conversation_store(kept)
        self.addCleanup(group.close)
        group.append("user", "KEPT_A")
        group.append("user", "KEPT_B")
        profile = {"memory_config": {"merged_history_max_messages": 2}}
        with patch.object(pipeline._profile_loader, "load", return_value=profile):
            stream = await self.send("cap", "INPUT")
            await anext(stream)
            self.assertNotIn("GROUP_PRIVATE", str(self.prompts))
            self.assertIn("KEPT_A", str(self.prompts))
            self.assertTrue(self.manager.delete_group(capped))
            self.assertTrue(self.manager.delete_group(hidden))
            rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertFalse(rest[-1].get("cancelled"))
        self.assertEqual(len(self.calls), 1)

    async def test_merge_version_blocks_only_a_prompt_with_group_rows(self):
        policy = SourcePolicy(self.store.storage_root)
        stream = await self.send("no-contribution", "INPUT")
        await anext(stream)
        policy.merge_changed()
        rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertFalse(rest[-1].get("cancelled"))
        self.seed_group()
        stream = await self.send("contribution", "NEXT")
        await anext(stream)
        self.assertIn("GROUP_PRIVATE", str(self.prompts[-1]))
        policy.merge_changed()
        rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertTrue(rest[-1].get("cancelled"))
        self.assertEqual(len(self.calls), 1)

    async def test_deleting_merged_group_still_blocks_send(self):
        gid = self.seed_group()
        stream = await self.send("merged", "INPUT")
        await anext(stream)
        self.assertIn("GROUP_PRIVATE", str(self.prompts))
        self.manager.delete_group(gid)
        rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertTrue(rest[-1]["cancelled"])
        self.assertEqual(self.calls, [])

    async def test_leave_after_first_frame_cancels_merged_prompt(self):
        gid = self.seed_group()
        stream = await self.send("initial", "INPUT")
        first = json.loads((await anext(stream))[6:])
        self.assertEqual(first["message_role"], "user")
        self.assertIn("GROUP_PRIVATE", str(self.prompts))
        self.manager.update_group(gid, {"participants": []})
        rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertEqual(self.calls, [])
        self.assertTrue(rest[-1]["cancelled"])
        self.assertEqual([r.content for r in self.store.get_all()], ["INPUT"])
        replay = await self.send("initial", "INPUT", replay_only=True)
        self.assertEqual([json.loads(frame[6:])["turn_status"] async for frame in replay], ["cancelled"])

    async def test_leave_after_recovery_frame_blocks_final_commit(self):
        async def empty_stream(messages):
            yield ""

        gid = self.seed_group()
        provider = SimpleNamespace(stream_chat=empty_stream, recover_reply=AsyncMock(return_value="RECOVERED"))
        with patch("src.api.chat.get_provider", return_value=provider):
            stream = await self.send("recovery", "INPUT")
            await anext(stream)
            self.assertEqual(json.loads((await anext(stream))[6:])["token"], "RECOVERED")
            self.manager.update_group(gid, {"participants": []})
            rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertTrue(rest[-1]["discard_partial"])
        self.assertEqual([r.content for r in self.store.get_all()], ["INPUT"])

    async def test_revoke_after_first_reply_chunk_suppresses_followup(self):
        async def stream_chat(messages):
            yield "Allowed initial words. "
            yield "REVOKED_OUTPUT"
        gid = self.seed_group()
        with patch("src.api.chat.get_provider", return_value=SimpleNamespace(stream_chat=stream_chat)):
            stream = await self.send("policy-revocation", "QUESTION")
            await anext(stream)
            chunk = await anext(stream)
            self.assertIn("Allowed", chunk)
            self.manager.update_group(gid, {"participants": []})
            rest = [json.loads(frame[6:]) async for frame in stream]
        self.assertNotIn("REVOKED_OUTPUT", str(rest))
        self.assertTrue(rest[-1]["cancelled"])
        self.assertEqual([r.content for r in self.store.get_all()], ["QUESTION"])

    async def test_policy_checks_do_not_scale_with_reply_tokens(self):
        async def tokens(messages):
            for _ in range(32):
                yield "chunk"

        with patch("src.api.chat.get_provider", return_value=SimpleNamespace(stream_chat=tokens)), \
                patch.object(SourcePolicy, "version", autospec=True, side_effect=SourcePolicy.version) as version:
            stream = await self.send("long", "INPUT")
            await anext(stream)
            counts = [version.call_count async for frame in stream if json.loads(frame[6:]).get("token")]
            self.assertEqual(len(counts), 32)
            self.assertEqual(len(set(counts)), 1)
            self.assertGreater(version.call_count, counts[-1])
        self.assertEqual(self.store.get_all()[-1].content, "chunk" * 32)

    async def test_partial_deny_blocks_regeneration_of_original_body(self):
        text = "VISIBLE BLOCKED"
        stream = await self.send("original", text)
        frames = [json.loads(frame[6:]) async for frame in stream]
        self.assertEqual(len(self.calls), 1)
        first = frames[0]
        SourcePolicy(self.store.storage_root).restrict(
            "single", first["message_id"], "deny_model", content=text, start=8, end=len(text))
        self.calls.clear()
        self.prompts.clear()
        retry = await self.send("retry", text, regenerate_turn_id=first["turn_id"])
        result = [json.loads(frame[6:]) async for frame in retry]
        self.assertEqual(self.calls, [])
        self.assertEqual(self.prompts, [])
        self.assertTrue(result[-1]["cancelled"])
        self.assertEqual([r.content for r in self.store.get_all()], [text, "REPLY"])
