# -*- coding: utf-8 -*-
"""主动发言必须按实际输出做去重，而不是依赖常常为空的自省的 topic_anchor。"""
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from src.prompt.base import ReflectionBuildContext
from src.prompt.segments.ase.scene_context import AseSceneContextSegment
from src.prompt.segments.reflection.proactive_log import ReflectionProactiveLogSegment


class ActualSpeechSceneTests(unittest.TestCase):
    def test_recent_actual_speeches_are_visible_and_not_a_continuation_command(self):
        speeches = [
            "上次说好等天文馆开门就去看星图。",
            "新展区还有三张海报要校对。",
        ]
        ctx = SimpleNamespace(
            session=SimpleNamespace(),
            extras={"ase_recent_proactive": speeches},
        )
        for locale, rule in (("zh", "没有新信息"), ("en", "without new information")):
            with self.subTest(locale=locale), mock.patch(
                "src.prompt.segments.ase.scene_context.get_locale", return_value=locale
            ):
                content = AseSceneContextSegment().build(ctx).messages[0]["content"]
                for speech in speeches:
                    self.assertIn(speech, content)
                self.assertIn(rule, content)
                self.assertNotIn("接着这句话往下说", content)
                self.assertNotIn("Continue from it", content)

    def test_legacy_last_speech_uses_dedup_instead_of_default_continuation(self):
        ctx = SimpleNamespace(
            session=SimpleNamespace(),
            extras={"ase_last_content": "天文馆开放时的约定。"},
        )
        content = AseSceneContextSegment().build(ctx).messages[0]["content"]
        self.assertIn("天文馆开放时的约定。", content)
        self.assertIn("没有新信息", content)
        self.assertNotIn("接着这句话往下说", content)


class ActualSpeechReflectionLogTests(unittest.TestCase):
    def test_blank_topic_anchor_still_shows_what_was_actually_said(self):
        spoken = "上次说好等天文馆开门就去看星图；新展区还有三张海报要校对。"
        with tempfile.TemporaryDirectory() as root:
            profile_dir = os.path.join(root, "profiles", "p1")
            os.makedirs(profile_dir)
            with open(os.path.join(profile_dir, "ase_state.json"), "w", encoding="utf-8") as f:
                json.dump({"proactive_log": [{
                    "timestamp": time.time(),
                    "topic_anchor": "",
                    "content_excerpt": spoken,
                    "message_id": 41,
                    "speak_reason": "none",
                }]}, f, ensure_ascii=False)
            ctx = ReflectionBuildContext(
                profile_id="p1", profile={}, recent_turns=[], emotion=None, affinity=None,
                silent_seconds=0.0, persona_name="A", persona_brief="", ase_context=None,
                prev_reflection=None, context_notes=[], ase_decision_context=None,
                last_user_message_time=None,
            )
            with mock.patch(
                "src.prompt.segments.reflection.proactive_log.get_project_root", return_value=root
            ):
                content = ReflectionProactiveLogSegment().build(ctx).messages[0]["content"]
        self.assertIn(spoken, content)
        self.assertNotIn("「」", content)
        self.assertIn("没有新信息", content)


if __name__ == "__main__":
    unittest.main()
