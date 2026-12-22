"""Synthetic regressions for occurrence evidence, user locks and review scheduling."""
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import TestCase, IsolatedAsyncioTestCase

from unittest.mock import patch

import test_v3_operations as commands
import test_v3_batch_review as reviews
from src.memory.v3 import operations, batch_review
from src.memory.v3.budget import BudgetDenied, BudgetLedger, Call, Limits
from src.memory.v3.transport import SendError


class EvidenceTests(TestCase):
    setUp = commands.Commands.setUp
    apply = commands.Commands.apply
    facts = commands.Commands.facts

    def test_chinese_measurement_survives_extraction(self):
        text = "今天排练四十分钟。"
        self.rows["a"] = commands.row(1, text)
        metric = dict(name="时长", unit="分钟", value=40)
        op = dict(self.add, quote=text, content="排练40分钟", metrics=[metric])
        self.assertEqual(self.apply(op), ["applied"])
        fact, = self.facts()
        self.assertEqual(fact.timeline["metrics"], [metric])
        self.assertNotIn("invalid_metrics", fact.timeline)

    def test_particle_after_unit_preserves_quote_span_and_valid_metric(self):
        text = "用了30分钟的时间"
        self.rows["a"] = commands.row(1, text)
        metric = dict(name="时长", unit="分钟", value=30)
        op = dict(self.add, quote="30分钟", content="耗时30分钟", metrics=[metric])
        self.assertEqual(self.apply(op), ["applied"])
        fact, = self.facts()
        self.assertEqual(fact.timeline["metrics"], [metric])
        self.assertNotIn("invalid_metrics", fact.timeline)

    def test_explicit_date_with_no_literal_in_quote(self):
        op = dict(self.add, event_date="2024-01-02", date_basis="inferred")
        self.assertEqual(self.apply(op), ["applied"])
        self.assertEqual(self.facts()[0].event_date, "2024-01-02")

    def edit(self, action, text, **fields):
        self.rows["extra"] = commands.row(18, text)
        return commands.change(action, self.facts()[0], "extra", text, **fields)

    def test_retention_reason_is_context_not_an_archive_lock(self):
        self.apply(dict(self.add, retention_reason="First edition"))
        fact, = self.facts()
        self.assertFalse(fact.curation_protected)
        self.assertEqual(self.apply(self.edit("forget", "另有蓝色样张")), ["blocked"])
        self.assertEqual(self.apply(self.edit("archive", "另有蓝色样张")), ["applied"])
        archived, = self.facts()
        self.assertTrue(archived.archived)
        self.assertEqual(archived.retention_reason, "First edition")

    def test_truncated_negation_does_not_lock(self):
        self.apply(self.add)
        keep = self.edit("keep", "请不要永久保留")
        self.assertEqual(self.apply(dict(keep, quote="永久保留")), ["unchanged"])
        self.assertFalse(self.facts()[0].curation_protected)

    def test_reflection_context_is_not_user_authority(self):
        self.rows["r"] = commands.row(18, "A print", role="assistant",
                                      source="reflection", reference="reflection:18")
        op = dict(self.add, evidence=["r"], quote="A print", protect=True)
        mixed = dict(op, evidence=["r", "a"], quotes={"a": self.add["quote"]})
        self.assertEqual(self.apply(op, mixed), ["blocked", "applied"])
        fact, = self.facts()
        self.assertTrue(fact.curation_protected)
        self.assertEqual(fact.evidence[0]["assertion"], "inner_thought")
        self.assertEqual(self.apply(self.edit("archive", "结束")), ["blocked"])

    def test_lock_requires_a_user_source(self):
        self.rows["a"]["role"] = "assistant"
        self.assertEqual(self.apply(dict(self.add, subject="self", protect=True)), ["blocked"])
        self.assertFalse(self.facts())

    def test_masked_keep_suffix_does_not_lock(self):
        text = "这份色卡，请永久保留"
        self.rows["x"] = commands.row(60, text, masked_spans=[(5, len(text))])
        self.assertEqual(self.apply(dict(op="add", evidence=["x"], quote="这份色卡",
                                         kind="stable", topic="颜料", content="色卡")), ["applied"])
        self.assertFalse(self.facts()[0].curation_protected)

    def test_review_can_archive_past_and_undated_plans(self):
        for mid, text in enumerate(("2020年1月1日取票", "稍后取票"), 70):
            self.rows["x"] = commands.row(mid, text)
            self.assertEqual(self.apply(dict(self.add, evidence=["x"], quote=text, content=text,
                                             event_status="planned", event_date="2020-01-01" if mid == 70 else None)), ["applied"])
            fact = next(f for f in self.facts() if f.evidence[0]["id"] == mid)
            self.assertEqual(fact.event_date, "2020-01-01" if mid == 70 else None)
            rev = commands.revision(fact)
            self.assertEqual(self.apply(dict(op="archive", id=fact.id, expected_revision=rev,
                                             _review={fact.id: rev})), ["applied"])

    def test_protected_future_commitment_rejects_archive(self):
        op = dict(self.add, event_status="planned", event_date="2099-01-01", protect=True)
        self.assertEqual(self.apply(op), ["applied"])
        fact, = self.facts()
        self.assertEqual(self.apply(commands.change("archive", fact, "b", "更正")), ["blocked"])
        rev = commands.revision(fact)
        self.assertEqual(self.apply(dict(op="archive", id=fact.id, expected_revision=rev,
                                         _review={fact.id: rev})), ["blocked"])

    def test_clipped_date_cannot_cross_mask(self):
        self.rows["x"] = commands.row(40, "大后天排练", masked_spans=[(0, 1)])
        op = dict(self.add, evidence=["x"], quote="大后天排练", event_status="planned")
        self.assertEqual(self.apply(op), ["blocked"])

    def test_explicit_keep_locks_existing_record(self):
        self.apply(self.add)
        keep = self.edit("keep", "这条请永久保留", protect=True)
        self.assertEqual(self.apply(keep, keep), ["applied", "unchanged"])
        self.assertTrue(self.facts()[0].curation_protected)

    def test_user_lock_survives_unrelated_quote_and_note_change(self):
        text = "请永久保留这份色卡"
        self.rows["a"] = commands.row(1, text)
        self.assertEqual(self.apply(dict(op="add", evidence=["a"], quote=text,
                                         content="色卡", topic="颜料", kind="stable", protect=True)), ["applied"])
        self.assertTrue(self.facts()[0].curation_protected)
        for action, fields in (("update", dict(retention_reason="", content="样本")),
                               ("archive", {}), ("forget", {})):
            cmd = self.edit(action, "新样本到了", **fields)
            self.assertEqual(self.apply(cmd, allow_forget=True), ["blocked"])
        self.assertEqual(self.facts()[0].content, "色卡")


class ScheduleTests(IsolatedAsyncioTestCase):
    asyncSetUp = reviews.ReviewTests.asyncSetUp
    seed = reviews.ReviewTests.seed
    respond = reviews.ReviewTests.respond
    preview = reviews.ReviewTests.preview
    call = reviews.ReviewTests.call
    write = reviews.ReviewTests.write

    async def tick(self, days):
        self.m._cfg.update(v3_allow_forget=True, curation_interval_days=7)
        now = datetime(2031, 3, 4, 12) + timedelta(days=days)
        return await batch_review.run(self.app, self.session, self.m, now=now)

    async def test_future_range_and_undated_logistics_follow_review(self):
        from src.memory.v3 import store
        with self.m.facts.transaction() as db:
            facts = store.load_facts(db)
            for fact in facts:
                fact.kind = "event"
                fact.event_status = "planned"
                fact.event_date = None
                if fact.id == self.a.id:
                    fact.occurred_from, fact.occurred_to = "2099-01-01", "2099-01-03"
            store.save_facts(db, facts)
        result = await self.tick(0)
        self.assertEqual(result["status"], "applied")
        with self.m.facts._connection(write=False) as db:
            rows = {f.id: f for f in store.load_facts(db)}
            receipt = batch_review.summary(batch_review.get(db, result["review_id"]))
        self.assertTrue(rows[self.a.id].archived)
        self.assertTrue(rows[self.b.id].archived)
        self.assertCountEqual(receipt["changed_ids"], [self.a.id, self.b.id])
        self.assertEqual(receipt["count"], 2)

    async def test_unsent_pause_resumes_next_day(self):
        self.send.side_effect = BudgetDenied("limit")
        self.assertEqual((await self.tick(0))["status"], "paused_budget")
        self.assertIsNone(await self.tick(0))
        with self.m.facts._connection(write=False) as db:
            self.assertIsNone(batch_review._last(db))
        self.send.side_effect = self.respond
        self.assertEqual((await self.tick(1))["status"], "applied")
        self.assertIsNone(await self.tick(7))
        self.assertEqual(self.send.await_count, 2)

    async def test_unsent_local_stops_do_not_block_later_reviews(self):
        for status in ("conflict", "interrupted", "running"):
            with self.subTest(status=status), self.m.facts.transaction() as db:
                db.execute("INSERT INTO batch_reviews(id,day,automatic,status) VALUES(?,?,1,?)",
                           (status, "2031-03-04", status))
            with self.subTest(status=status):
                self.assertIsNone(await self.tick(0))
                with patch.object(batch_review.specialist, "snapshot", return_value={"calls": 1}):
                    self.assertIsNone(await self.tick(41))
                with patch.object(batch_review.specialist, "snapshot", return_value={"calls": 0}):
                    self.assertIsNotNone(await self.tick(41))
            with self.m.facts.transaction() as db:
                db.execute("DELETE FROM batch_reviews")

    async def test_budget_error_with_recorded_attempt_is_not_resumable(self):
        self.send.side_effect = BudgetDenied("ledger error")
        with patch.object(batch_review.specialist, "snapshot", return_value={"calls": 1}):
            self.assertEqual((await self.tick(0))["status"], "failed")
        self.assertIsNone(await self.tick(8))
        self.send.assert_awaited_once()

    async def test_stale_running_checks_durable_dispatch_state(self):
        ledger = BudgetLedger(Path(self.m._storage_root) / "review.sqlite3",
                              Limits(profile_calls=2), strict=False, namespace="test:")
        call = Call(self.m.engine_version.profile_id, "pending", "review", "fake", 100, 20, None)
        ledger.reserve(call, "fake")
        with self.m.facts.transaction() as db:
            db.execute("INSERT INTO batch_reviews(id,day,automatic,status) "
                       "VALUES('pending','2031-03-04',1,'running')")
        with patch.object(batch_review.host, "_ledger", return_value=ledger):
            with self.m.facts._connection(write=False) as db:
                self.assertTrue(batch_review.due(db, self.m._cfg, datetime(2031, 4, 14, 12),
                                                 manager=self.m))
            ledger.start(call.attempt_id)
            self.assertIsNone(await self.tick(41))
            ledger.unknown(call.attempt_id, "timeout", 1)
            self.assertIsNone(await self.tick(42))
        self.send.assert_not_awaited()

    async def test_failed_send_requires_manual_review(self):
        self.send.side_effect = SendError("timeout")
        self.assertEqual((await self.tick(0))["status"], "failed")
        self.send.side_effect = self.respond
        for day in (1, 7, 30):
            self.assertIsNone(await self.tick(day))
        self.send.assert_awaited_once()
        self.assertEqual((await self.preview())["status"], "preview")
        self.assertEqual((await self.tick(31))["status"], "empty")
        self.assertEqual(self.send.await_count, 2)
