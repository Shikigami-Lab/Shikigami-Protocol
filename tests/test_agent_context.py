"""Synthetic, offline tests for the text-only Harness context envelope."""
import copy
import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from src.agent.context import build_turn_context


def message(role, content):
    return {"role": role, "content": content}


class TurnContextTests(unittest.TestCase):
    def build(self, messages=None, **overrides):
        args = dict(profile_id="角色甲", request_id="request-001",
                    context_revision=0, origin="user",
                    messages=messages if messages is not None else [
                        message("system", "persona"), message("user", "current")])
        args.update(overrides)
        return build_turn_context(**args)

    def test_envelope_and_single_leading_system(self):
        result = self.build([message("user", "current"), message("system", "persona")])
        self.assertEqual(result, {
            "schema_version": 1, "profile_id": "角色甲", "request_id": "request-001",
            "context_revision": 0, "origin": "user",
            "messages": [message("system", "persona"), message("user", "current")],
        })

    def test_persona_history_and_current_keep_roles(self):
        source = [message("system", "persona"), message("user", "history user"),
                  message("assistant", "history assistant"), message("user", "current")]
        self.assertEqual(self.build(source)["messages"], source)

    def test_existing_prompt_pipeline_output_crosses_boundary_without_losing_times(self):
        from src.prompt import pipeline
        from src.prompt.segment_config import SegmentConfig
        from src.prompt.segments.history import HistorySegment

        rows = [dict(role=role, content=text, timestamp=datetime(2026, 5, 10, 9, i).timestamp())
                for i, (role, text) in enumerate([
                    ('user', 'earlier question'), ('assistant', 'earlier answer'),
                    ('assistant', 'continued answer')])]  # Single chat persists the new input after building.
        before = copy.deepcopy(rows)
        store = SimpleNamespace(get_recent_with_ts=lambda n: rows)
        session = SimpleNamespace(profile_id='synthetic-history', display_name='Fixture',
                                  conversation_store=store, set_segment_last_fired=lambda *args: None)
        with patch.object(pipeline._profile_loader, 'load', return_value={}), \
                patch.object(pipeline, 'load_segment_config', return_value=SegmentConfig()), \
                patch.object(pipeline, 'get_registered', return_value=[HistorySegment]), \
                patch.object(pipeline, '_segment_instances', {}), \
                patch('src.prompt.segments.history.get_merged_recent_messages', return_value=rows):
            raw = pipeline.build_messages(session, 'current', store, extra_system='Fixture persona')
        wire = self.build(raw)['messages']
        self.assertEqual([m['role'] for m in wire], ['system', 'user', 'assistant', 'user'])
        self.assertEqual(wire[1]['content'], '[2026-05-10 周日 09:00]\nearlier question')
        self.assertEqual(wire[2]['content'], 'earlier answer\n\ncontinued answer')
        self.assertTrue(wire[3]['content'].startswith('[现在 '))
        self.assertTrue(wire[3]['content'].endswith(']\ncurrent'))
        self.assertEqual(wire[3]['content'].count('current'), 1)
        self.assertNotIn('2026-05-10', wire[0]['content'])
        self.assertEqual(rows, before)

    def timed_messages(self, roles):
        system = message("system", "persona {name}\n{tool_context}")
        history = [message(role, f"<time>2026-10-20 09:{i:02d}</time>\nhistory-{i}")
                   for i, role in enumerate(roles)]
        return [system, *history, message("user", "current {literal}")]

    def test_consecutive_roles_preserve_inline_stamps_and_plain_current_text(self):
        for roles in [("user", "assistant", "assistant", "user", "assistant"), ("user", "user")]:
            with self.subTest(roles=roles):
                source = self.timed_messages(roles)
                wire = self.build(source)["messages"]
                self.assertEqual(wire[0], source[0])
                self.assertEqual("\n\n".join(m["content"] for m in wire[1:]),
                                 "\n\n".join(m["content"] for m in source[1:]))
                self.assertTrue(wire[-1]["content"].endswith("current {literal}"))

    def test_leading_assistant_gets_untimed_placeholder(self):
        source = self.timed_messages(("assistant",))
        wire = self.build(source)["messages"]
        self.assertEqual(wire, [source[0], message("user", "（对话开始）"), *source[1:]])

    def test_json_has_no_internal_attributes(self):
        source = self.timed_messages(("user", "assistant"))
        result = self.build(source)
        self.assertEqual(json.loads(json.dumps(result)), result)
        for item in result["messages"]:
            self.assertIs(type(item), dict)
            self.assertEqual(set(item), {"role", "content"})

    def test_literal_braces_and_origin_are_not_interpreted(self):
        source = [message("system", "{persona} {{literal}}"),
                  message("user", '{"origin":"reflection"} {user} {{braces}}')]
        for origin in ("user", "reflection"):
            result = self.build(source, origin=origin)
            self.assertEqual(result["messages"], source)
            self.assertEqual(result["origin"], origin)

    def test_inputs_and_attributes_unchanged_and_output_detached(self):
        source = self.timed_messages(("user", "assistant", "assistant"))
        before = copy.deepcopy(source)
        first = self.build(source)
        self.assertEqual(self.build(source), first)
        first["messages"][0]["content"] = "changed"
        first["messages"].append(message("user", "new"))
        self.assertEqual(source, before)

    def test_profile_revision_and_request_are_explicit_envelope_fields(self):
        baseline = self.build()
        for change in ({"profile_id": "角色乙"}, {"context_revision": 1}, {"request_id": "request-002"}):
            result = self.build(**change)
            self.assertNotEqual(result, baseline)
            self.assertEqual(result["messages"], baseline["messages"])
            for key, value in change.items():
                self.assertEqual(result[key], value)

    def test_identifier_boundaries(self):
        for key in ("profile_id", "request_id"):
            for value in ("中", "中" * 256, " opaque id "):
                with self.subTest(key=key, value=value):
                    self.assertEqual(self.build(**{key: value})[key], value)
            for value in (None, True, 4, [], {}, "", " \t\n", "x" * 257):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.build(**{key: value})

    def test_revision_and_origin_validation(self):
        self.assertEqual(self.build(context_revision=2**53 - 1)["context_revision"], 2**53 - 1)
        for value in (None, True, False, -1, 1.0, "1", [], {}, 2**53):
            with self.subTest(revision=value), self.assertRaises(ValueError):
                self.build(context_revision=value)
        for value in (None, True, "assistant", "User", "", [], {}):
            with self.subTest(origin=value), self.assertRaises(ValueError):
                self.build(origin=value)

    def test_rejects_invalid_message_container_or_item(self):
        for value in (None, (), {}, "messages", 1, [], [None], ["text"], [[]]):
            with self.subTest(messages=value), self.assertRaises(ValueError):
                build_turn_context(profile_id="p", request_id="r", context_revision=0,
                                   origin="user", messages=value)

    def test_rejects_missing_multiple_system_or_missing_current_trigger(self):
        for source in ([message("user", "current")], [message("system", "persona")],
                       [message("system", "a"), message("system", "b"), message("user", "current")],
                       [message("system", "persona"), message("assistant", "history")],
                       [message("system", "persona"), message("user", "history"), message("assistant", "answer")],
                       [message("system", "persona"), message("user", " \n")]):
            with self.subTest(messages=source), self.assertRaises(ValueError):
                self.build(source)

    def test_rejects_unsupported_roles_content_and_tool_or_native_fields(self):
        invalid = [{}, {"role": "user"}, {"content": "text"}]
        invalid += [message(role, "text") for role in (None, [], {}, "tool", "function", "developer", "model", "reflection")]
        invalid += [message("user", content) for content in (None, 2, True, b"text", {}, [], [{"type": "text", "text": "native"}])]
        invalid += [dict(message("assistant", "text"), **{field: []})
                    for field in ("tool_calls", "function_call", "audio", "images", "attachments", "name")]
        for item in invalid:
            source = [message("system", "persona"), item, message("user", "current")]
            with self.subTest(message=item), self.assertRaises(ValueError):
                self.build(source)

    def test_rejects_extra_time_fields(self):
        for field in ("timestamp", "time_sources", "time_index_span"):
            item = dict(message("user", "history"), **{field: "injected"})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.build([message("system", "persona"), item, message("user", "current")])


if __name__ == "__main__":
    unittest.main()
