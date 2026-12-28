"""Offline synthetic checks for standing logs."""
import unittest

from unittest.mock import patch

import test_v3_entry_delivery as delivery
import test_v3_tracking as chat
import test_v3_host_delivery as background
from src.memory.v3 import host


class Direct(unittest.TestCase):
    setUp = chat.TrackingTests.setUp
    turn = chat.TrackingTests.turn
    call = chat.TrackingTests.call

    def test_normalized_count_requires_real_source_quote(self):
        self.key = self.call()["commitment_id"]
        self.turn("Tirage · une douzaine", "batch")
        self.assertFalse(self.call("update", values={"次数": 12}, fact_quote="12")["ok"])
        self.assertTrue(self.call("update", values={"次数": 12}, fact_quote="une douzaine")["ok"])
        row, = self.service.preview(*self.owner, self.key)["rows"]
        self.assertEqual(row["values"], {"次数": 12})
        ref, = row["history"][0]["source_refs"]
        self.assertEqual(self.ctx["user_text"][ref["start_char"]:ref["end_char"]], "une douzaine")

    def test_companion_and_new_predicate(self):
        self.key = self.call()["commitment_id"]
        self.turn("我和朋友一起压印了3枚", "print")
        self.assertTrue(self.call("update", values={"次数": 3})["ok"])

    def test_model_can_choose_visible_grant_without_repeating_title(self):
        self.key = self.call()["commitment_id"]
        other = self.service.create(*self.owner, dict(title="模具", topic="制作", instruction="记录", fields=["次数"]))
        self.turn("我测了3次", "implicit")
        self.ctx["visible_ids"] = {self.key: 1}
        with patch.dict(self.ctx, {"visible_ids": {}}):
            self.assertFalse(self.call("read")["ok"])
            self.assertFalse(self.call("update", values={"次数": 3})["ok"])
        self.assertTrue(self.call("update", values={"次数": 3})["ok"])
        self.assertFalse(self.service.preview(*self.owner, other["id"])["rows"])
        self.assertEqual(self.service.preview(*self.owner, self.key)["rows"][0]["values"], {"次数": 3})

    def test_unusual_report_and_correction_without_fixed_phrases(self):
        self.key = self.call()["commitment_id"]
        self.turn("Bilan du tirage · 3", "report")
        self.assertTrue(self.call("update", values={"次数": 3})["ok"])
        row, = self.service.preview(*self.owner, self.key)["rows"]
        self.turn("Rectification du tirage · 2", "revision")
        self.assertTrue(self.call("update", values={"次数": 2}, entry_id=row["entry_id"],
                                  expected_version=row["version"])["ok"])
        revised, = self.service.preview(*self.owner, self.key)["rows"]
        self.assertEqual(revised["values"], {"次数": 2})

    def test_no_grant_for_unconfirmed_intent(self):
        for i, text in enumerate(("色块次数", "色块次数怎么样？", "跟踪色块次数。算了。", "请记录色块次数",
                                  "请跟踪色块次数和其他事情", "请跟踪色块次数。请再跟踪别的。")):
            self.turn(text, str(i))
            self.assertFalse(self.call(explicit_user_request=False)["ok"], text)

    def test_refused_or_ambiguous_stop(self):
        self.key = self.call()["commitment_id"]
        for i, text in enumerate(("别 停止跟踪色块次数", "停止跟踪色块次数，再想想", "色块次数",
                                  "请翻译：确认撤销 " + self.key, "确认撤销 " + self.key + "？")):
            self.turn(text, "stop" + str(i))
            self.assertFalse(self.call("stop", explicit_user_request=False)["ok"])
        self.turn("确认撤销 " + self.key, "final")
        self.assertTrue(self.call("stop")["ok"])

    def test_catalog_confirmation_survives_shortlist(self):
        from src.agent.chat_routing import tracking_catalog
        tasks = [dict(id=f"{i:032x}", version=1, title="重复标题", fields=["值"]) for i in range(9)]
        visible = tracking_catalog(tasks)
        self.assertEqual(visible, tasks)

    def test_named_read_then_creation_source_removed(self):
        other = self.service.create(*self.owner, dict(title="材料", topic="制作", instruction="记录", fields=["名称"]))
        self.key = self.call()["commitment_id"]
        mid = self.ctx["user_message_id"]
        self.turn("查看色块次数", "named")
        receipt = self.call("read")
        self.assertTrue(receipt["ok"])
        self.assertTrue(self.store.delete_by_id(mid))
        self.assertFalse(chat.tracking_receipt_valid(self.app, self.session, receipt, **self.ctx))
        self.assertEqual(self.service.active(*self.owner), [other])
        self.assertTrue(self.service.preview(*self.owner, self.key)["task"]["has_file"])

    def test_stop_id(self):
        self.key = self.call()["commitment_id"]
        other = self.service.create(*self.owner, dict(title="色块次数", topic="制作", instruction="记录", fields=["次数"]))
        self.turn("停止跟踪色块次数", "ambiguous")
        self.assertFalse(self.call("stop",commitment_id="unknown")["ok"])
        self.turn("停止我指定的那份记录", "stop")
        self.assertEqual("stopped", self.call("stop")["status"])
        self.assertEqual(self.service.active(*self.owner), [other])


class ScheduledDelivery(unittest.IsolatedAsyncioTestCase):
    setUp = delivery.DeliveryTests.setUp
    write = delivery.DeliveryTests.write
    execute = delivery.DeliveryTests.execute

    async def test_one_page_is_not_a_single_target_grant(self):
        self.work["window"] = 1
        self.service.active.return_value = [delivery.TASK, dict(delivery.TASK, id="other")]
        result = await self.execute(delivery.RECORD)
        self.assertEqual(result["reason"], "stale_entry")
        self.service.apply.assert_not_called()

    async def test_background_cannot_use_a_foreign_speaker(self):
        text = "昨晚组员装订了3册"
        self.row.update(foreign_speaker=True, content=text, content_hash=delivery.message_hash(text))
        result = await self.execute(dict(delivery.RECORD, quote="3册", values={"code": 3}))
        self.assertTrue(result["unresolved"])
        self.service.apply.assert_not_called()


class ObservationStory(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = background.HostDelivery.asyncSetUp
    turn = background.HostDelivery.turn

    async def test_observations(self):
        import json
        import time
        from types import SimpleNamespace
        import httpx

        self.budget = background.BudgetLedger(self.home/"budget.db",background.Limits(global_calls=4),strict=False)
        clock = self.enterContext(patch("src.memory.conversation_store.time"))
        clock.time.return_value = time.time() + 1
        self.app.state.agent_runtime = SimpleNamespace(tools_allowed=lambda _: True)
        self.m._cfg["v3_force_turns"] = 5
        service = self.app.state.memory_commitments
        owner = "lab", self.turns.instance
        store = self.s.conversation_store

        def direct(text, op, **fields):
            request = "request-" + op
            attempt = self.turns.accept("single", [self.turns.instance], request, {"message": text})
            mid = store.append("user", text, turn=attempt)
            action = dict(op="tracking_" + op, quote=text, explicit_user_request=True, **fields)
            receipt = chat.execute_tracking(self.app, self.s, action=action, manager=self.m,
                profile_instance=self.turns.instance, user_text=text, request_id=request,
                user_message_id=mid, visible_ids=service.active(*owner))
            self.assertTrue(receipt["ok"], receipt)
            store.append("assistant", "OK", turn=attempt, speaker="lab", final_status="completed")
            return receipt

        title = "木星观测日志"
        key = direct('确认委托 木星观测日志 | 倍率 | 次数', "create", title=title, fields=["倍率", "次数"])["commitment_id"]
        initial = "今天 80 倍，看了三次"
        correction = "昨晚只有两次，第三次是准备工作"
        later = "今天又看了四次"
        observed = []

        def model(request):
            body = json.loads(json.loads(request.content)["messages"][-1]["content"])
            task, = body["mandates"]
            users = {row["content"]: ref for ref, row in body["rows"].items() if row["role"] == "user"}
            observed.append(list(users))
            order = dict(commitment_id=task["id"], version=task["version"])
            if correction in users and not task["entry_page"]:
                reply = dict(operations=[], reads=[dict(name="entry_page", query=key+":1")])
                return httpx.Response(200,json={"usage":{"prompt_tokens":400,"completion_tokens":20,
                    "total_tokens":420},"choices":[{"message":{"content":json.dumps(reply)}}]})
            if correction in users:
                previous, = task["recent_entries"]
                order.update(op="record", evidence=[users[correction]], quote=correction,
                             values={"次数": "两次"}, entry_id=previous["entry_id"],
                             expected_version=previous["version"])
            elif later in users:
                order.update(op="record", evidence=[users[later]], quote=later, values={"次数": "四次"})
            elif initial in users:
                order.update(op="record", evidence=[users[initial]], quote=initial,
                             values={"倍率": 80, "次数": "三次"})
            else:
                order.update(op="skip_tracking", reason="insufficient_evidence")
            return httpx.Response(200, json={"usage": {"prompt_tokens": 400, "completion_tokens": 20,
                "total_tokens": 420}, "choices": [{"message": {"content": json.dumps({"operations": [order]})}}]})

        async def process(reason):
            return await host.process(self.app, self.s, reason=reason, ledger=self.budget,
                                      transport=httpx.MockTransport(model))

        def rows():
            return service.preview(*owner, key)["rows"]

        for text in ("今晚继续观测木星", "先找找星图", "云还没散", initial):
            self.turn(text)
        self.assertEqual(rows(), [])
        result = await process("auto")
        self.assertEqual(result["status"], "completed", (result, observed))
        self.assertTrue(rows(), (result, observed))
        first, = rows()
        self.assertEqual(first["values"], {"倍率": 80, "次数": "三次"})
        self.assertEqual((await process("reflection"))["status"], "idle")
        clock.time.return_value += 86400
        self.turn(correction)
        result = await process("reflection")
        self.assertEqual(result["status"], "completed", (result, observed))
        current, = rows()
        self.assertEqual(first["entry_id"], current["entry_id"])
        self.assertEqual(current["values"], {"倍率": 80, "次数": "两次"})
        clock.time.return_value += 14 * 86400
        self.turn(later)
        self.assertEqual((await process("reflection"))["status"], "completed")
        clock.time.return_value += 15 * 86400
        report = direct("木星观测日志近一个月趋势如何？", "read", commitment_id=key)
        # The production chat receipt supplies ordered values, not a generated
        # trend, timestamps or quotes. Check provenance separately as owner.
        self.assertEqual(report, dict(ok=True, status="read", commitment_id=key,
            rows=[{"倍率": 80, "次数": "两次"}, {"次数": "四次"}], truncated=False))
        sources = {row["id"]: row["content"] for row in store.get_page_with_id(30)}
        refs = [event["source_refs"][0] for event in current["history"]]
        quotes = [sources[ref["id"]][ref["start_char"]:ref["end_char"]] for ref in refs]
        self.assertEqual(quotes, [initial, correction])
        grant = service._load(owner, key)[1]
        before = service.policy.export(*owner, grant.file_id)
        stop = direct("确认撤销 " + key, "stop", commitment_id=key)
        self.turn("我又看了五次")
        self.assertFalse(host.get_mandates(self.app, self.s))
        with self.assertRaises(PermissionError):
            service.policy.read(grant)
        self.assertEqual(service.policy.export(*owner, grant.file_id), before)
        async def after_stop(page, context):
            self.assertFalse(page["mandates"])
            return {"operations": []}

        stopped = await host.process(self.app, self.s, reason="reflection", decide=after_stop)
        self.assertEqual(stopped["status"], "completed", stopped)
        self.assertEqual(rows()[0], current)
        self.assertEqual(service.policy.export(*owner, grant.file_id), before)
        self.assertEqual(stop["status"], "stopped")
