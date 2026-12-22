"""Synthetic retention requests and expiry evidence through the command store."""
from unittest import TestCase

import test_v3_operations as commands


class RetentionEvidence(TestCase):
    setUp = commands.Commands.setUp
    apply = commands.Commands.apply
    facts = commands.Commands.facts

    def test_object_position(self):
        for mid, (text, expected) in enumerate((
            ("请把印模永久保留", True),
            ("将印模永远保存", True),
            ("印模永久保留", True),
            ("请不要把印模永久保留", False),
            ("请把印模暂存而将底片永久保留", False),
            ("他说“请把印模永久保留”", False),
            ("请把印模不再永久保留", False),
        ), 60):
            with self.subTest(text=text):
                self.rows["x"] = commands.row(mid, text)
                op = dict(op="add", topic="工艺", content="印模", evidence=["x"], quote=text, protect=expected)
                self.assertEqual(self.apply(op), ["applied"])
                fact = next(f for f in self.facts() if f.evidence[0]["id"] == mid)
                self.assertEqual(fact.curation_protected, expected)

    def temporary(self, text, expiry, quote=None, **kw):
        self.rows["a"] = commands.row(1, text)
        return self.apply(dict(op="add", topic="场地", content="东厅开放", evidence=["a"],
                               kind="temporary", quote=quote or text, expires_on=expiry, **kw))

    def test_expiry_uses_model_day_without_parsing_prose(self):
        self.assertEqual(self.temporary("东厅开到展览结束", "2031-04-02"), ["applied"])
        self.assertIsNotNone(self.facts()[0].expires_at)

    def test_invalid_calendar_is_still_rejected(self):
        self.assertEqual(self.temporary("东厅开放", "2031-02-30"), ["invalid"])
        self.assertFalse(self.facts())

    def test_detached_deadline(self):
        self.assertEqual(self.temporary("东厅开放，截止2031-04-02", "2031-04-02"), ["applied"])

    def test_temporary_does_not_mix_event_fields(self):
        text = "东厅开放从2031年4月1日至2031年4月2日"
        self.assertEqual(self.temporary(text, "2031-04-02", event_date="2031-04-01"), ["invalid"])

    def test_extension_needs_fresh_evidence(self):
        self.assertEqual(self.temporary("东厅开放至2031-04-02", "2031-04-02"), ["applied"])
        fact, = self.facts()
        self.rows["b"] = commands.row(2, "东厅开放照旧")
        edit = commands.change("update", fact, "b", "未出现的引用", expires_on="2031-04-03")
        self.assertEqual(self.apply(edit), ["invalid"])
        self.rows["b"] = commands.row(3, "东厅开放延至2031-04-03")
        self.assertEqual(self.apply(dict(edit, quote=self.rows["b"]["content"])), ["applied"])
