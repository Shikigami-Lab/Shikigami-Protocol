"""R06. Real stores, offline synthetic sources, one disposable recovery target."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.memory.conversation_store import ConversationStore
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import LongTermStore
from src.memory.reflection_history import ReflectionHistory
from src.memory.source_policy import SourcePolicy
from src.memory.v3.turns import TurnLedger
from src.memory.v3.replay import Replay, Source


class ReplayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.legacy = self.root / "baseline"
        self.chat = self.chat_store("single")
        self.instance = TurnLedger(self.chat).instance
        self.policy = SourcePolicy(self.chat.storage_root, self.instance)
        self.sources = {"single": Source(self.instance, self.chat._db_path)}
        self.restart()
        self.db.execute("CREATE TABLE target (stream, mid, pos, body, PRIMARY KEY(stream,mid,pos))")

    def chat_store(self, name):
        store = ConversationStore(str(self.root / name), max_turns=0)
        self.addCleanup(store.close)
        return store

    def restart(self):
        if hasattr(self, "db"):
            self.db.close()
        self.db = sqlite3.connect(self.root / "recovery.db")
        self.addCleanup(self.db.close)
        self.replay = Replay(self.db, self.policy, "trial-a")

    def capture(self, cursor=0, offset=None, state=None):
        store = LongTermStore(str(self.legacy))
        rev = store.curation_progress_snapshot()[0]
        offsets = {"single": offset} if offset else {}
        self.assertTrue(store.apply_curation_progress(rev, [], {"single": cursor}, offsets, state or {}))
        return self.replay.capture_snapshot(self.legacy, self.sources)

    def apply(self, db, part, row):
        if part.kind == "invalidate":
            self.assertIsNone(row)
            db.execute("DELETE FROM target WHERE stream=? AND mid=?", (part.stream, part.mid))
        else:
            db.execute("INSERT INTO target VALUES(?,?,?,?)",
                       (part.stream, part.mid, part.start, row["content"]))
        return True

    def partition(self, plan):
        for stream in plan.watermarks:
            with self.subTest(stream=stream):
                done, excluded, pending = [
                    {p for p in items if p.stream == stream}
                    for items in (plan.processed, plan.excluded, plan.pending)]
                self.assertFalse(done & excluded or done & pending or excluded & pending)
                self.assertEqual({p for p in plan.expected if p.stream == stream}, done | excluded | pending)

    def test_thirty_days_legacy_offset_new_group_old_edits_and_cold_restart(self):
        for text in ("old", "remove", "unchanged", "prefix-tail", "backlog"):
            self.chat.append("user", text)
        thoughts = ReflectionHistory(self.chat.storage_root)
        thoughts.append("seed", 1)
        self.sources["reflection"] = Source(self.instance, thoughts.path)
        offset = dict(id=4, content_hash=message_hash("prefix-tail"), offset=7)
        base = self.capture(3, offset)
        self.assertEqual((base["single"]["upper"], base["single"]["cursor"]), (5, 3))
        self.assertEqual(base["single"]["offset"], offset)
        old_file = self.legacy / "long_term_facts.json"
        old_bytes = old_file.read_bytes()
        log = self.root / "artifact.txt"
        log.write_bytes(b"confirmed-once")
        group = self.chat_store("g")
        group.append("user", "outside")
        self.policy.membership("g", [], [self.policy.profile], 1)
        for day in range(1, 31):
            ts = 1900000000 + day * 86400
            with patch("src.memory.conversation_store.time.time", return_value=ts):
                self.chat.append("user", f"sample-{day}")
                self.chat.append("assistant", "ok")
                if day == 6:
                    self.sources["group:g"] = Source(TurnLedger(group).instance, group._db_path)
                if day >= 6:
                    group.append("user", f"tile-{day}", sender="unit")
                if day == 13:
                    rows = self.chat.get_all()
                    next(row for row in rows if row.id == 1).content = "new"
                    self.chat.save_all(rows)
                if day == 16:
                    self.chat.delete_by_id(2)
                if day == 18:
                    self.policy.restrict("single", 6, "no_record")
                if day == 21:
                    self.policy.restrict("single", 8, "forgotten")
            thoughts.append("cycle", ts)
            self.replay.plan_delta(self.sources)
        with patch("src.memory.conversation_store.time.time", return_value=ts + 1):
            long_id = self.chat.append("user", "λ" * 13001)
        plan = self.replay.plan_delta(self.sources, receipts={"write-1": "confirmed"})
        self.partition(plan)
        self.assertFalse(plan.blockers)
        self.assertEqual(plan.watermarks["group:g"]["first"], 1)
        self.assertEqual(plan.watermarks["group:g"]["first_allowed"], 2)
        expected = {"single": {1, 4, 5, *range(6, 67)} - {6, 8},
                    "group:g": set(range(2, 27)), "reflection": set(range(1, 32))}
        for stream, ids in expected.items():
            self.assertEqual({p.mid for p in plan.pending if p.stream == stream and p.kind == "extract"}, ids)
        self.assertEqual({(p.stream, p.mid) for p in plan.excluded},
                         {("single", 2), ("single", 6), ("single", 8), ("group:g", 1)})
        self.assertTrue({1, 2, 6, 8} <= {p.mid for p in plan.pending if p.kind == "invalidate"})
        self.assertEqual([p.start for p in plan.pending if p.mid == long_id], [0, 6000, 12000])
        self.assertEqual(plan, self.replay.plan_delta(dict(reversed(list(self.sources.items())))))
        cut = next(i for i, p in enumerate(plan.pending) if p.mid == long_id) + 1
        self.assertEqual(self.replay.resume(self.sources, self.apply, limit=cut), cut)
        self.restart()
        partial = self.replay.plan_delta(self.sources)
        self.partition(partial)
        self.assertEqual(partial.pending, plan.pending[cut:])
        self.assertEqual(partial.processed, set(plan.pending[:cut]))
        self.replay.resume(self.sources, self.apply, limit=999)
        self.assertEqual(self.replay.resume(self.sources, self.apply, limit=999), 0)
        final = self.replay.plan_delta(self.sources)
        self.partition(final)
        self.assertFalse(final.pending)
        for name, ids in expected.items():
            rows = self.db.execute("SELECT mid,body FROM target WHERE stream=? ORDER BY mid,pos", (name,))
            bodies = {}
            for mid, text in rows:
                bodies[mid] = bodies.get(mid, "") + text
            self.assertEqual(set(bodies), ids)
            if name == "single":
                self.assertEqual((bodies[1], bodies[4], bodies[long_id]), ("new", "tail", "λ" * 13001))
        self.assertEqual(old_bytes, old_file.read_bytes())
        self.assertEqual(log.read_bytes(), b"confirmed-once")

    def test_restrictions_between_preview_and_resume_and_stale_restoration(self):
        self.capture()
        text = "aaHIDDENbb"
        self.chat.append("user", text)
        self.chat.append("assistant", "truncated", generation_status="failed")
        self.chat.append("tool", "action")
        self.replay.plan_delta(self.sources)
        self.policy.restrict("single", 1, "no_record", content=text, start=2, end=8)
        self.replay.resume(self.sources, self.apply, limit=10)
        self.assertEqual(self.db.execute("SELECT pos,body FROM target ORDER BY pos").fetchall(),
                         [(0, "aa"), (8, "bb")])
        saved = self.chat.get_all()
        self.chat.delete_by_id(1)
        self.replay.plan_delta(self.sources)
        self.restart()
        self.chat.save_all(saved)
        self.replay.resume(self.sources, self.apply, limit=10)
        self.assertEqual(self.db.execute("SELECT * FROM target").fetchall(), [])
        self.assertIn(1, [p.mid for p in self.replay.plan_delta(self.sources).excluded])

    def test_old_gap_correction_priority_and_unresolved_action(self):
        self.chat.append("user", "pending")
        self.chat.append("user", "superseded")
        gap = dict(source="single", id=1, content_hash=message_hash("pending"), start_char=1, end_char=4)
        self.capture(2, state={"extraction": {"pending": {"q": {"sources": [gap], "status": "pending"}}}})
        self.chat.append("user", "new")
        plan = self.replay.plan_delta(self.sources, corrections={("single", 2): (2, "event-v2")},
                                      receipts={"op": "unknown"})
        self.assertTrue(plan.blockers)
        self.assertEqual(self.replay.resume(self.sources, self.apply, limit=9), 0)
        self.restart()
        plan = self.replay.plan_delta(self.sources, receipts={"op": "confirmed"})
        self.assertEqual([(p.kind, p.mid) for p in plan.pending],
                         [("invalidate", 2), ("correct", 2), ("extract", 1), ("extract", 3)])
        self.assertEqual(plan.pending[1].event, "event-v2")
        self.assertEqual((plan.pending[2].start, plan.pending[2].end), (1, 4))
        self.policy.restrict("single", 2, "deleted")
        self.assertFalse(any(p.kind == "correct" for p in self.replay.plan_delta(self.sources).pending))

    def test_transaction_rollback_and_recheck(self):
        self.capture()
        self.chat.append("user", "before")

        def interrupted(db, part, row):
            self.apply(db, part, row)
            raise RuntimeError("stop")

        with self.assertRaises(RuntimeError):
            self.replay.resume(self.sources, interrupted, limit=1)
        self.assertFalse(self.db.execute("SELECT * FROM target").fetchall())
        self.assertEqual(self.replay.resume(self.sources, self.apply, limit=1), 1)
        rows = self.chat.get_all()
        rows[0].content = "after"
        self.chat.save_all(rows)
        self.replay.resume(self.sources, self.apply, limit=2)
        self.assertEqual(self.db.execute("SELECT body FROM target").fetchall(), [("after",)])

    def test_audience_open_turn_and_missing_source(self):
        self.capture()
        ledger = TurnLedger(self.chat)
        for token, audience in (("other", "other"), ("open", self.instance)):
            attempt = ledger.accept("single", [audience], token, {})
            self.chat.append("user", token, turn=attempt)
            if token == "other":
                attempt.finish("completed")
        self.assertTrue(self.replay.plan_delta(self.sources).blockers)
        attempt.finish("failed")
        plan = self.replay.plan_delta(self.sources)
        self.assertEqual([p.mid for p in plan.pending if p.kind == "extract"], [2])
        self.assertTrue(self.replay.plan_delta({}).blockers)
        wrong = {"single": Source("different", self.chat._db_path)}
        self.assertTrue(self.replay.plan_delta(wrong).blockers)
        with self.assertRaises(ValueError):
            Replay(self.db, SourcePolicy(self.chat.storage_root, "different"), "trial-a")

    def test_adding_turn_tables_does_not_replay_an_entire_legacy_group(self):
        group = self.chat_store("legacy")
        group.append("user", "once")
        name = "group:legacy"
        # The stable host binding is already known before turn tables are installed.
        with group._conn as db:
            db.execute("CREATE TABLE v3_identity(singleton INTEGER PRIMARY KEY, instance TEXT)")
            db.execute("INSERT INTO v3_identity VALUES(1,'g')")
        self.sources[name] = Source("g", group._db_path)
        self.capture()
        self.assertEqual(self.replay.resume(self.sources, self.apply, limit=5), 1)
        TurnLedger(group)
        self.assertFalse(self.replay.plan_delta(self.sources).pending)
        self.sources[name] = Source("g", None, allowed=False)
        self.assertEqual(self.replay.resume(self.sources, self.apply, limit=5), 1)
        self.assertFalse(self.db.execute("SELECT * FROM target").fetchall())

    def test_partial_restriction_cannot_fall_back_to_superseded_value(self):
        self.chat.append("user", "old-x")
        self.capture(1)
        self.policy.restrict("single", 1, "deny_model", content="old-x", start=4, end=5)
        plan = self.replay.plan_delta(self.sources, corrections={("single", 1): (9, "event-9")})
        self.assertTrue(plan.blockers)
        self.assertFalse(any(p.kind in ("correct", "extract") for p in plan.pending))
        self.assertEqual(self.replay.resume(self.sources, self.apply, limit=3), 0)

    def test_revocation_while_applying_aborts_before_dispatching_more(self):
        self.capture()
        self.chat.append("user", "start")
        self.chat.append("user", "withdraw")
        seen = []

        def revoke(db, part, row):
            seen.append(part.mid)
            self.policy.restrict("single", 2, "no_record_current_ok")
            return self.apply(db, part, row)

        with self.assertRaises(RuntimeError):
            self.replay.resume(self.sources, revoke, limit=2)
        self.assertEqual(seen, [1])
        self.assertFalse(self.db.execute("SELECT * FROM target").fetchall())
        self.replay.resume(self.sources, self.apply, limit=5)
        self.assertEqual(self.db.execute("SELECT body FROM target").fetchall(), [("start",)])

    def test_correction_is_a_reference_and_has_no_external_execution_path(self):
        self.capture()
        self.chat.append("user", "former")
        self.chat.append("user", "later")
        self.replay.plan_delta(self.sources, corrections={("single", 1): (5, "event-5")})
        calls = []

        def reducer(db, part, row):
            calls.append((part.kind, part.event, row and row["content"]))
            return True

        self.replay.resume(self.sources, reducer, limit=10)
        self.restart()
        self.replay.resume(self.sources, reducer, limit=10)
        self.assertEqual(calls, [("invalidate", "event-5", None), ("correct", "event-5", None),
                                 ("extract", "", "later")])
        journal = "\n".join(self.db.iterdump())
        self.assertNotIn("former", journal)
        self.assertNotIn("later", journal)
        with self.assertRaises(ValueError):
            self.replay.plan_delta(self.sources, corrections={("single", 1): ""})

    def test_older_chat_snapshot_cannot_reverse_a_seen_edit(self):
        self.chat.append("user", "v1")
        self.capture(1)
        backup = self.root / "earlier.db"
        saved = sqlite3.connect(backup)
        self.addCleanup(saved.close)
        self.chat._conn.backup(saved)
        rows = self.chat.get_all()
        rows[0].content = "v2"
        self.chat.save_all(rows)
        self.replay.resume(self.sources, self.apply, limit=5)
        self.restart()
        self.sources["single"] = Source(self.instance, backup)
        self.assertTrue(self.replay.plan_delta(self.sources).blockers)
        self.assertEqual(self.replay.resume(self.sources, self.apply, limit=5), 0)
        self.assertEqual(self.db.execute("SELECT body FROM target").fetchall(), [("v2",)])

    def test_reordered_timestamps_keep_user_before_linked_reply(self):
        self.capture()
        turn = TurnLedger(self.chat).accept("single", [self.instance], "r", {})
        with patch("src.memory.conversation_store.time.time", return_value=99):
            self.chat.append("user", "question", turn=turn)
        with patch("src.memory.conversation_store.time.time", return_value=87):
            self.chat.append("assistant", "answer", turn=turn, final_status="completed")
        seen = []

        def collect(db, part, row):
            seen.append((row["id"], row["turn_id"]))
            return True

        self.replay.resume(self.sources, collect, limit=2)
        self.assertEqual(seen, [(1, turn.turn_id), (2, turn.turn_id)])

    def test_late_correction_never_rolls_back_or_creates_another_version(self):
        self.capture()
        self.chat.append("user", "base")
        key = ("single", 1)
        calls = []

        def replace(db, part, row):
            if part.kind == "correct":
                calls.append(part.event)
                db.execute("INSERT OR REPLACE INTO target VALUES('single',1,0,?)", (part.event,))
            return True

        for event in ((1, "v1"), (2, "v2")):
            self.replay.plan_delta(self.sources, corrections={key: event})
            self.assertEqual(self.replay.resume(self.sources, replace, limit=8), 2)
        self.restart()
        before = self.replay.plan_delta(self.sources)
        version = self.db.execute("SELECT max(version) FROM replay_changes").fetchone()
        for invalid in ((1, "v1"), (2, "conflict"), (0, "bad"), (True, "bad"), ("3", "bad"),
                        (3, ""), "v1", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.replay.plan_delta(self.sources, corrections={key: invalid})
        self.assertEqual(before, self.replay.plan_delta(self.sources, corrections={key: (2, "v2")}))
        self.assertEqual(self.db.execute("SELECT max(version) FROM replay_changes").fetchone(), version)
        self.assertEqual([p.sequence for p in before.processed if p.kind == "correct"], [2])
        self.assertEqual(self.replay.resume(self.sources, replace, limit=8), 0)
        self.assertEqual(self.db.execute("SELECT body FROM target").fetchall(), [("v2",)])
        self.assertEqual(calls, ["v1", "v2"])

    def test_out_of_order_unseen_event_and_batch_rollback(self):
        self.capture()
        self.chat.append("user", "a")
        self.chat.append("user", "b")
        a, b = ("single", 1), ("single", 2)
        before = self.replay.plan_delta(self.sources, corrections={b: (12, "early")})
        with self.assertRaises(ValueError):
            self.replay.plan_delta(self.sources, corrections={a: (1, "fresh"), b: (11, "late")})
        self.restart()
        self.assertEqual(before, self.replay.plan_delta(self.sources))

    def test_revision_replaces_unfinished_long_message(self):
        text = "z" * 7200
        self.chat.append("user", text)
        self.capture(0, dict(id=1, content_hash=message_hash(text), offset=4000))
        rows = self.chat.get_all()
        rows[0].content = "q" * 7200
        self.chat.save_all(rows)
        plan = self.replay.plan_delta(self.sources)
        self.assertEqual([(p.start, p.end) for p in plan.pending if p.kind == "extract"],
                         [(0, 6000), (6000, 7200)])
        self.replay.resume(self.sources, self.apply, limit=2)
        self.restart()
        rows[0].content = "revised"
        self.chat.save_all(rows)
        self.replay.resume(self.sources, self.apply, limit=2)
        self.assertEqual(self.db.execute("SELECT body FROM target").fetchall(), [("revised",)])
