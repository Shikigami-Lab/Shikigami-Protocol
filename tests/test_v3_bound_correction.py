"""Synthetic direct tracking regressions."""
import unittest
import test_v3_tracking as chat


class BoundCorrection(unittest.TestCase):
    setUp = chat.TrackingTests.setUp
    turn = chat.TrackingTests.turn
    call = chat.TrackingTests.call

    def rows(self):
        return self.service.preview(*self.owner, self.key)["rows"]

    def test_partial_turn_cannot_hide_trailing_attribution(self):
        self.key = self.call()["commitment_id"]
        for i, text in enumerate(("今天3次由学员完成", "今天3次都是教练完成的", "今天3次归另一组")):
            self.turn(text, str(i))
            self.assertFalse(self.call("update", values={"次数": 3}, quote="今天3次", fact_quote="3次")["ok"])
        self.assertEqual(self.rows(), [])

    def test_bound_patch_only(self):
        self.key = self.call()["commitment_id"]
        self.turn("今天3次", "first")
        self.assertTrue(self.call("update", values={"次数": 3})["ok"])
        self.turn("查看色块次数", "read")
        target, = self.call("read", include_targets=True)["targets"]
        self.assertEqual(target, dict(entry_id=self.rows()[0]["entry_id"], expected_version=1))
        self.turn("上一笔请按2次入账，之前报多了。", "patch")
        for bad in (dict(expected_version=1), dict(entry_id=target["entry_id"]), dict(target, expected_version=2),
                    dict(target, entry_id="unknown")):
            self.assertFalse(self.call("update", values={"次数": 2}, **bad)["ok"])
        self.assertTrue(self.call("update", values={"次数": 2}, **target)["ok"])
        self.turn("改为1次", "stale")
        self.assertFalse(self.call("update", values={"次数": 1}, **target)["ok"])
        target["expected_version"] = 2
        for i, text in enumerate(("不要改为1次", "改为1次由组长完成", "今天1次")):
            self.turn(text, "deny" + str(i))
            self.assertFalse(self.call("update", values={"次数": 1}, explicit_user_request=False, **target)["ok"])
        row, = self.rows()
        self.assertEqual((row["version"], row["values"]), (2, {"次数": 2}))
        self.assertEqual(row["history"][0]["values"], {"次数": 3})

    def test_multiple_rows_require_a_bound_target_and_revision(self):
        self.key = self.call()["commitment_id"]
        for count in (3, 4):
            self.turn(f"今天{count}次", str(count))
            self.assertTrue(self.call("update", values={"次数": count})["ok"])
        self.turn("改为2次", "ambiguous")
        targets = self.call("read", include_targets=True)["targets"]
        self.assertEqual(len(targets), 2)
        self.assertFalse(self.call("update", values={"次数": 2}, explicit_user_request=False,
                                   **targets[0])["ok"])
        self.assertEqual([row["version"] for row in self.rows()], [1, 1])
        self.turn("第二条改为2次", "selected")
        target = self.call("read", include_targets=True)["targets"][1]
        self.assertFalse(self.call("update", values={"次数": 2}, expected_version=1)["ok"])
        self.assertFalse(self.call("update", values={"次数": 2}, entry_id=target["entry_id"],
                                   expected_version=target["expected_version"] + 1)["ok"])
        self.assertEqual([row["version"] for row in self.rows()], [1, 1])
        self.assertTrue(self.call("update", values={"次数": 2}, **target)["ok"])
        self.assertEqual([(r["version"], r["values"]["次数"]) for r in self.rows()], [(1, 3), (2, 2)])
