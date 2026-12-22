"""Synthetic recall regressions through the real chat prompt."""
import unittest

import test_v3_recall as fixture
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import operations, topics, visibility


class EvidenceScope(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.Recall.setUp
    fact = fixture.Recall.fact
    prompt = fixture.Recall.prompt

    def chosen(self, query):
        return {row["id"]: row["reason"] for row in self.prompt(query)[1]["chosen"]}

    def revoke(self, fact):
        SourcePolicy(self.root).restrict("single", fact.evidence[0]["id"], "deny_model")

    def test_ordinal_across_consolidation(self):
        fixture.vector_fixture(self)
        first, second, last = [self.fact(f"{place}排练", "合唱", kind="event",
            event_status="completed", date_basis="explicit", event_date=f"2024-0{i}-02")
            for i, place in enumerate(("北厅", "东厅", "南厅"), 1)]
        self.assertEqual(self.chosen("第一次排练"), {f.id: "vector" for f in self.rows})
        revisions = {f.id: visibility.revision(f) for f in (first, second)}
        with self.m.facts.transaction() as db:
            result, = operations.apply(db, [dict(op="consolidate", member_ids=list(revisions),
                member_revisions=revisions, content="年初持续排练", _review=revisions)], {})
            self.assertEqual(result["status"], "applied")
        self.assertEqual(self.chosen("第一次排练"), {last.id: "vector"})
        self.assertEqual(self.chosen(first.id), {first.id: "exact"})
        self.assertEqual(self.chosen("第3次排练"), {last.id: "vector"})
        self.assertNotIn(first.id, self.chosen("排练"))
        self.revoke(first)
        self.assertNotIn(first.id, self.chosen(first.id))
        self.assertNotIn(first.id, self.chosen("第一次排练"))

    def test_number_in_heading_is_not_a_reading(self):
        fixture.vector_fixture(self)
        row = self.fact("布置展台", "Studio 7")
        with self.m.facts.transaction() as db:
            topics.assign(db, row, "Studio 7", [], aliases=["第七馆7号"])
        for query in ("Studio 7", "Studio 7进度", "第七馆7号进度"):
            with self.subTest(query=query):
                self.assertIn(row.id, self.chosen(query))
        self.assertIn(row.id, self.chosen("Studio 70"))
        self.assertIn(row.id, self.chosen("Studio 7 称重42公斤"))
        other = self.fact("称重42公斤", "West")
        self.assertNotEqual(self.chosen("Studio 7 称重42公斤").get(other.id), "exact")
        self.revoke(row)
        self.assertNotIn(row.id, self.chosen("Studio 7"))

    def test_precision_is_not_inferred_from_wording(self):
        fixture.vector_fixture(self)
        approx = self.fact("称重约 12 kg")
        approx.timeline.update(metrics=[], invalid_metrics=1)
        fixture.Recall.save(self)
        precise = self.fact("称重12 kg")
        chosen = self.chosen("称重12 kg")
        self.assertEqual(chosen.get(precise.id), "vector")
        self.assertEqual(chosen.get(approx.id), "vector")
        legacy = self.fact("测量约 16 mm")
        self.assertEqual(self.chosen("测量16 mm").get(legacy.id), "vector")