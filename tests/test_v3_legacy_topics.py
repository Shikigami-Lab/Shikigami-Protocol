"""Synthetic offline transfer through the legacy migration fixture."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_v3_migration as migration
from src.memory.engine import StaleEngine
from src.memory.event_storage import decode, encode
from src.memory.long_term_store import LongTermFact
from src.memory.v3 import importer, legacy_topics, return_path, store, topics, visibility


class LegacyTopics(unittest.TestCase):
    setUp = migration.Migration.setUp
    manager = migration.Migration.manager
    fact = migration.Migration.fact
    write = migration.Migration.write
    activate = migration.Migration.activate

    def test_manual_topic_round_trip_independent_of_category(self):
        rows = [dict(id=str(i), category=category, content="Glaze samples",
                     timeline={"topic": "Kiln"}) for i, category in enumerate(("other", "art"))]
        for _ in range(2):
            state = encode(rows, {})
            decode(rows, state)
            self.assertEqual([row["timeline"] for row in rows], [{"topic": "Kiln"}] * 2)
        state = encode(rows, {})
        rows[0]["content"] = "Different material"
        decode(rows, state)
        self.assertNotIn("timeline", rows[0])

    def old_trial(self):
        self.write(self.fact("arc", category="old"), self.fact("ring", category="shape"),
                   self.fact("dust", archived=True), self.fact("dot"), self.fact("lost"))
        importer.stage(*self.args, self.gen)
        return_path.capture(*self.args, self.gen)
        m = self.activate()
        with m.facts.transaction() as db:
            db.execute("DROP TABLE v3_legacy_ids")
            db.execute("DROP TABLE v3_legacy_topics")
            db.execute("DELETE FROM topic_member")
            facts = store.load_facts(db)
            facts[0].category = "current"
            topics.assign(db, facts[1], "kept", [])
            facts[-1] = LongTermFact("new", id="new", source="manual", is_manual=True)
            store.save_facts(db, facts)
        return self.app, self.session, m

    def test_backfill_current_intersection_once(self):
        args = self.old_trial()
        m = args[-1]
        path = self.target / "memory.sqlite3"
        before = path.read_bytes()
        self.assertTrue(legacy_topics.can_backfill(*args))
        self.assertEqual(before, path.read_bytes())
        result = legacy_topics.backfill(*args)
        self.assertEqual(result, dict(total=3, assigned=1, preserved=1, pending=1))
        self.assertFalse(legacy_topics.can_backfill(*args))
        after = path.read_bytes()
        legacy_topics.backfill(*args)
        self.assertEqual(after, path.read_bytes())
        with m.facts._connection(write=False) as db:
            self.assertEqual({r[0] for r in db.execute("SELECT fact_id FROM v3_legacy_ids")},
                             {"arc", "ring", "dot"})
            self.assertEqual(topics.for_fact(db, "arc"), ["current"])
            self.assertEqual(topics.for_fact(db, "ring"), ["kept"])
            self.assertEqual(topics.for_fact(db, "dot"), [])

    def test_untrusted_baseline_never_writes(self):
        args = self.old_trial()
        _, path, _ = return_path._context(*args, self.gen)
        sealed = path.read_bytes()
        before = (self.target / "memory.sqlite3").read_bytes()
        for data in (None, bytes([sealed[0] ^ 1]) + sealed[1:], sealed):
            if data is None:
                path.unlink()
            else:
                path.write_bytes(data)
            if data == sealed:
                self.path.write_bytes(self.path.read_bytes() + b" ")
            self.assertFalse(legacy_topics.can_backfill(*args))
            with self.assertRaises(StaleEngine):
                legacy_topics.backfill(*args)
            self.assertEqual(before, (self.target / "memory.sqlite3").read_bytes())

    def test_backfill_rolls_back_on_policy_change(self):
        args = self.old_trial()
        assign = topics.assign

        def changed(*params):
            assign(*params)
            args[-1]._cfg["enabled"] = False

        with patch.object(topics, "assign", changed), self.assertRaises(StaleEngine):
            legacy_topics.backfill(*args)
        args[-1]._cfg["enabled"] = True
        self.assertTrue(legacy_topics.can_backfill(*args))

    def test_backfill_rechecks_visibility_before_commit(self):
        args = self.old_trial()
        current = visibility.authorized(args[-1], active=True)
        with patch.object(visibility, "authorized", side_effect=[current, []]), self.assertRaises(StaleEngine):
            legacy_topics.backfill(*args)
        self.assertTrue(legacy_topics.can_backfill(*args))

    def test_encoded_topic_and_incomplete_shadow(self):
        event = dict(id="e", topic="Spiral", activity="trace", metrics=[])
        rows = [self.fact("arc", timeline=event, category="shape")]
        state = encode(rows, {})
        self.path.write_text(json.dumps(dict(facts=rows, curation=state)), encoding="utf8")
        importer.stage(*self.args, self.gen)
        with closing(sqlite3.connect(self.target / "memory.sqlite3")) as db, db:
            self.assertEqual(db.execute("SELECT name FROM topic").fetchall(), [("Spiral",)])
            db.execute("DROP TABLE v3_legacy_ids")
        with self.assertRaises(StaleEngine):
            importer.stage(*self.args, self.gen)

    def test_all_ids_and_inherited_revision(self):
        row = LongTermFact("disk", id="a", source="auto", is_manual=False,
                           timeline={"topic": "orbit"}, category="shape").to_dict()
        self.write(row, dict(row, id="b", archived=True), dict(row, id="c", timeline={}, category="other"))
        importer.stage(*self.args, self.gen)
        with closing(sqlite3.connect(self.target / "memory.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT * FROM v3_legacy_ids ORDER BY fact_id").fetchall(),
                             [("a",), ("b",), ("c",)])
        visible = {f.id: f for f in visibility.authorized(self.activate(), active=True)}
        self.assertEqual(visible["a"].to_dict(), row)
        self.assertTrue(visibility.is_legacy_inherited(visible["a"]))

    def test_preview_and_repeat(self):
        first = self.fact("tile", category="shape", timeline={"topic": "Glaze", "domain": "kiln"})
        first["versions"] = [dict(first)]
        self.write(first, self.fact("ring", timeline={"domain": "kiln"}, category="shape"),
                   self.fact("cube", category="shape"), self.fact("dot", category="Other",
                   timeline={"topic": " ＯＴＨＥＲ "}), self.fact("line", category="glaze"))
        preview = importer.preview(*self.args)
        self.assertEqual(preview["counts"]["topic_direct"], 4)
        self.assertEqual(preview["counts"]["topic_pending"], 1)
        staged = importer.stage(*self.args, self.gen)
        again = importer.stage(*self.args, self.gen)
        self.assertTrue(again["reused"])
        self.assertEqual(staged["staged_digest"], again["staged_digest"])
        with closing(sqlite3.connect(self.target / "memory.sqlite3")) as db:
            self.assertEqual(store.load_facts(db)[0].to_dict(), first)
            self.assertEqual(dict(db.execute("SELECT fact_id,name FROM topic_member JOIN topic ON topic_id=id")),
                             dict(tile="Glaze", ring="kiln", cube="shape", line="Glaze"))
            self.assertEqual(db.execute("SELECT fact_id FROM v3_legacy_topics WHERE basis='pending'").fetchall(),
                             [("dot",)])
            for table in ("topic_edge", "topic_digest", "topic_coverage"):
                self.assertFalse(db.execute("SELECT * FROM " + table).fetchall())

    def test_excluded_and_revoked(self):
        row = self.fact("chip", category="shape")
        hidden = dict(id="e", topic="shape", activity="cast", metrics=[], hidden=True)
        rows = [row, self.fact("dust", category="shape", archived=True),
                self.fact("ash", timeline=hidden, category="shape"),
                dict(self.fact("slip", category="shape"), source_changed=True)]
        self.write(*rows)
        before = importer.stage(*self.args, self.gen)
        self.assertEqual(before["counts"]["topic_direct"], 1)
        self.policy.restrict("single", row["evidence"][0]["id"], "no_record")
        # Simulate an old snapshot surviving the policy cleanup.
        self.write(*rows)
        with self.assertRaises(StaleEngine):
            importer.stage(*self.args, self.gen)
        after = importer.stage(*self.args, "d"*32)
        self.assertEqual(after["counts"]["topic_direct"], 0)
        self.assertEqual(after["counts"]["topic_pending"], 0)

    def test_changed_input_and_missing_coverage(self):
        row = self.fact("band", category="shape")
        self.write(row)
        old = importer.preview(*self.args)
        self.write(dict(row, content="stripe"))
        self.assertNotEqual(old["digest"], importer.preview(*self.args)["digest"])
        write = importer._write

        def damage(folder, *args):
            write(folder, *args)
            with closing(sqlite3.connect(folder / "memory.sqlite3")) as db, db:
                db.execute("DELETE FROM topic_member")

        with patch.object(importer, "_write", damage), self.assertRaises(StaleEngine):
            importer.stage(*self.args, self.gen)
        self.assertFalse(self.target.exists())
