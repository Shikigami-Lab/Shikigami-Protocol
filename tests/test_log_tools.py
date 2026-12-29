"""Ordinary run-bound log tools and durable user-visible records."""
from unittest import TestCase
from src.memory.v3.tracking import ChatLogTools
import test_v3_tracking as fixtures


class LogTools(TestCase):
    setUp = fixtures.TrackingTests.setUp
    turn = fixtures.TrackingTests.turn

    def tools(self, text, request, grants=None):
        self.turn(text, request)
        self.ctx["visible_ids"] = self.service.active(*self.owner, include_paused=True)
        return ChatLogTools(self.app, self.session, self.ctx, grants)

    def test_ordinary_task_cannot_gain_recording_rights(self):
        for i, text in enumerate(("Do not keep a log.", "Translate 'start a log'.", "Would a log help?")):
            worker = self.tools(text, f"task-{i}")
            self.assertNotIn("tracking_create", worker.names)
            self.assertNotIn("tracking_resume", worker.names)
            self.assertFalse(worker("tracking_create", dict(title="Firing", fields=["count"]))["ok"])
        self.assertFalse(self.service.list_tasks(*self.owner))

    def test_native_tools_do_not_promote_false_consent_to_true(self):
        tools = self.tools("Do not keep a log.", "decline")
        args = dict(title="Trials", fields=["count"], explicit_user_request=False)
        self.assertFalse(tools("tracking_create", args)["ok"])
        self.assertFalse(self.service.list_tasks(*self.owner))

    def test_two_logs_and_correction_in_longer_history(self):
        tools = self.tools("Track workshop batches and exhibition stock separately.", "open",
                           {"create": ["Batches", "Stock"]})
        self.assertFalse(tools("tracking_create", dict(title="Other", fields=["amount"]))["ok"])
        for title in ("Batches", "Stock"):
            args = dict(title=title, fields=["amount"])
            first = tools("tracking_create", args)
            self.assertEqual(first["visible_entries"], 0)
            self.assertEqual(first, tools("tracking_create", args))
        self.assertEqual(len(self.service.active(*self.owner)), 2)
        self.assertTrue(tools.valid())
        key = dict(commitment_id=first["commitment_id"])
        for n in (15, 26, 34):
            tool = self.tools(f"Add {n} new pieces", str(n))
            self.assertTrue(tool("tracking_update", dict(key, values={"amount":n}))["ok"])
        edit = self.tools("The first entry should be 16, the second 25.", "edit")
        targets = edit("tracking_read", dict(key, include_targets=True))["targets"]
        target = targets[1]
        self.assertTrue(edit("tracking_update", dict(key, **target, values={"amount":25}))["ok"])
        self.assertTrue(edit("tracking_update", dict(key, **targets[0], values={"amount":16}))["ok"])
        self.assertTrue(edit.valid())
        again = self.tools("Try changing it again", "check")
        self.assertFalse(again("tracking_update", dict(key, **target, values={"amount":24}))["ok"])
        self.assertEqual([r["amount"] for r in again("tracking_read", key)["rows"]], [16,25,34])

    def test_distinct_appends_in_one_turn_reuse_their_own_receipts(self):
        setup = self.tools("Keep a list of tiles", "tiles", {"create": ["Tiles"]})
        key = setup("tracking_create", dict(title="Tiles", fields=["color", "area"]))["commitment_id"]
        add = self.tools("White 4, blue 6", "inventory")
        for values in (dict(color="white", area=4), dict(color="blue", area=6), dict(area=4, color="white")):
            self.assertTrue(add("tracking_update", dict(commitment_id=key, values=values))["ok"])
        edit = self.tools("Change the second area to 7", "resize")
        args = dict(commitment_id=key)
        first, second = edit("tracking_read", dict(args, include_targets=True))["targets"]
        self.assertNotEqual(first["entry_id"], second["entry_id"])
        self.assertTrue(edit("tracking_update", dict(args, **second, values={"area": 7}))["ok"])
        self.assertEqual([r["area"] for r in edit("tracking_read", args)["rows"]], [4, 7])

    def test_pause_resume_stop_and_revocation(self):
        create = self.tools("Follow our firing trials.", "start", {"create": ["Kiln"]})
        key = dict(commitment_id=create("tracking_create", dict(title="Kiln", fields=["load"]))["commitment_id"])
        for op, expected in (("pause", "paused"), ("resume", "resumed"), ("stop", "stopped")):
            if op == "resume":
                denied = self.tools("Show the paused journal.", "view")
                self.assertFalse(denied("tracking_resume", key)["ok"])
            tool = self.tools("Please " + op + " the kiln journal.", op,
                              {"resume": [key["commitment_id"]]} if op == "resume" else None)
            tool("tracking_list", {})
            self.assertEqual(tool("tracking_" + op, key)["status"], expected)
            self.assertTrue(tool.valid())
            self.assertEqual(bool(self.service.active(*self.owner)), op=="resume")
        self.assertEqual(self.service.list_tasks(*self.owner)[0]["status"], "revoked")
        self.assertFalse(create.valid())
