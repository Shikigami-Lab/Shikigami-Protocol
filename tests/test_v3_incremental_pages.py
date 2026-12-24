"""Offline SQL and owner-page regressions."""
from datetime import date, timedelta
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import test_v3_operations as commands
import test_v3_diary as days
from src.api import memory_v3
from src.memory.v3 import diary, management, queries, store, visibility


class Writes(unittest.TestCase):
    setUp = commands.Commands.setUp
    apply = commands.Commands.apply
    facts = commands.Commands.facts

    def test_append(self):
        store.save_facts(self.db, [store.LongTermFact(str(i)) for i in range(941)])
        self.rows = {str(i): commands.row(i+10, self.add["quote"]) for i in range(8)}
        ops = [dict(self.add, evidence=[key]) for key in self.rows]
        sql = []
        self.db.set_trace_callback(sql.append)
        self.assertEqual(self.apply(*ops), ["applied"] * 8)
        self.assertEqual(self.apply(*ops), ["unchanged"] * 8)
        self.assertEqual(sum(s.startswith("INSERT INTO v3_facts") for s in sql), 8)
        self.assertEqual(sum(s.startswith("SELECT payload FROM v3_facts") for s in sql), 2)

    def test_single_edit_gaps_and_append(self):
        a, b, c = [store.LongTermFact(s) for s in ("pine", "fir", "elm")]
        store.save_facts(self.db, [a, b, c])
        store.save_delta(self.db, [c], removed=[b.id], positions={c.id: 7})
        sql = []
        self.db.set_trace_callback(sql.append)
        management.edit(self.db, [a], "correct", a.id,
                        dict(content="cedar", expected_revision=commands.revision(a)))
        management.create_fact(self.db, dict(content="ash"))
        self.assertEqual(sum(s.startswith("INSERT INTO v3_facts") for s in sql), 2)
        self.assertEqual([f.content for f in self.facts()], ["cedar", "elm", "ash"])
        self.assertEqual([r[0] for r in self.db.execute("SELECT position FROM v3_facts ORDER BY position")],
                         [0, 7, 8])

    @patch("src.memory.v3.operations.time.time", return_value=1700000000)
    def test_group_preserves_later_link(self, _time):
        self.db.execute("CREATE TEMP TABLE projection_changed(id INTEGER PRIMARY KEY)")
        self.apply(self.add, dict(self.add, evidence=["c"]))
        a, b = self.facts()
        edit = commands.change("update", a, "b", self.rows["b"]["content"], content="印了三张")
        self.db.execute("SAVEPOINT reference")
        self.assertEqual(self.apply(edit), ["applied"])
        updated = self.facts()[0]
        self.db.execute("ROLLBACK TO reference")
        self.db.execute("RELEASE reference")
        link = commands.change("link", updated, "b", "更正", target_id=b.id,
                               target_revision=commands.revision(b), group="pair")
        self.assertEqual(self.apply(dict(edit, group="pair"), link), ["applied", "applied"])
        self.assertTrue(self.topics.edges(self.db, a.id))

    @patch("src.memory.v3.operations.time.time", return_value=1700000000)
    def test_two_corrections_share_one_write(self, _time):
        self.apply(self.add)
        first, = self.facts()
        edit = commands.change("update", first, "b", self.rows["b"]["content"], content="印了三张")
        self.db.execute("SAVEPOINT reference")
        self.assertEqual(self.apply(edit), ["applied"])
        updated, = self.facts()
        self.db.execute("ROLLBACK TO reference")
        self.db.execute("RELEASE reference")
        second = commands.change("update", updated, "c", self.rows["c"]["content"],
                                 content="印了两张", group="pair")
        sql = []
        self.db.set_trace_callback(sql.append)
        self.assertEqual(self.apply(dict(edit, group="pair"), second), ["applied", "applied"])
        self.assertEqual(sum(s.startswith("INSERT INTO v3_facts") for s in sql), 1)
        final, = self.facts()
        self.assertEqual([v["content"] for v in final.versions], [first.content, updated.content])
        self.assertEqual(final.evidence[0]["id"], self.rows["c"]["id"])

    def test_rollback_and_retry(self):
        self.apply(self.add)
        original, = self.facts()
        edit = commands.change("update", original, "b", self.rows["b"]["content"], content="印了三张")
        other = dict(self.add, evidence=["c"])
        self.assertEqual(self.apply(other, dict(edit, group="g"), dict(op="bad", group="g"), edit),
                         ["applied", "blocked", "invalid", "applied"])
        self.assertEqual([len(f.versions) for f in self.facts()], [1, 0])


class Pages(unittest.IsolatedAsyncioTestCase):
    setUp = days.DiaryTests.setUp

    async def test_catalog_versions_and_fact_revisions_are_independent(self):
        from src.memory.v3 import topics
        facts = self.m.facts
        with facts.transaction() as db:
            fact = store.LongTermFact("mosaic")
            store.save_facts(db, [fact])
        original = queries.read_stamp(self.m)
        visible = visibility.authorized(self.m, active=True)
        with facts.transaction() as db:
            topics.assign(db, fact, "Art", [])
        self.assertEqual(original[1], queries.read_stamp(self.m)[1])
        self.assertFalse(visible.recheck())
        visible = visibility.authorized(self.m, active=True)
        with facts.transaction() as db:
            fact.content = "ceramic"
            store.save_delta(db, [fact])
        self.assertNotEqual(original[1], queries.read_stamp(self.m)[1])
        self.assertFalse(visible.recheck())

    async def test_reopen_replaces_old_catalog_triggers_once(self):
        from src.memory.v3 import topics
        facts = self.m.facts
        with facts.transaction() as db:
            db.execute("DROP TRIGGER catalog_topic_edge_INSERT")
            db.execute("""CREATE TRIGGER fence_topic_edge_INSERT AFTER INSERT ON topic_edge
                BEGIN UPDATE v3_fact_state SET revision=revision+1 WHERE singleton=1; END""")
        before = queries.read_stamp(self.m, include_catalog=True)[1]
        for _ in range(2):
            store.V3Store(facts.registry, facts.version)
        with facts.transaction() as db:
            topics.link(db, "left", "right", "related_to")
        self.assertEqual(queries.read_stamp(self.m, include_catalog=True)[1], (before[0], before[1]+1))

    async def test_catalog_change_during_ranked_delivery(self):
        from src.memory.v3 import topics
        fact = store.LongTermFact("print")
        with self.m.facts.transaction() as db:
            store.save_facts(db, [fact])
            topics.assign(db, fact, "Art", [])
        original = queries.item

        def change(*args, **kwargs):
            with self.m.facts.transaction() as db:
                topics.assign(db, fact, "Craft", [])
            return original(*args, **kwargs)

        with patch.object(queries, "item", change), self.assertRaisesRegex(ValueError, "Ranked items changed"):
            queries.ranked_items(self.m, [fact])
        self.assertEqual(queries.ranked_items(self.m, [fact])[0]["topic"], "Craft")

    async def test_topic_only_mutation_retires_snapshot(self):
        from src.memory.v3 import topics
        token, _ = self.m.facts.read_snapshot()
        with self.m.facts.transaction() as db:
            topics.link(db, "first", "second", "related_to")
        self.assertFalse(self.m.facts.snapshot_current(token))

    async def test_rollback_does_not_retire_snapshot(self):
        from src.memory.v3 import topics
        token, _ = self.m.facts.read_snapshot()
        with self.m.facts.transaction() as db:
            db.execute("SAVEPOINT discarded")
            topics.link(db, "first", "second", "related_to")
            db.execute("ROLLBACK TO discarded")
            db.execute("RELEASE discarded")
        self.assertTrue(self.m.facts.snapshot_current(token))

    async def test_revocation_during_page_assembly(self):
        self.m.day_store.add_summary("2089-12-31", "etching")

        def revoke(manager, records, *, stored=False):
            self.assertTrue(stored)
            self.policy.restrict("single", 101, "no_record")
            return set()

        with patch.object(diary, "_verified", revoke), self.assertRaises(diary.StaleEngine):
            diary.list_days(self.m)

    async def test_legacy_merge_and_revocation(self):
        legacy = self.m.day_store
        for date_str in ("2089-12-31", "2090-01-01", "2090-01-02"):
            legacy.add_summary(date_str, "etching")
        with self.m.facts.transaction() as db:
            db.execute("INSERT INTO v3_days(date,status) VALUES('2090-01-01','withdrawn')")
            db.execute("INSERT INTO v3_days(date,status) VALUES('2090-01-02','deleted')")
        page = diary.list_days(self.m, 0, 1)
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["items"][0]["status"], "withdrawn")
        tail = diary.list_days(self.m, 1, 1, snapshot=page["snapshot"])
        self.assertEqual(tail["items"][0]["diary"], "etching")
        legacy.add_summary("2090-01-03", "new")
        with self.assertRaises(diary.StaleEngine):
            diary.list_days(self.m, 1, 1, snapshot=page["snapshot"])
        page = diary.list_days(self.m)
        self.policy.restrict("single", 101, "no_record")
        with self.assertRaises(diary.StaleEngine):
            diary.list_days(self.m, 1, 1, snapshot=page["snapshot"])
        self.assertFalse(any(r["diary"] for r in diary.list_days(self.m)["items"]))

    async def test_page(self):
        with self.m.facts.transaction() as db:
            db.executemany("INSERT INTO v3_days(date,status,refs,parts,updated) VALUES(?, 'completed', ?, '[]',1)",
                           [((date(2090,1,1)+timedelta(days=i)).isoformat(), '[]' if i >= 980 else 'broken')
                            for i in range(1000)])
        request = NS(state=NS(manager=self.m, stamp=diary.read_stamp(self.m), authority="owner"),
                     url=NS(path="/days"))
        page = memory_v3.days(request, 0, 20, "")
        self.assertEqual((page["total"], len(page["items"])), (1000, 20))
        self.assertEqual(memory_v3.days(request, 1000, 20, page["snapshot"])["items"], [])
        with self.m.facts.transaction() as db:
            db.execute("UPDATE v3_days SET status='deleted' WHERE date='2090-01-01'")
        with self.assertRaises(diary.StaleEngine):
            memory_v3.days(request, 20, 20, page["snapshot"])
