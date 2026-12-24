"""Synthetic write-side regressions for withdrawn topic evidence."""
from unittest import TestCase

import test_v3_operations as commands
from src.memory.v3 import classification, operations, topics


class TopicWithdrawal(TestCase):
    setUp = commands.Commands.setUp
    apply = commands.Commands.apply
    facts = commands.Commands.facts

    def add_record(self, mid, label, **extra):
        text = f"Sample {mid}"
        ref = str(mid)
        self.rows[ref] = commands.row(mid, text)
        return dict(self.add, content=text, evidence=[ref], quote=text, topic=label, **extra)

    def merged(self):
        self.assertEqual(self.apply(self.add_record(10, "Ceramics"), self.add_record(11, "Exhibit")),
                         ["applied", "applied"])
        first, second = self.facts()
        a = topics.assign(self.db, first, "Ceramics", [], aliases=["Clay"])
        b = topics.assign(self.db, second, "Exhibit", [], aliases=["Gallery"])
        topics.merge(self.db, a, b)
        return a, b

    def withdraw(self, ref):
        operations.revalidate_source(self.db, self.rows[str(ref)], None)

    def test_visible_alias_cannot_restore_withdrawn_destination(self):
        a, _ = self.merged()
        self.withdraw(11)
        self.assertEqual(self.apply(self.add_record(12, "Clay")), ["applied"])
        active = [f for f in self.facts() if f.is_active()]
        self.assertEqual([f.timeline["topic"] for f in active], ["Ceramics"] * 2)
        self.assertEqual(list(topics.visible_memberships(self.db, active).values()), [["Ceramics"]] * 2)
        self.assertEqual([t["name"] for t in topics.directory(self.db, facts=active)], ["Ceramics"])
        self.assertEqual(self.db.execute("SELECT topic_id FROM topic_member WHERE fact_id=?",
                                         (active[-1].id,)).fetchone()[0], a)

    def test_hidden_primary_alias_and_related_rejected_atomically(self):
        self.merged()
        self.withdraw(11)
        self.assertEqual(self.apply(self.add_record(12, "Gallery"),
                                    self.add_record(13, "Display", related_topics=["EXHIBIT"])),
                         ["blocked", "blocked"])
        self.assertEqual(len(self.facts()), 2)
        self.assertFalse(self.db.execute("SELECT 1 FROM topic WHERE name='Display'").fetchone())

    def test_expired_dated_member_cannot_authorize_redirect(self):
        self.merged()
        facts = self.facts()
        facts[1].event_date = "2024-01-03"
        facts[1].expires_at = 1
        self.store.save_delta(self.db, [facts[1]])
        self.assertEqual(self.apply(self.add_record(12, "Clay")), ["applied"])
        self.assertEqual(self.facts()[-1].timeline["topic"], "Ceramics")

    def test_plain_name_after_archive_retains_history(self):
        self.assertEqual(self.apply(self.add_record(10, "Kiln")), ["applied"])
        self.rows["11"] = commands.row(11, "Retire")
        retire = commands.change("archive", self.facts()[0], "11", "Retire")
        self.assertEqual(self.apply(retire, self.add_record(12, "Kiln")), ["applied"] * 2)
        self.assertEqual(self.db.execute("SELECT count(DISTINCT topic_id) FROM topic_member").fetchone()[0], 1)
        self.assertTrue(self.facts()[0].archived)

    def test_fresh_name_after_withdrawal_does_not_rebind_old_identity(self):
        for mid in (10, 11):
            self.assertEqual(self.apply(self.add_record(mid, "Kiln")), ["applied"])
            self.withdraw(mid)
        self.assertEqual(self.apply(self.add_record(12, "Kiln")), ["applied"])
        self.assertEqual(self.db.execute("SELECT count(DISTINCT topic_id) FROM topic_member").fetchone()[0], 3)
        active = [f for f in self.facts() if f.is_active()]
        self.assertEqual(len(active), 1)
        self.assertEqual(topics.for_fact(self.db, active[0].id), ["Kiln"])

    def test_no_reuse_of_hidden_scope_or_redirect_without_alias(self):
        self.apply(self.add_record(10, "Shapes"), self.add_record(11, "Firing"), self.add_record(12, "Tiles"))
        a, b, c = self.facts()
        topics.assign(self.db, a, "Shapes", [], scope="catalog notes")
        topics.merge(self.db, topics.assign(self.db, b, "Firing", []), topics.assign(self.db, c, "Tiles", []))
        self.withdraw(10)
        self.withdraw(12)
        self.assertEqual(self.apply(self.add_record(13, "Shapes"), self.add_record(14, "Tiles")),
                         ["blocked", "blocked"])

    def test_visible_merge_still_resolves(self):
        self.merged()
        self.assertEqual(self.apply(self.add_record(12, "Clay")), ["applied"])
        self.assertEqual(self.facts()[-1].timeline["topic"], "Exhibit")

    def relabel(self):
        self.assertEqual(self.apply(self.add_record(10, "Ceramics")), ["applied"])
        self.rows["11"] = commands.row(11, "Reclassify")
        op = commands.change("update", self.facts()[0], "11", "Reclassify", topic="Exhibit")
        self.assertEqual(self.apply(op), ["applied"])
        return self.facts()[0]

    def test_withdraw_metadata_preserves_owner_membership_and_lock(self):
        fact = self.relabel()
        labels = ["Archive", "Catalog"]
        classification.assign(self.db, {fact.id: fact}, {fact.id: labels}, manual=True, authority="owner")
        self.withdraw(11)
        restored, = self.facts()
        self.assertTrue(restored.is_active())
        self.assertEqual([r["id"] for r in restored.evidence], [10])
        self.assertEqual(topics.for_fact(self.db, fact.id), labels)
        self.assertTrue(topics.owner_assigned(self.db, fact.id))
        self.withdraw(10)
        self.assertFalse(self.facts()[0].is_active())

    def test_unlocked_metadata_still_rolls_back(self):
        fact = self.relabel()
        self.withdraw(11)
        self.assertEqual(topics.for_fact(self.db, fact.id), ["Ceramics"])

    def test_metadata_history_does_not_follow_later_hidden_redirect(self):
        self.merged()
        fact = self.facts()[0]
        self.rows["12"] = commands.row(12, "Reclassify")
        op = commands.change("update", fact, "12", "Reclassify", topic="Storage")
        self.assertEqual(self.apply(op), ["applied"])
        self.withdraw(11)
        self.withdraw(12)
        self.assertEqual(topics.for_fact(self.db, fact.id), ["Ceramics"])

    def test_group_observes_unflushed_archive_and_rolls_back(self):
        self.merged()
        self.rows["12"] = commands.row(12, "Retire")
        retire = commands.change("archive", self.facts()[1], "12", "Retire", group="batch")
        add = self.add_record(13, "Gallery", group="batch")
        self.assertEqual(self.apply(retire, add), ["blocked", "blocked"])
        self.assertTrue(self.facts()[1].is_active())
        self.assertEqual(self.apply(self.add_record(14, "Gallery")), ["applied"])


class StoredWithdrawal(TestCase):
    def test_delete_while_generation_dormant(self):
        from test_v3_withdrawal import Withdrawal
        from src.memory.v3.store import load_facts, save_facts
        fixture = Withdrawal()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        first = fixture.fact("Cobalt glaze", kind="stable")
        second = fixture.fact("Festival program")
        correction = fixture.fact("Change label")
        msg = correction.evidence[0]
        source = commands.row(msg["id"], correction.content, timestamp=msg["timestamp"])
        with fixture.store.transaction() as db:
            save_facts(db, [first, second])
            a = topics.assign(db, first, "Ceramics", [])
            b = topics.assign(db, second, "Festival", [])
            topics.merge(db, a, b)
            op = commands.change("update", first, "c", correction.content, topic="Display")
            result, = operations.apply(db, [op], {"c": source})
            self.assertEqual(result["status"], "applied", result)
            current = {f.id: f for f in load_facts(db)}
            classification.assign(db, current, {first.id: ["Materials", "Inventory"]},
                                  authority="owner", manual=True)
        fixture.switch("b")
        for mid in fixture.chat.message_ids_at(1, through_end=True):
            fixture.policy.restrict("single", mid, "deny_model")
        fixture.chat.delete_from_index(1)
        fixture.switch("a")
        visible = fixture.read(active=True)
        self.assertEqual([f.id for f in visible], [first.id])
        with fixture.store.transaction() as db:
            self.assertEqual(topics.for_fact(db, first.id), ["Materials", "Inventory"])
            self.assertTrue(topics.owner_assigned(db, first.id))
            with self.assertRaises(operations.Blocked):
                topics.assign(db, second, "Festival", [])
