import unittest
from unittest.mock import patch

from src.core.topics import SOURCE_TO_SPEAK_REASON
from src.prompt.base import ReflectionBuildContext
from src.prompt.segments.reflection.ase_context import ReflectionAseContextSegment
from src.prompt.segments.reflection.proactive_log import ReflectionProactiveLogSegment


class ReflectionTimingTests(unittest.TestCase):
    def test_recent_pair_keeps_both_endings_even_after_a_followup(self):
        from src.prompt.segments.reflection.recent_dialogue import ReflectionRecentDialogueSegment
        turns = [
            {"role": "assistant", "content": "x" * 301 + "old ending"},
            {"role": "user", "content": "y" * 301 + "明天准备干什么？"},
            {"role": "assistant", "content": "z" * 520 + "先睡一觉，天亮再说。"},
            {"role": "assistant", "content": "晚安。"},
        ]
        ctx = ReflectionBuildContext("test", {}, turns, None, None, 240, "A", "",
                                     None, None, [], None, None)
        text = ReflectionRecentDialogueSegment().build(ctx).messages[0]["content"]
        for turn in turns[1:]:
            self.assertIn(turn["content"], text)
        self.assertNotIn("old ending", text)

    def test_unlinked_speech_marker_is_scoped_to_the_last_direct_exchange(self):
        from src.prompt.segments.reflection.recent_dialogue import ReflectionRecentDialogueSegment
        turns = [
            {"role": "user", "content": "How far along are we?"},
            {"role": "assistant", "content": "Almost there.", "agent_run_id": None},
            {"role": "assistant", "content": "Checked.", "agent_run_id": "bound"},
            {"role": "assistant", "content": "Hello.", "source": "group", "agent_run_id": None},
        ]
        ctx = ReflectionBuildContext("fixture", {}, turns, None, None, 180, "A", "",
                                     None, None, [], None, None, locale="en")
        text = ReflectionRecentDialogueSegment().build(ctx).messages[0]["content"]
        self.assertEqual(text.count("no linked tool receipt"), 1)
        self.assertIn("no linked tool receipt]：Almost there.", text)
        self.assertEqual(turns[1]["content"], "Almost there.")

    def test_review_proposal_does_not_become_a_recent_conversation(self):
        import time
        from types import SimpleNamespace
        from src.prompt.segments.reflection.prev_thought import ReflectionPrevThoughtSegment
        from src.prompt.segments.reflection_state import ReflectionStateSegment

        proposal = dict(thought="rest", urgency=0.7, topic_anchor="optional review", updated_at=time.time(),
                        chosen_topic={"source": "user_todo_review"}, speak_reason="todo_review")
        ctx = ReflectionBuildContext("test", {}, [], None, None, 240, "A", "",
                                     None, proposal, [], None, None)
        self.assertNotIn("optional review", ReflectionPrevThoughtSegment().build(ctx).messages[0]["content"])
        session = SimpleNamespace(profile_id="test", reflection_state=proposal)
        for extras in ({}, {"ase_grounded_topics": True}):
            with patch("src.prompt.segments.reflection_state._profile_reflection_config", return_value={}):
                text = ReflectionStateSegment().build(SimpleNamespace(session=session, extras=extras)).messages[0]["content"]
            self.assertIn("rest", text)
            self.assertNotIn("optional review", text)

    def test_both_locales_decouple_topic_and_urgency(self):
        from src.core.reflection import _build_system_prompt
        for lang, obsolete, expected in (("zh", "且与 topic_pick 联动", "独立判断"),
                                         ("en", "linked to topic_pick", "independently")):
            text = _build_system_prompt("A", "", [], None, locale=lang)
            self.assertNotIn(obsolete, text)
            self.assertIn(expected, text)


class ReflectionSpeechFactsTests(unittest.TestCase):
    now = 1_800_000_000

    def speech(self, hours_ago, reason="silence_concern", source=None):
        return {
            "timestamp": self.now - hours_ago * 3600,
            "speak_reason": reason,
            "source": source,
            "content_excerpt": "An existing proactive message.",
        }

    def prompt(self, hours_since_user, entries):
        last_user = self.now - hours_since_user * 3600
        last_speech = entries[-1]["timestamp"] if entries else self.now - 5
        ctx = ReflectionBuildContext(
            profile_id="test", profile={}, recent_turns=[], emotion=None, affinity=None,
            silent_seconds=self.now - last_user, persona_name="Test", persona_brief="",
            ase_context={
                "proactive_log": entries,
                "last_speak_time": last_speech,
                "seconds_since_last_speak": self.now - last_speech,
                "consecutive_speaks": 3,
            },
            prev_reflection=None, context_notes=[], ase_decision_context=None,
            last_user_message_time=last_user, locale="en",
        )
        with patch("time.time", return_value=self.now):
            return "\n".join(
                item["content"]
                for segment in (ReflectionAseContextSegment(), ReflectionProactiveLogSegment())
                for item in segment.build(ctx).messages
            )

    def test_user_reply_resets_counters_but_keeps_last_speech_time(self):
        text = self.prompt(7.65, [
            self.speech(21, source="user_todo_review"),
            self.speech(19, source="user_todo_review"),
            self.speech(9.4, source="user_todo_review"),
        ])
        self.assertIn("Last user message:", text)
        self.assertIn("Last actual proactive message:", text)
        self.assertIn("Proactive messages since the user's last message: 0.", text)
        self.assertIn("Silence check-ins in the last 6 hours since then: 0.", text)
        self.assertIn("Existing proactive".lower(), text.lower())
        self.assertIn("todo review", text)
        self.assertNotIn("lower urgency to 0.0", text)

    def test_recent_check_ins_keep_the_same_motive_suppression(self):
        text = self.prompt(4, [self.speech(2), self.speech(1)])
        self.assertIn("Proactive messages since the user's last message: 2.", text)
        self.assertIn("Silence check-ins in the last 6 hours since then: 2.", text)
        self.assertIn("lower urgency to 0.0", text)

    def test_earlier_check_ins_and_legacy_todo_reviews_do_not_trigger_suppression(self):
        text = self.prompt(24, [
            self.speech(20), self.speech(10), self.speech(1, source="user_todo_review"),
        ])
        self.assertIn("Proactive messages since the user's last message: 3.", text)
        self.assertIn("Silence check-ins in the last 6 hours since then: 0.", text)
        self.assertNotIn("lower urgency to 0.0", text)
        self.assertEqual(SOURCE_TO_SPEAK_REASON["user_todo_review"], "todo_review")

    def test_missing_verified_speech_does_not_reuse_an_old_counter_or_timestamp(self):
        text = self.prompt(1, [])
        self.assertIn("Last actual proactive message: no verified record.", text)
        self.assertIn("Proactive messages since the user's last message: 0.", text)
        self.assertNotIn("lower urgency to 0.0", text)
