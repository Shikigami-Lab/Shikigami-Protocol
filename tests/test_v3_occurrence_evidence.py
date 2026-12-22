"""Offline source-span and protection regressions using the actual command store."""
from unittest import TestCase

import test_v3_operations as commands


class SourceSpans(TestCase):
    setUp = commands.Commands.setUp
    apply = commands.Commands.apply
    facts = commands.Commands.facts

    def test_source_span_is_not_extended_by_date_parser(self):
        text = "Day  After Tomorrow delivery"
        op = dict(self.add, quote="Tomorrow delivery", content="delivery", event_status="planned",
                  event_date="2024-01-05")
        self.rows["a"] = commands.row(1, text, masked_spans=[(0, 3)])
        self.assertEqual(self.apply(dict(op, quote=text)), ["blocked"])
        self.assertEqual(self.apply(op), ["applied"])
        fact, = self.facts()
        self.assertEqual(fact.event_date, "2024-01-05")
        self.assertEqual(fact.evidence[0]["start_char"], text.index("Tomorrow"))

    def test_numeric_type_boundaries(self):
        for bad in (True, None, "1", float("nan"), float("inf")):
            op = dict(self.add, metrics=[dict(name="mass", value=bad, unit="kg")])
            self.assertEqual(self.apply(op), ["invalid"])
        self.assertFalse(self.facts())

    def test_adjacent_occurrences(self):
        text = "昨天甲站接收3箱；乙站接收8箱。"
        self.rows["a"] = commands.row(1, text)
        metric = dict(name="接收量", value=8, unit="箱")
        op = dict(self.add, quote=text, content="乙站接收8箱", metrics=[metric])
        self.assertEqual(self.apply(op), ["applied"])
        fact, = self.facts()
        self.assertEqual((fact.event_date, fact.timeline["metrics"]), (None, [metric]))

    def test_same_unit_distinct_values(self):
        text = "北库入库12 kg，南库入库2 kg。"
        self.rows["a"] = commands.row(1, text)
        metric = dict(name="入库", value=2, unit="kg")
        op = dict(self.add, quote=text, content="南库入库2 kg", metrics=[metric])
        self.assertEqual(self.apply(op), ["applied"])
        self.assertEqual(self.facts()[0].timeline["metrics"], [metric])

    def test_no_date_clear_on_unrelated_edit(self):
        self.assertEqual(self.apply(dict(self.add, event_date="2024-01-03")), ["applied"])
        fact, = self.facts()
        edit = commands.change("update", fact, "b", "更正", topic="Samples")
        self.assertEqual(self.apply(edit), ["applied"])
        self.assertEqual(self.facts()[0].event_date, fact.event_date)

    def test_shared_quote_accepts_model_selected_value(self):
        text = "A: 11 mm, B: 15 mm"
        self.rows["a"] = commands.row(1, text)
        metric = dict(name="width", unit="mm", value=15)
        op = dict(self.add, quote=text, content="Second reading", metrics=[metric])
        self.assertEqual(self.apply(op), ["applied"])
        self.assertEqual(self.facts()[0].timeline["metrics"], [metric])

    def test_unknown_relative_cannot_be_shortened(self):
        self.rows["a"] = commands.row(1, "下下下周三装运")
        op = dict(self.add, quote="下周三装运", content="装运", event_status="planned")
        self.assertEqual(self.apply(op), ["applied"])
        self.assertIsNone(self.facts()[0].event_date)
