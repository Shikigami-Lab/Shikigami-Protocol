"""Command-level regressions for cited plans and user retention."""
from unittest import TestCase

import test_v3_operations as commands
from src.memory.v3 import operations


class PlanAnchors(TestCase):
    setUp = commands.Commands.setUp
    apply = commands.Commands.apply
    facts = commands.Commands.facts

    def plan(self):
        text = "Tomorrow the exhibit opens at the east entrance"
        self.rows["a"] = commands.row(1, text)
        self.assertEqual(self.apply(dict(self.add, quote=text, content=text, event_status="planned", event_date="2024-01-04", date_basis="relative")),
                         ["applied"])
        return self.facts()[0]

    def test_partial_correction_preserves_dependent_plan(self):
        old = self.plan()
        text = "Use the west entrance"
        self.rows["b"] = commands.row(2, text)
        edit = commands.change("update", old, "b", text, content=text)
        self.assertEqual(self.apply(edit), ["applied"])
        fact, = self.facts()
        self.assertEqual((fact.event_date, fact.date_basis, fact.event_status),
                         ("2024-01-04", "relative", "planned"))
        self.assertEqual([e["id"] for e in fact.evidence], [2, 1])
        operations.revalidate_source(self.db, self.rows["a"], None)
        self.assertEqual(self.facts()[0].archive_reason, "source_changed")

    def test_independent_replacement(self):
        old = self.plan()
        text = "2024-02-20 open the west entrance"
        self.rows["b"] = commands.row(2, text)
        edit = commands.change("update", old, "b", text, content=text, event_status="planned", event_date="2024-02-20", topic="Exhibit", related_topics=[])
        self.assertEqual(self.apply(edit), ["applied"])
        operations.revalidate_source(self.db, self.rows["a"], None)
        current, = self.facts()
        self.assertTrue(current.is_active())
        self.assertEqual(current.event_date, "2024-02-20")
        self.assertEqual([e["id"] for e in current.evidence], [2])

    def test_adjacent_claim_has_no_date(self):
        text = "Yesterday the kiln cooled, the new glaze awaits inspection"
        self.rows["a"] = commands.row(1, text)
        self.assertEqual(self.apply(dict(self.add, quote=text, content="the new glaze awaits inspection",
                                         event_status="planned")), ["applied"])
        self.assertIsNone(self.facts()[0].event_date)

    def test_reordered_request_and_different_object(self):
        for mid, (text, expected) in enumerate((
                ("Please forever remember the weave.", True),
                ("The weave, please keep the ink forever.", False),
                ("The weave, please never keep forever.", False)), 30):
            self.rows["x"] = commands.row(mid, text)
            op = dict(op="add", evidence=["x"], quote=text, content="weave", topic="Fabric", protect=expected)
            self.assertEqual(self.apply(op), ["applied"])
            self.assertEqual(self.facts()[-1].curation_protected, expected)

    def test_detached_english_request(self):
        text = "The brass stencil, please keep forever."
        self.rows["a"] = commands.row(1, text)
        self.assertEqual(self.apply(dict(op="add", evidence=["a"], quote="brass stencil",
                                         content="brass stencil", protect=True)), ["applied"])
        fact, = self.facts()
        self.assertTrue(fact.curation_protected)
        self.assertEqual(self.apply(commands.change("archive", fact, "b", "更正")), ["blocked"])
