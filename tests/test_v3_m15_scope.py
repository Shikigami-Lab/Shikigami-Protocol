"""Synthetic grant and report boundaries, exercised through both host paths."""
import unittest

import test_v3_chat_tracking as route
import test_v3_entry_delivery as jobs
import test_v3_tracking as chat


DISPUTED = (
    ("Sam: 3 cards.", "3 cards"),
    ("Avery: 3 sheets.", "3 sheets"),
    ("我本人原定做3次", "3次"),
    ("我本人只想做3次", "3次"),
    ("本人拟打印3份", "3份"),
    ("我自己预定加工3件", "3件"),
    ("I intend to print 3 cards.", "3 cards"),
)


class GrantScope(unittest.TestCase):
    setUp = chat.TrackingTests.setUp
    turn = chat.TrackingTests.turn
    call = chat.TrackingTests.call

    def test_conditional_grants_never_create(self):
        for i, (text, title) in enumerate((
            ("请跟踪色块次数。未经确认不得创建。", "色块次数"),
            ("请跟踪色块次数。先不执行，等我确认。", "色块次数"),
            ("Please track prints. Wait for my approval before creating it.", "prints"),
            ("请跟踪色块次数。等确认", "色块次数。等确认"),
            ("请跟踪色块次数，等确认", "色块次数，等确认"),
        )):
            with self.subTest(text=text):
                self.turn(text, str(i))
                self.assertEqual(self.call(title=title, explicit_user_request=False)["status"], "ask")
        self.assertEqual(self.service.list_tasks(*self.owner), [])

    def test_router_declined_update_never_writes(self):
        self.key = self.call()["commitment_id"]
        for i, (text, quote) in enumerate(DISPUTED):
            with self.subTest(text=text):
                self.turn(text, str(i))
                result = self.call("update", explicit_user_request=False, values={"次数": 3}, fact_quote=quote)
                self.assertEqual(result["status"], "ask")
        self.assertEqual(self.service.preview(*self.owner, self.key)["rows"], [])

    def test_read_receipt_before_and_after_revocation(self):
        self.key = self.call()["commitment_id"]
        self.turn("我本人测了3次", "report")
        self.assertTrue(self.call("update", values={"次数": 3})["ok"])
        self.turn("查看色块次数", "inspect")
        receipt = self.call("read")
        self.assertEqual(receipt, dict(ok=True, status="read", commitment_id=self.key,
                                       rows=[{"次数": 3}], truncated=False))
        self.assertTrue(chat.tracking_receipt_valid(self.app, self.session, receipt, **self.ctx))
        self.service.transition(*self.owner, self.key, "revoke", 1)
        self.assertFalse(chat.tracking_receipt_valid(self.app, self.session, receipt, **self.ctx))
        self.assertFalse(self.call("read")["ok"])


class RoutedGrant(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = route.TrackingChat.asyncSetUp
    send = route.TrackingChat.send

    async def test_profile_action_respects_deferred_and_explicit_requests(self):
        service = self.app.state.memory_commitments
        owner = ("lab", self.m.engine_version.profile_instance)
        for key, text, approved, status in (
            ("deferred", "请跟踪版画数量。先不执行，等我确认。", False, "ask"),
            ("direct", "今后版画印了多少请帮我记一记。", True, "created"),
        ):
            action = dict(op="tracking_create", title="版画数量", fields=["数量"],
                          quote=text, explicit_user_request=approved)
            _, calls = await self.send(text, action, key)
            self.assertEqual(len(calls), 2)
            self.assertIn('"status": "' + status + '"', str(calls[1]))
            self.assertEqual(len(service.list_tasks(*owner)), int(status == "created"))


class ScheduledScope(unittest.IsolatedAsyncioTestCase):
    setUp = jobs.DeliveryTests.setUp
    write = jobs.DeliveryTests.write
    execute = jobs.DeliveryTests.execute

    async def test_declined_source_blocks_even_a_matching_quote(self):
        for i, (text, quote) in enumerate(DISPUTED):
            with self.subTest(text=text):
                self.row.update(denied=True, id=i+1, content=text, content_hash=jobs.message_hash(text))
                self.work["key"] = str(i)
                result = await self.execute(dict(jobs.RECORD, quote=quote, values={"code": 3}))
                self.assertTrue(result["unresolved"])
        self.service.apply.assert_not_called()
