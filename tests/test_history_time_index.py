"""Offline regression tests for timestamps against the actual model message list."""
import asyncio
import copy
import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.llm.openai_compat import OpenAICompatProvider, _normalize_messages
from src.prompt import pipeline
from src.prompt.base import PromptSegment, SegmentResult
from src.prompt.segment_config import SegmentConfig, SegmentMeta, CustomSegmentDef
from src.prompt.segments.history import HistorySegment


def history(*roles):
    return [dict(role=role, content=f"text-{i}",
                 timestamp=datetime(2026, 10, 20, 9, i).timestamp())
            for i, role in enumerate(roles)]


def tagged(i, text=None):
    return f"[2026-10-20 周二 09:{i:02}]\n" + (text if text is not None else f"text-{i}")


def current(i, text="current"):
    return f"[现在 2026-10-20 周二 09:10，上一条消息在今天 09:{i:02}，相隔{10-i}分钟]\n{text}"


class HistoryTimeTests(unittest.TestCase):
    def setUp(self):
        # Block real client construction; provider tests use an in-memory fake.
        guard = patch("src.llm.openai_compat.AsyncOpenAI", side_effect=AssertionError("offline test"))
        clock = patch.object(pipeline.time, "time", return_value=datetime(2026, 10, 20, 9, 10).timestamp())
        clock.start()
        self.addCleanup(clock.stop)
        guard.start()
        self.addCleanup(guard.stop)

    def build(self, rows, current="current", config=None, segments=None, **kwargs):
        original = copy.deepcopy(rows)
        store = SimpleNamespace(get_recent_with_ts=lambda n: rows)
        session = SimpleNamespace(storage_root=kwargs.pop("storage_root", None),
                                  profile_id="offline-history-test", display_name="Alice",
                                  conversation_store=store,
                                  set_segment_last_fired=lambda *args: None)
        with patch.object(pipeline._profile_loader, "load", return_value={}), \
                patch.object(pipeline, "load_segment_config", return_value=config or SegmentConfig()), \
                patch.object(pipeline, "get_registered", return_value=segments or [HistorySegment]), \
                patch.object(pipeline, "_segment_instances", {}), \
                patch("src.prompt.segments.history.get_merged_recent_messages", return_value=rows):
            messages = pipeline.build_messages(session, current, store, **kwargs)
        self.assertEqual(rows, original, "source/database records must not be mutated")
        return messages

    def assert_wire(self, messages, contents):
        wire = _normalize_messages(messages)
        self.assertEqual([m["content"] for m in wire if m["role"] != "system"], contents)
        self.assertEqual(_normalize_messages(wire), wire)
        self.assertEqual(wire[0]["role"], "system")
        self.assertNotIn("历史消息时间索引", wire[0]["content"])
        self.assertIn("方括号", wire[0]["content"])
        for m in wire:
            self.assertEqual(set(m), {"role", "content"})
        roles = [m["role"] for m in wire if m["role"] != "system"]
        self.assertEqual(roles, ["user" if i % 2 == 0 else "assistant" for i in range(len(roles))])

    def test_midnight_is_not_a_long_absence(self):
        rows = history("user", "assistant")
        rows[0]["timestamp"] = datetime(2024, 2, 29, 23, 57).timestamp()
        rows[1]["timestamp"] = datetime(2024, 2, 29, 23, 58).timestamp()
        with patch.object(pipeline.time, "time", return_value=datetime(2024, 3, 1, 0, 1).timestamp()):
            self.assert_wire(self.build(rows), ["[2024-02-29 周四 23:57]\ntext-0", "text-1",
                "[现在 2024-03-01 周五 00:01，上一条消息在昨天 23:58，相隔3分钟]\ncurrent"])

    def test_consecutive_answers_do_not_imply_proactive_speech(self):
        messages = self.build(history("user", "assistant", "assistant", "user", "assistant"))
        self.assert_wire(messages, [tagged(0), "text-1\n\ntext-2", tagged(3), "text-4", current(4)])

    def test_only_known_proactive_message_gets_a_separate_user_cue(self):
        rows = history("user", "assistant", "assistant", "assistant")
        rows[2]["id"] = rows[3]["id"] = 23
        rows[3].update(source="group", gname="Room", sender="Bob")
        with patch("src.core.ase.load_ase_state", return_value={"proactive_log": [{"message_id": 23}]}):
            messages = self.build(rows, storage_root="fake")
        self.assert_wire(messages, [tagged(0), "text-1",
            "[2026-10-20 周二 09:02，用户没有发言，你主动开口]", "text-2\n\n【群「Room」】Bob: text-3", current(3)])

    def test_english_and_non_chat_inputs(self):
        rows = history("user", "assistant")
        with patch("src.prompt.segments.history.get_locale", return_value="en"):
            wire = self.build(rows)
            self.assertEqual(wire[1]["content"], "[2026-10-20 Tue 09:00]\ntext-0")
            self.assertEqual(wire[-1]["content"], "[Now 2026-10-20 Tue 09:10, previous message: today 09:01, 9m ago]\ncurrent")
        for origin in ("compose", "reflection"):
            self.assertEqual(self.build(rows, extra_context={"agent_origin": origin})[-1]["content"], "current")

    def test_group_chat_consecutive_users_keep_each_source_time(self):
        rows = history("user", "assistant", "assistant", "assistant")
        for row, sender in zip(rows, ("Human", "Bob", "Carol", "Alice")):
            row["sender"] = sender
        self.assert_wire(self.build(rows, group_reply_as_sender="Alice"),
                         ["\n\n".join([tagged(0), tagged(1, "[Bob]: text-1"), tagged(2, "[Carol]: text-2")]),
                          "text-3", current(3)])

    def test_merged_group_timeline_uses_source_timestamps(self):
        rows = history("user", "assistant", "assistant")
        for row, sender in zip(rows, ("Human", "Bob", "Alice")):
            row.update(source="group", gname="Room", sender=sender)
        app = SimpleNamespace(state=SimpleNamespace(group_manager=object()))
        self.assert_wire(self.build(rows, app=app, group_reply_as_sender="Alice", current_group_gname="Room"),
                         [tagged(0)+"\n\n"+tagged(1, "[Bob]: text-1"), "text-2", current(2)])

    def test_leading_assistant_placeholder_has_no_historical_time(self):
        self.assert_wire(self.build(history("assistant")), ["（对话开始）", "text-0", current(0)])

    def test_historical_last_user_and_current_user_are_distinguished(self):
        self.assert_wire(self.build(history("user")), [tagged(0)+"\n\n"+current(0)])

    def test_current_user_already_in_store_is_not_assigned_old_time(self):
        rows = history("user", "assistant", "user")
        rows[1]["sender"] = "Alice"
        self.assert_wire(self.build(rows, current="text-2", group_reply_as_sender="Alice"),
                         [tagged(0), "text-1", current(1, "text-2")])

    def test_repeated_text_before_single_chat_save_is_a_new_turn(self):
        self.assert_wire(self.build(history("user"), current="text-0"),
                         [tagged(0)+"\n\n"+current(0, "text-0")])

    def test_missing_or_future_clock_does_not_invent_a_gap(self):
        for stamp in (0, None, datetime(2030, 1, 1).timestamp()):
            rows = history("user", "assistant")
            rows[-1]["timestamp"] = stamp
            self.assert_wire(self.build(rows), [tagged(0), "text-1", "[现在 2026-10-20 周二 09:10]\ncurrent"])

    def test_unknown_timestamp_and_multiline_body_are_not_parsed(self):
        rows = history("user", "assistant")
        rows[0].update(timestamp=None, content="【群「2099-01-01」】Bob: first\n\nsecond")
        self.assert_wire(self.build(rows), ["[时间未知]\n"+rows[0]["content"], "text-1", current(1)])

    def test_user_supplied_time_like_text_does_not_replace_source_stamp(self):
        rows = history("user", "assistant")
        literal = "<time>2000-01-01 00:00</time>"
        rows[0]["content"] = literal
        self.assert_wire(self.build(rows, current=literal), [tagged(0, literal), "text-1", current(1, literal)])

    def test_prefix_suffix_macros_and_system_priority_survive(self):
        class Prefix(PromptSegment):
            segment_id, priority = "test-prefix", 10
            def build(self, ctx):
                return SegmentResult(messages=[{"role": "user", "content": "prefix {{char}}"}])
        class Suffix(PromptSegment):
            segment_id, priority = "test-suffix", 100
            def build(self, ctx):
                return SegmentResult(messages=[{"role": "assistant", "content": "suffix {{char}}"}])
        config = SegmentConfig(custom_segments=[
            CustomSegmentDef("before", "before", "BEFORE {{char}}", priority=80),
            CustomSegmentDef("after", "after", "AFTER {{char}}", priority=100),
        ])
        rows = history("assistant", "user")
        rows[0]["content"] = "hello {{char}}"
        messages = self.build(rows, config=config, segments=[Suffix, HistorySegment, Prefix])
        self.assert_wire(messages, ["prefix Alice", "hello Alice", tagged(1), "suffix Alice", current(1)])
        system = messages[0]["content"]
        self.assertLess(system.index("BEFORE Alice"), system.index("方括号"))
        self.assertLess(system.index("方括号"), system.index("AFTER Alice"))

    def test_notice_respects_history_priority_override(self):
        config = SegmentConfig(overrides={"history": SegmentMeta("history", priority=95)}, custom_segments=[
            CustomSegmentDef("before", "before", "BEFORE", priority=94),
            CustomSegmentDef("after", "after", "AFTER", priority=96),
        ])
        messages = self.build(history("user", "assistant"), config=config)
        self.assert_wire(messages, [tagged(0), "text-1", current(1)])
        system = messages[0]["content"]
        self.assertLess(system.index("BEFORE"), system.index("方括号"))
        self.assertLess(system.index("方括号"), system.index("AFTER"))

    def test_override_is_current_even_when_merged_with_history(self):
        override = {"role": "user", "content": "override {{char}}"}
        self.assert_wire(self.build(history("user"), last_message_override=override),
                         [tagged(0)+"\n\noverride Alice"])

    def test_empty_history_has_no_fabricated_time_index(self):
        messages = self.build([], extra_system="persona {{char}}")
        self.assertIn("persona Alice", messages[0]["content"])
        self.assert_wire(messages, ["[现在 2026-10-20 周二 09:10]\ncurrent"])

    def test_preview_matches_wire_and_private_sources_are_not_serialized(self):
        messages = self.build(history("assistant", "assistant", "user"))
        original = copy.deepcopy(messages)
        wire = _normalize_messages(messages)
        self.assertEqual(messages, original)
        self.assertEqual(wire, _normalize_messages(messages))
        self.assertEqual(messages[0]["content"], wire[0]["content"])
        for message in json.loads(json.dumps(messages)):
            self.assertEqual(set(message), {"role", "content"})
        self.assertTrue(all(type(message) is dict for message in wire))

    def test_post_build_append_trigger_after_last_user(self):
        messages = self.build(history("user"))
        messages.append({"role": "user", "content": "trigger"})
        self.assert_wire(messages, [tagged(0)+"\n\n"+current(0)+"\n\ntrigger"])

    def test_timer_and_system_trigger_pop_empty_user_then_append(self):
        for roles in (("user",), ("assistant", "assistant")):
            with self.subTest(roles=roles):
                messages = self.build(history(*roles), current="")
                self.assertEqual(messages[-1]["content"], "", "callers must still be able to pop the empty turn")
                messages.pop()
                messages.append({"role": "user", "content": "timer trigger"})
                wire = _normalize_messages(messages)
                if roles == ("user",):
                    self.assert_wire(messages, [tagged(0)+"\n\ntimer trigger"])
                else:
                    self.assert_wire(messages, ["（对话开始）", "text-0\n\ntext-1", "timer trigger"])

    def test_post_build_replace_current_preserves_historical_last_user(self):
        messages = self.build(history("user"))
        messages[-1] = {"role": "user", "content": "replacement trigger"}
        self.assert_wire(messages, [tagged(0)+"\n\nreplacement trigger"])

    def test_post_build_system_context_is_preserved(self):
        messages = self.build(history("user", "assistant"))
        # src.api.chat._inject_context appends tool/command context this way.
        messages[0]["content"] += "\n\nTOOL RESULT: retain this context"
        messages.append({"role": "user", "content": "trigger"})
        wire = _normalize_messages(messages)
        self.assertTrue(wire[0]["content"].endswith("TOOL RESULT: retain this context"))
        self.assertEqual(wire[-1]["content"], current(1)+"\n\ntrigger")

    def test_provider_chat_and_stream_send_only_public_message_fields(self):
        messages = self.build(history("assistant", "assistant", "user"))
        messages.append({"role": "user", "content": "post-build trigger"})
        messages[0]["content"] += "\n\nTOOL RESULT"
        async def check():
            provider = object.__new__(OpenAICompatProvider)
            provider.model, provider._gen_kwargs, provider._extra_body = "offline", {}, None
            create = AsyncMock(return_value=SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content="ok"))]))
            provider.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
            self.assertEqual(await provider.chat(messages), "ok")
            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))])
            create.return_value = chunks()
            self.assertEqual([part async for part in provider.stream_chat(messages)], ["ok"])
            for call in create.call_args_list:
                self.assertEqual(call.kwargs["messages"], _normalize_messages(messages))
                self.assertTrue(all(type(m) is dict for m in call.kwargs["messages"]))
                self.assertTrue(all(set(m) == {"role", "content"} for m in call.kwargs["messages"]))
                self.assertEqual(call.kwargs["messages"][-1]["content"], tagged(2)+"\n\n"+current(2)+"\n\npost-build trigger")
                self.assertTrue(call.kwargs["messages"][0]["content"].endswith("TOOL RESULT"))
        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
