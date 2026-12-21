"""Synthetic R07 chat receipts, local calendar and restart boundaries."""
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.memory.conversation_store import ConversationStore
from src.memory.extraction_batches import message_hash
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import scheduler
from src.memory.v3.turns import TurnLedger


class ScheduleCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = ConversationStore(str(self.root), max_turns=0)
        self.addCleanup(self.store.close)
        self.session = SimpleNamespace(profile_id="p", conversation_store=self.store)
        self.app = SimpleNamespace(state=SimpleNamespace())
        self.ledger = TurnLedger(self.store)
        self.now = datetime(2032, 4, 8, 12).timestamp()
        self.config = {}
        self.reopen()

    def reopen(self):
        if hasattr(self, "db"):
            self.db.close()
        self.db = sqlite3.connect(self.root / "schedule.sqlite3")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        scheduler.init(self.db)

    def turn(self, text="sample", reply=None, *, ledger=None, finish=True, speaker="p"):
        ledger = ledger or self.ledger
        stream = "single" if ledger is self.ledger else "group:g"
        attempt = ledger.accept(stream, [self.ledger.instance], None, {"message": text})
        with patch("time.time", return_value=self.now):
            mid = ledger.store.append("user", text, turn=attempt)
            if reply:
                ledger.store.append("assistant", reply, turn=attempt, speaker=speaker, final_status="completed")
            elif finish:
                attempt.finish("failed")
        return mid

    def prepare(self, reason="auto"):
        with self.db:
            return scheduler.prepare(self.db, self.session, self.app, {}, config=self.config,
                                     reason=reason, now=self.now)

    def ack(self, work):
        with self.db:
            scheduler.ack(self.db, work)


class SchedulerTests(ScheduleCase):
    def test_clock(self):
        def check(n, idle, reason="auto"):
            return scheduler.due(self.db, now=self.now, count=n, last_at=self.now-idle*60,
                                 config=self.config, reason=reason)
        self.assertFalse(check(9, 120))
        self.assertFalse(check(10, 29))
        self.assertTrue(check(10, 30))
        self.assertTrue(check(60, 0))
        self.assertFalse(check(0, 0, "reset"))
        self.assertFalse(check(1, 0, "unconfirmed"))
        self.config["auto_enabled"] = False
        self.assertFalse(check(60, 60, "daily"))
        self.assertTrue(check(1, 0, "manual"))

    def test_sixty_freezes_before_later_turns_and_rollback_keeps_page(self):
        for _ in range(61):
            self.turn()
        work = self.prepare()
        self.assertEqual(60, len(work["rows"]))
        self.turn("later")
        scheduler.ack(self.db, work)
        self.db.rollback()
        self.reopen()
        self.assertEqual(work, self.prepare())
        self.ack(work)
        self.ack(work)
        self.assertIsNone(self.prepare())
        self.assertEqual(2, len(self.prepare("manual")["rows"]))

    def test_accumulation_includes_replies_excludes_open_restricted_and_legacy(self):
        self.store.append("user", "legacy")
        self.turn("   ")
        self.turn("open", finish=False)
        mid = self.turn("filtered")
        SourcePolicy(self.root).restrict("single", mid, "no_record")
        for _ in range(5):
            self.turn()
        self.now += 7200
        self.assertIsNone(self.prepare())
        for _ in range(5):
            self.turn("question", "answer")
        self.now += 1799
        self.assertIsNone(self.prepare())
        self.now += 1
        work = self.prepare()
        self.assertEqual(15, len(work["rows"]))
        self.assertEqual({"sample", "question", "answer"}, {r["content"] for r in work["rows"].values()})
        self.ack(work)
        self.assertIsNone(self.prepare("daily"))

    def test_reset_daily_and_downtime(self):
        self.turn("first")
        first = self.prepare("reset")
        self.store.reset_context()
        self.turn("next")
        self.assertEqual(first, self.prepare("daily"))
        self.ack(first)
        second = self.prepare()
        self.assertEqual(["next"], [r["content"] for r in second["rows"].values()])
        self.ack(second)
        self.turn("late")
        self.assertIsNone(self.prepare("daily"))
        self.now += 86400
        self.turn("tomorrow")
        self.now += 86400
        self.turn("today")
        self.reopen()
        for day in ["2032-04-08", "2032-04-09"]:
            item = self.prepare()
            self.assertEqual(day, item["day"])
            self.ack(item)
        self.assertIsNone(self.prepare())
        self.assertEqual("2032-04-10", self.prepare("reflection")["day"])

    def test_reset_enqueues_behind_paused_page_and_excludes_concurrent_append(self):
        self.turn("old")
        old = self.prepare("manual")
        self.config["reset_through"] = self.turn("before")
        self.store.reset_context(up_to_id=self.config["reset_through"])
        self.turn("after")
        self.assertEqual(old, self.prepare("reset"))
        self.ack(old)
        self.reopen()
        frozen = self.prepare()
        self.assertEqual(["before"], [r["content"] for r in frozen["rows"].values()])
        self.ack(frozen)
        self.assertIsNone(self.prepare())
        self.assertEqual(["after"], [r["content"] for r in self.prepare("manual")["rows"].values()])

    def test_skip_blocked_window_does_not_consume_or_advance_past_gap(self):
        self.config.update(force_turns=1, min_turns=1)
        self.turn("blocked")
        first = self.prepare()
        self.config["skip_pages"] = {first["key"]}
        self.turn("ready")
        second = self.prepare()
        self.assertEqual(["ready"], [r["content"] for r in second["rows"].values()])
        self.ack(second)
        self.reopen()
        self.assertIsNone(self.prepare())
        self.assertIsNone(self.prepare("daily"))
        self.assertEqual(0, self.db.execute("SELECT committed FROM v3_frontiers").fetchone()[0])
        self.assertEqual(first, self.prepare("manual"))
        self.ack(first)
        self.assertEqual(2, self.db.execute("SELECT committed FROM v3_frontiers").fetchone()[0])
        self.assertIsNone(self.prepare("manual"))

    def test_completion_out_of_order_across_reset(self):
        slow = self.ledger.accept("single", [self.ledger.instance], "slow", {"message": "slow"})
        boundary = self.store.append("user", "slow", turn=slow)
        self.turn("fast")
        slow.finish("failed")
        self.config["reset_through"] = boundary
        prior = self.prepare("reset")
        self.assertEqual(["slow"], [row["content"] for row in prior["rows"].values()])
        self.ack(prior)
        later = self.prepare("manual")
        self.assertEqual(["fast"], [row["content"] for row in later["rows"].values()])
        self.ack(later)
        self.assertIsNone(self.prepare("manual"))

    def test_regeneration_single_turn_and_auto_pause(self):
        self.turn("keep", "draft")
        turn, = self.ledger.ended(self.ledger.instance, "single")
        retry = self.ledger.accept("single", [self.ledger.instance], "again", {"message": "keep"},
                                   regenerate_turn_id=turn["turn_id"])
        with patch("time.time", return_value=self.now):
            self.store.append("assistant", "revision", turn=retry, final_status="completed")
        self.config.update(force_turns=2, min_turns=2)
        self.assertIsNone(self.prepare())
        self.turn("second")
        work = self.prepare()
        self.assertEqual(4, len(work["rows"]))
        self.assertTrue(scheduler.valid(work, self.session, self.app, {}, config=self.config))
        self.config["auto_enabled"] = False
        self.assertFalse(scheduler.valid(work, self.session, self.app, {}, config=self.config))
        self.assertIsNone(self.prepare())
        self.config["auto_enabled"] = True
        self.assertEqual(work, self.prepare())

    def test_group_source_and_withdrawal(self):
        group = ConversationStore(str(self.root / "g"), max_turns=0)
        self.addCleanup(group.close)
        self.app.state.group_manager = SimpleNamespace(
            get_group_ids_for_profile=lambda _: ["g"], get_conversation_store=lambda _: group)
        self.turn("one")
        self.turn("two", "three", ledger=TurnLedger(group), speaker="other")
        work = self.prepare("manual")
        self.assertTrue(work["rows"]["group:g:2"]["foreign_speaker"])
        self.assertNotIn("start_char", work["rows"]["single:1"])
        self.assertEqual({"single", "group:g"}, {r["source"] for r in work["rows"].values()})
        self.app.state.group_manager = None
        self.assertFalse(scheduler.valid(work, self.session, self.app, {}, config=self.config))
        fresh = self.prepare("manual")
        self.assertNotEqual(work["key"], fresh["key"])
        self.assertEqual(["one"], [r["content"] for r in fresh["rows"].values()])
        self.ack(fresh)
        self.assertIsNone(self.prepare("manual"))

    def test_identical_message_in_replacement_store_cannot_validate_old_turn(self):
        self.turn("duplicate")
        old = self.prepare("manual")
        other = ConversationStore(str(self.root / "replacement"), max_turns=0)
        self.addCleanup(other.close)
        self.ledger = TurnLedger(other)
        self.session.conversation_store = other
        self.turn("duplicate")
        self.assertFalse(scheduler.valid(old, self.session, self.app, {}, config=self.config))
        new = self.prepare("manual")
        self.assertNotEqual(old["key"], new["key"])
        self.assertNotEqual(old["rows"]["single:1"]["turn_id"], new["rows"]["single:1"]["turn_id"])

    def test_partial_restriction_after_seal_replans_only_allowed_text(self):
        mid = self.turn("public-private")
        old = self.prepare("manual")
        SourcePolicy(self.root).restrict("single", mid, "no_record", content="public-private", start=6, end=14)
        self.assertFalse(scheduler.valid(old, self.session, self.app, {}, config=self.config))
        current = self.prepare()
        self.assertNotEqual(old["key"], current["key"])
        self.assertEqual(["public        "], [row["content"] for row in current["rows"].values()])
        self.assertEqual("public", self.store.get_memory_source_message(mid)["content"])
        self.assertTrue(scheduler.valid(current, self.session, self.app, {}, config=self.config))
        self.assertFalse(scheduler.ack(self.db, old))
        self.ack(current)
        self.assertIsNone(self.prepare("manual"))

    def test_short_turn_moves_together_to_next_page(self):
        self.config["page_chars"] = 8
        self.turn("chunk")
        self.turn("ask", "reply")
        first = self.prepare("manual")
        self.assertEqual(["chunk"], [row["content"] for row in first["rows"].values()])
        self.ack(first)
        second = self.prepare()
        self.assertEqual(["ask", "reply"], [row["content"] for row in second["rows"].values()])
        self.ack(second)
        self.assertIsNone(self.prepare("reflection"))

    def test_slice_hash_and_revocation(self):
        self.config["page_chars"] = 4
        mid = self.turn("abcdefghi")
        work = self.prepare("manual")
        row = next(iter(work["rows"].values()))
        self.assertEqual((0, 4, message_hash("abcdefghi")),
                         (row["start_char"], row["end_char"], row["content_hash"]))
        SourcePolicy(self.root).restrict("single", mid, "deleted")
        self.assertFalse(scheduler.valid(work, self.session, self.app, {}, config=self.config))
        self.assertIsNone(self.prepare("manual"))
