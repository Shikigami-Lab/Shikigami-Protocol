"""Offline tests for the ordinary, proactive and reflection prompt boundaries."""
from datetime import datetime
from types import SimpleNamespace as NS
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from src.core import recent_thoughts
from src.core.session import Session, expire_chat_context
from src.memory.source_guard import revoke
from src.prompt import pipeline
from src.prompt.base import ReflectionBuildContext
from src.prompt.segment_config import SegmentConfig, SegmentMeta
from src.prompt.segments.ase.scene_context import AseSceneContextSegment
from src.prompt.segments.reflection.prev_thought import ReflectionPrevThoughtSegment
from src.prompt.segments.reflection_state import ReflectionStateSegment


class RecentThoughtTests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory())
        self.session = Session("demo", "demo", "Sample", self.folder)
        self.addCleanup(self.session.shutdown)
        self.app = NS(state=NS(config=NS(get_reflection_config=lambda: {"enabled": True})))
        self.config = SegmentConfig()
        self.now = time.time()
        for index, text in enumerate(["discarded draft", "consider teal", "test graphite", "prefer ochre"]):
            self.record(text, self.now - (3-index)*180)

    def record(self, text, stamp):
        before = self.session.reflection_state
        self.session.reflection_state = dict(thought=text, updated_at=stamp, urgency=.3,
                                             action="internal-only", style_hint="thoughtful")
        recent_thoughts.remember(self.session, before, recent_thoughts.scope(self.app, self.session))

    def build(self, mode):
        with (patch.object(pipeline, "get_registered", return_value=[
                ReflectionPrevThoughtSegment, ReflectionStateSegment, AseSceneContextSegment]),
              patch.object(pipeline, "_segment_instances", {}),
              patch.object(pipeline, "load_segment_config", return_value=self.config),
              patch.object(pipeline._profile_loader, "load", return_value={}),
              patch("src.config.effective_config._load_profile_card", return_value={}),
              patch("src.prompt.segments.reflection_state._profile_reflection_config", return_value={})):
            messages = pipeline.build_messages(self.session, "", self.session.conversation_store,
                app=self.app, pipeline_mode=mode, extra_context={"ase_grounded_topics": mode == "ase"})
        return "\n".join(m["content"] for m in messages)

    def test_proactive_includes_earlier_thoughts_but_shared_worker_prompt_does_not(self):
        text = self.build("ase")
        self.assertNotIn("discarded draft", text)
        self.assertNotIn("internal-only", text)
        for thought in ("consider teal", "test graphite", "prefer ochre"):
            self.assertEqual(text.count(thought), 1)
        self.assertLess(text.index("consider teal"), text.index("test graphite"))
        self.assertIn(datetime.fromtimestamp(self.now).strftime("%Y-%m-%d %H:%M:%S"), text)
        current = self.build("chat")
        self.assertNotIn("test graphite", current)
        self.assertIn("prefer ochre", current)
        self.config.set_meta(SegmentMeta("reflection_prev_thought", enabled=False))
        disabled = self.build("ase")
        self.assertNotIn("test graphite", disabled)
        self.assertIn("prefer ochre", disabled)

    def test_reflection_keeps_three_and_does_not_replay_actions(self):
        ctx = ReflectionBuildContext("demo", {}, [], None, None, 0, "Sample", "", None,
                                     self.session.reflection_state, [], None, 0, app=self.app, session=self.session)
        for locale in ("zh", "en"):
            ctx.locale = locale
            text = ReflectionPrevThoughtSegment().build(ctx).messages[0]["content"]
            self.assertNotIn("internal-only", text)
            self.assertNotIn("discarded draft", text)
            for thought in ("consider teal", "test graphite", "prefer ochre"):
                self.assertEqual(text.count(thought), 1)

    def test_new_session_does_not_load_earlier_thoughts_from_disk(self):
        self.assertTrue(self.session.save_runtime_state())
        other = Session("demo", "demo", "Sample", self.folder)
        self.addCleanup(other.shutdown)
        other.load_runtime_state()
        self.assertEqual(other.reflection_state["thought"], "prefer ochre")
        self.assertFalse(other.thought_window)
        self.assertFalse(recent_thoughts.recent(self.app, other, other.reflection_state, "en", include_latest=False))

    def test_keep_whole_thoughts_within_budget(self):
        self.record("m" * 800, self.now)
        self.record("z" * 500, self.now + 1)
        with patch("src.core.recent_thoughts.time.time", return_value=self.now + 2):
            text = recent_thoughts.recent(self.app, self.session, self.session.reflection_state, "en", include_latest=True)
        self.assertIn("z" * 500, text)
        self.assertNotIn("m" * 10, text)

    def test_age_dedup_revoke_and_context_reset(self):
        self.record("test graphite", self.now)
        self.assertEqual(self.build("ase").count("test graphite"), 1)
        with patch("src.core.recent_thoughts.time.time", return_value=self.now + 3601):
            self.assertNotIn("prefer ochre", self.build("ase"))
        expire_chat_context(self.app, "demo")
        self.assertNotIn("consider teal", self.build("ase"))
        self.record("light", self.now)
        self.record("dark", self.now + 1)
        self.assertIn("light", self.build("ase"))
        revoke(self.folder)
        self.assertNotIn("light", self.build("ase"))
