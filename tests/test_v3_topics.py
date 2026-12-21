import sqlite3
import unittest

from src.memory.long_term_store import LongTermFact
from src.memory.v3 import topics


def event(n):
    return LongTermFact(
        id=f"f{n}", content=f"ceramic glaze sample {n}", is_manual=False, source="auto",
        kind="event", event_date=f"2031-02-0{n}", event_status="completed",
        timeline={"id": f"occ{n}"}, evidence=[{"source": "single", "id": n}],
    )


class TopicTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        topics.init(self.db)
        self.a, self.b, self.c = map(event, [1, 2, 3])

    def test_names_aliases_scope_and_reassignment(self):
        db = self.db
        tid = topics.assign(db, self.a, "Ｋiln  １", ["kiln 1", "Heat", "heat"],
                            aliases=["炉一", "炉一"], scope="porcelain")
        self.assertEqual(tid, topics.assign(db, self.b, "炉一", []))
        self.assertEqual(["Kiln 1", "Heat"], topics.for_fact(db, "f1"))
        self.assertEqual(["Kiln 1"], topics.for_fact(db, "f2"))
        before = topics.directory(db)
        with self.assertRaises(ValueError):
            topics.assign(db, self.c, "Kiln 2", [], aliases=["HEAT"])
        self.assertEqual(before, topics.directory(db))
        second = topics.assign(db, self.a, "Kiln 2", ["炉一"])
        self.assertNotEqual(second, tid)
        self.assertEqual(["Kiln 2", "Kiln 1"], topics.for_fact(db, "f1"))
        row = topics.candidates(db, "ＫＩＬＮ 1", limit=1)[0]
        self.assertEqual((tid, ["炉一"], "porcelain"), (row["id"], row["aliases"], row["scope"]))

    def test_candidates_before_creation_do_not_auto_merge(self):
        db = self.db
        tid = topics.assign(db, self.a, "Kiln 1", [], scope="低温烧制")
        topics.assign(db, self.b, "Kiln 2", [])
        for query in ("低温", "glaze"):
            self.assertEqual(tid, topics.candidates(db, query, facts=[self.a])[0]["id"])
        self.assertFalse(topics.candidates(db, "glaze", facts=[]))
        self.assertFalse(topics.candidates(db, "unrelated"))
        self.assertEqual(2, len(topics.directory(db)))

    def test_merge_redirect_chain_undo_and_caller_rollback(self):
        db = self.db
        a = topics.assign(db, self.a, "A", ["B"], aliases=["Alpha"])
        b = topics.assign(db, self.b, "B", [])
        c = topics.assign(db, self.c, "C", [])
        db.commit()
        topics.merge(db, a, b)
        topics.merge(db, b, c)
        self.assertEqual(c, topics.candidates(db, a)[0]["id"])
        with self.assertRaises(ValueError):
            topics.merge(db, c, a)
        self.assertEqual(["C"], topics.for_fact(db, "f1"))
        self.assertEqual(c, topics.candidates(db, "Alpha")[0]["id"])
        topics.undo_merge(db, b)
        self.assertEqual(["B"], topics.for_fact(db, "f1"))
        topics.undo_merge(db, a)
        self.assertEqual(["A", "B"], topics.for_fact(db, "f1"))
        topics.merge(db, a, b)
        topics.init(db)
        db.rollback()
        self.assertEqual(3, len(topics.directory(db)))

    def test_filtered_snapshot_cannot_reveal_merged_alias_or_digest(self):
        db = self.db
        a = topics.assign(db, self.a, "A", [], aliases=["Alpha"])
        b = topics.assign(db, self.b, "B", [])
        topics.merge(db, a, b)
        topics.consolidate(db, [self.a, self.b], ["f1", "f2"], "combined")
        public, = topics.directory(db, facts=[self.b])
        self.assertEqual(("", []), (public["summary"], public["aliases"]))
        self.assertFalse(topics.candidates(db, "Alpha", facts=[self.b]))
        self.assertFalse(topics.candidates(db, a, facts=[self.b]))
        original, = topics.directory(db, facts=[self.a])
        self.assertEqual(("A", ["Alpha"]), (original["name"], original["aliases"]))
        self.assertFalse(topics.candidates(db, b, facts=[self.a]))
        self.assertEqual("combined", topics.directory(db, facts=[self.a, self.b])[0]["summary"])
        topics.undo_merge(db, a)
        self.assertFalse(any(t["summary"] for t in topics.directory(db)))

    def test_edges_evidence_cycle_and_undo(self):
        db = self.db
        for f in (self.a, self.b, self.c):
            topics.assign(db, f, "A", [])
        for start, end, relation in [("f1", "f2", "caused_by"), ("f1", "f1", "related_to"),
                                     ("f2", "f3", "unknown")]:
            with self.assertRaises(ValueError):
                topics.link(db, start, end, relation)
        self.assertTrue(topics.link(db, "f1", "f2", "caused_by", evidence=["ref1"]))
        self.assertFalse(topics.link(db, "f1", "f2", "caused_by", evidence=["ref1"]))
        self.assertEqual(["ref1"], topics.edges(db, "f1")[0]["evidence"])
        self.assertTrue(topics.link(db, "f1", "f2", "caused_by", evidence=["ref2"]))
        edge = topics.edges(db, "f1")[0]
        self.assertEqual((["ref1", "ref2"], 2), (edge["evidence"], edge["version"]))
        self.assertFalse(topics.edges(db, "f2"))
        topics.link(db, "f1", "f2", "supersedes")
        topics.link(db, "f2", "f3", "summarizes")
        with self.assertRaises(ValueError):
            topics.link(db, "f3", "f1", "supersedes")
        topics.unlink(db, "f1", "f2", "supersedes")
        self.assertTrue(topics.link(db, "f3", "f1", "supersedes"))
        topics.invalidate(db, "f2")
        self.assertFalse(topics.edges(db, "f1"))

    def test_coverage_archive_correction_and_revocation(self):
        db = self.db
        facts = [self.a, self.b, self.c]
        for f in facts:
            topics.assign(db, f, "A", [])
        did = topics.consolidate(db, facts, ["f1", "f2"], "first")
        self.assertEqual(did, topics.consolidate(db, facts, ["f2", "f1"], "first"))
        self.assertEqual([("f1", 1, "2031-02-01"), ("f2", 1, "2031-02-02")],
                         [(r["fact_id"], r["version"], r["event_date"]) for r in topics.coverage(db, did)])
        topics.consolidate(db, facts, ["f2", "f3"], "second")
        self.assertFalse(any(f.archived for f in facts))
        for f in facts:
            f.archived, f.archive_reason = True, "consolidated"
        def summary():
            return topics.directory(db, facts=facts)[0]["summary"]
        self.assertEqual("first\n\nsecond", summary())
        self.a.content = "corrected"
        self.assertEqual("second", summary())
        self.c.evidence.clear()
        self.assertEqual("", summary())
        topics.invalidate(db, "f2")
        self.assertEqual("", topics.directory(db)[0]["summary"])

    def test_missing_coverage_row_cannot_publish(self):
        db = self.db
        facts = [self.a, self.b, self.c]
        for f in facts:
            topics.assign(db, f, "A", [])
        topics.consolidate(db, facts, ["f1", "f2", "f3"], "stale")
        db.execute("DELETE FROM topic_coverage WHERE fact_id='f2'")
        self.assertEqual("", topics.directory(db, facts=facts)[0]["summary"])

    def test_store_reload_hides_changed_version_and_removed_sources(self):
        from src.memory.v3.store import load_facts, save_facts
        db = self.db
        db.execute("CREATE TABLE v3_facts(id TEXT PRIMARY KEY,position INTEGER,payload TEXT)")
        db.execute("CREATE TABLE v3_fact_state(singleton INTEGER,revision INTEGER)")
        facts = [self.a, self.b]
        for f in facts:
            topics.assign(db, f, "A", [])
        topics.consolidate(db, facts, ["f1", "f2"], "batch")
        for f in facts:
            f.versions.append(f.snapshot())
            f.archived, f.archive_reason = True, "consolidated"
        save_facts(db, facts)
        self.assertEqual("batch", topics.directory(db)[0]["summary"])
        current = load_facts(db)
        current[0].versions.append(current[0].snapshot())
        save_facts(db, current)
        self.assertEqual("", topics.directory(db)[0]["summary"])
        save_facts(db, [self.a])
        self.assertEqual("", topics.directory(db)[0]["summary"])
        save_facts(db, [])
        self.assertEqual([], topics.directory(db))

    def test_invalid_coverage_never_publishes(self):
        db = self.db
        facts = [self.a, self.b, self.c]
        for f in facts:
            topics.assign(db, f, "A" if f != self.c else "C", [])
        self.b.timeline = self.a.timeline
        for ids in (["f1", "f2"], ["f1", "f3"], ["f1", "f1"], ["f1", "absent"]):
            with self.assertRaises(ValueError):
                topics.consolidate(db, facts, ids, "invalid")
        self.b.timeline = {"id": "occ2"}
        self.b.event_status = "planned"
        with self.assertRaises(ValueError):
            topics.consolidate(db, facts, ["f1", "f2"], "invalid")
        self.assertFalse(any(t["summary"] for t in topics.directory(db)))
