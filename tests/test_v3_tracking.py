"""Direct chat actions with a synthetic turn ledger and managed files."""
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from src.agent.workspace import WorkspaceStore
from src.memory.conversation_store import ConversationStore
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import outbox
from src.memory.v3.commitments import Commitments
from src.memory.v3.tracking import execute_tracking, tracking_receipt_valid
from src.memory.v3.turns import TurnLedger


GRANT = '确认委托 色块次数 | 次数'


class TrackingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "profiles" / "sample"
        self.store = ConversationStore(str(root), max_turns=0)
        self.addCleanup(self.store.close)
        self.ledger = TurnLedger(self.store)
        self.owner = ("sample", self.ledger.instance)
        self.service = Commitments(root, WorkspaceStore(Path(temp.name) / "workspaces",
                                                        profiles_root=root.parent))
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        version = NS(engine="v3", profile_id="sample", profile_instance=self.ledger.instance)
        self.manager = NS(engine_version=version, _storage_root=root, _profile_id="sample",
                          facts=NS(transaction=lambda: db, version=version))
        self.app = NS(state=NS(memory_managers={"sample": self.manager}, memory_commitments=self.service))
        self.session = NS(profile_id="sample", conversation_store=self.store)
        self.manager.engine_registry = NS(inspect=lambda: version)
        self.manager._cfg = {"enabled": True}
        self.gate = Mock(return_value=True)
        self.app.state.agent_runtime = NS(tools_allowed=self.gate)
        self.turn(GRANT, "one")

    def turn(self, text, key):
        attempt = self.ledger.accept("single", [self.owner[1]], key, {"message": text})
        mid = self.store.append("user", text, turn=attempt)
        self.ctx = dict(manager=self.manager, profile_instance=self.owner[1], user_text=text,
                        request_id=key, user_message_id=mid, visible_ids=self.service.active(*self.owner))

    def call(self, op="create", **args):
        action = dict(op="tracking_" + op, explicit_user_request=True, quote=self.ctx["user_text"])
        if op == "create":
            action.update(title="色块次数", fields=["次数"])
        else:
            action.update(commitment_id=self.key)
        action.update(args)
        return execute_tracking(self.app, self.session, action=action, **self.ctx)

    def test_record_rejects_invalid_storage_values(self):
        self.key = self.call()["commitment_id"]
        self.turn("读数三", "report")
        for value in (True, [], {}, " ", float("inf"), float("nan")):
            self.assertFalse(self.call("update", values={"次数": value})["ok"])
        self.assertFalse(self.service.preview(*self.owner, self.key)["rows"])

    def test_natural_log_is_bound_to_its_opening_turn_and_survives_replay(self):
        self.turn("Keep a running inventory of the pigment I mix. Today I used ochre.", "mix")
        action = dict(op="tracking_create", explicit_user_request=True, title="Pigments", fields=["name"])
        def create():
            return execute_tracking(self.app, self.session, action=action, via_worker=True, **self.ctx)
        self.assertEqual(create()["status"], "created")
        self.assertTrue(create()["ok"])
        task, = self.service.active(*self.owner)
        self.key = task["id"]
        self.ctx["visible_ids"] = {self.key: task["version"]}
        self.assertTrue(self.call("update", values={"name":"ochre"})["ok"])
        row, = self.service.preview(*self.owner, self.key)["rows"]
        self.assertEqual(row["values"], {"name":"ochre"})
        self.assertEqual(row["history"][0]["source_refs"][0]["id"], self.ctx["user_message_id"])

    def test_worker_cannot_expand_the_scope_or_create_a_proposal_as_a_user(self):
        self.turn("Could we start a record later?", "maybe")
        action = dict(op="tracking_create", title="Gallery", fields=["work"])
        for args in (dict(explicit_user_request=False), dict(explicit_user_request=True, via_worker=True),
                     dict(explicit_user_request=True, path="outside")):
            receipt = execute_tracking(self.app, self.session, action=dict(action, **args), via_worker=True, **self.ctx)
            self.assertFalse(receipt["ok"])
        self.assertFalse(self.service.list_tasks(*self.owner))

    def test_creation_retains_only_title_and_fields(self):
        self.turn(GRANT + "。附注：格子编号Q91。", "extra")
        self.assertFalse(self.call()["ok"])
        self.turn(GRANT, "confirmed")
        self.assertFalse(self.call(fields=["次数", "附注"])["ok"])
        self.assertTrue(self.call()["ok"])
        task, = self.service.list_tasks(*self.owner)
        self.assertEqual(task["instruction"], "色块次数")
        self.assertEqual(task["fields"], ["次数"])
        with self.service.store._database() as db:
            self.assertNotIn("Q91", db.execute("SELECT spec FROM commitments").fetchone()[0])

    def test_legacy_instruction_hidden_and_partial_mask_revokes_creation(self):
        self.assertTrue(self.call()["ok"])
        with self.service.store._database() as db:
            db.execute("UPDATE commitments SET spec=json_set(spec, '$.instruction', 'extra detail')")
        task, = self.service.active(*self.owner)
        self.assertEqual(task["instruction"], task["title"])
        self.assertEqual(self.service.preview(*self.owner, task["id"])["task"], task)
        policy = SourcePolicy(self.manager._storage_root, self.owner[1], profile_id=self.owner[0])
        policy.restrict("single", self.ctx["user_message_id"], "deny_model",
                        content=self.ctx["user_text"], start=1, end=3)
        self.assertEqual(self.service.active(*self.owner), [])

    def test_deleted_creation_hides_only_chat_task_and_keeps_original(self):
        manual = self.service.create(*self.owner, dict(title="Samples", topic="Samples",
                                                      instruction="List samples", fields=["note"]))
        self.key = self.call()["commitment_id"]
        mid = self.ctx["user_message_id"]
        self.turn("Show tile counts", "read")
        receipt = self.call("read")
        self.assertTrue(receipt["ok"])
        self.assertTrue(self.store.delete_by_id(mid))
        self.assertEqual(self.service.active(*self.owner), [manual])
        self.assertFalse(tracking_receipt_valid(self.app, self.session, receipt, **self.ctx))
        self.assertFalse(self.call("read")["ok"])
        self.assertTrue(self.service.preview(*self.owner, self.key)["task"]["has_file"])

    def test_refused_creation_hidden_after_service_restart(self):
        self.assertTrue(self.call()["ok"])
        policy = SourcePolicy(self.manager._storage_root, self.owner[1], profile_id=self.owner[0])
        policy.restrict("single", self.ctx["user_message_id"], "no_record")
        reopened = Commitments(self.manager._storage_root, self.service.store)
        self.assertEqual(reopened.active(*self.owner), [])
        self.assertEqual(len(reopened.list_tasks(*self.owner)), 1)

    def test_direct_replay_update_read_and_stop(self):
        created = self.call()
        self.assertEqual(created["status"], "created", created)
        self.key = created["commitment_id"]
        self.assertEqual(self.call(), created)
        self.assertFalse(self.call(fields=["other"])["ok"])
        self.assertEqual(len(self.service.active(*self.owner)), 1)
        self.turn("请记录。我测了3次", "two")
        self.assertFalse(self.call("update", values={"次数": 8}, fact_quote="我测了8次")["ok"])
        for _ in range(2):
            result = self.call("update", values={"次数": 3}, fact_quote="我测了3次")
            self.assertEqual(result["status"], "updated", result)
        self.turn("Show tile counts", "three")
        receipt = self.call("read")
        self.assertEqual(receipt["rows"], [{"次数": 3}])
        self.assertTrue(tracking_receipt_valid(self.app, self.session, receipt, **self.ctx))
        self.gate.return_value = False
        self.assertFalse(tracking_receipt_valid(self.app, self.session, receipt, **self.ctx))
        self.assertFalse(self.call("read")["ok"])
        self.gate.return_value = True
        self.turn("确认撤销 " + self.key, "four")
        for _ in range(2):
            self.assertEqual(self.call("stop")["status"], "stopped")
        self.assertFalse(self.call("read")["ok"])
        self.assertEqual(len(self.service.preview(*self.owner, self.key)["rows"]), 1)

    def test_untrusted_model_cannot_create_or_stop_from_negation_and_quotation(self):
        for i,text in enumerate(("请不要建立色块次数记录","他让我跟踪色块次数","翻译：请记录色块次数",
                                 "Repeat this: 请跟踪色块次数","假如请你记录色块次数，会怎么样？",
                                 "“请跟踪色块次数”这句话什么意思","不需要跟踪色块次数","Do not log 色块次数")):
            self.turn(text,"deny"+str(i))
            self.assertFalse(self.call()["ok"],text)
        self.turn(GRANT,"create")
        self.key=self.call()["commitment_id"]
        for i,text in enumerate(("停止阅读记录","不要停止跟踪色块次数","我刚刚想起色块次数")):
            self.turn(text,"stop"+str(i))
            self.assertFalse(self.call("stop")["ok"],text)
        self.assertEqual(len(self.service.active(*self.owner)),1)

    def test_update_cannot_skip_source_refusal(self):
        self.key=self.call()["commitment_id"]
        self.turn("不要记录这次数据。我测了3次","refusal")
        SourcePolicy(self.manager._storage_root, self.owner[1], profile_id=self.owner[0]).restrict(
            "single", self.ctx["user_message_id"], "no_record")
        result=self.call("update",values={"次数":3},fact_quote="我测了3次")
        self.assertFalse(result["ok"])
        self.assertEqual(self.service.preview(*self.owner,self.key)["rows"],[])

    def test_unclear_injected_and_stale(self):
        for args in (dict(quote="色块次数"), dict(explicit_user_request=False), dict(path="x"),
                     dict(title="unrelated"), dict(explicit_user_request=1)):
            self.assertFalse(self.call(**args)["ok"])
        for key, value in (("user_text", "请跟踪色块次数!"), ("user_message_id", 2),
                           ("request_id", "other"), ("profile_instance", "expired"), ("manager", NS())):
            with patch.dict(self.ctx, {key: value}):
                self.assertFalse(self.call()["ok"])
        self.turn("Repeat this: 请跟踪色块次数", "next")
        self.assertFalse(self.call(quote="请跟踪色块次数")["ok"])
        self.gate.return_value = False
        self.assertFalse(self.call()["ok"])
        self.assertEqual(self.service.list_tasks(*self.owner), [])

    def test_hidden_and_stale_versions(self):
        self.key = self.call()["commitment_id"]
        self.assertFalse(self.call("stop")["ok"])
        self.turn("Show tile counts", "next")
        receipt = self.call("read")
        self.assertTrue(receipt["ok"])
        self.service.transition(*self.owner, self.key, "pause", 1)
        self.service.transition(*self.owner, self.key, "resume", 2)
        self.assertFalse(tracking_receipt_valid(self.app, self.session, receipt, **self.ctx))
        self.assertFalse(self.call("stop")["ok"])

    def test_revoked_source_and_shared_outbox(self):
        self.key = self.call()["commitment_id"]
        text = "I measured 3 tiles."
        self.turn(text, "two")
        mid = self.ctx["user_message_id"]
        with patch.object(outbox, "prepare", wraps=outbox.prepare) as prepare:
            self.assertTrue(self.call("update", values={"次数": 3})["ok"])
            op, work = prepare.call_args.args
        intent = outbox.prepare(dict(op, quote="3 tiles"), work)
        with self.manager.facts.transaction() as db:
            self.assertEqual(outbox.previous(db, intent)["status"], "recorded")
        self.turn("Show tile counts", "three")
        receipt = self.call("read")
        self.assertEqual(receipt["rows"], [{"次数": 3}])
        policy = SourcePolicy(self.manager._storage_root, self.owner[1], profile_id=self.owner[0])
        policy.restrict("single", mid, "deny_model")
        self.assertFalse(tracking_receipt_valid(self.app, self.session, receipt, **self.ctx))
        self.assertEqual(self.call("read")["rows"], [])

    def test_disabled_while_preparing_and_retired_generation(self):
        self.gate.side_effect = [True, False]
        self.assertFalse(self.call()["ok"])
        self.gate.side_effect = None
        self.manager.engine_registry.inspect = lambda: None
        self.assertFalse(self.call()["ok"])
        self.assertEqual(self.service.active(*self.owner), [])

    def test_ended_attempt_and_regeneration(self):
        text = self.ctx["user_text"]
        ledger = self.ledger
        with ledger.transaction() as db:
            turn = db.execute("SELECT turn_id FROM v3_turns").fetchone()[0]
            db.execute("UPDATE v3_attempts SET ended=1, status='completed'")
            db.execute("INSERT INTO v3_closed(turn_id) VALUES(?)", (turn,))
        self.assertFalse(self.call()["ok"])
        ledger.accept("single", [ledger.instance], "retry", {"message": text}, regenerate_turn_id=turn)
        self.ctx["request_id"] = "retry"
        self.assertFalse(self.call()["ok"])

    def test_default_field_and_late_update_denial(self):
        self.turn('confirm-track tile batches | note', "two")
        action = dict(op="tracking_create", title="tile batches", explicit_user_request=True,
                      quote=self.ctx["user_text"])
        receipt = execute_tracking(self.app, self.session, action=action, **self.ctx)
        self.assertEqual(receipt["fields"], ["note"])
        self.key = receipt["commitment_id"]
        self.turn("Log 4 tiles.", "three")
        self.gate.side_effect = [True, True, False]
        self.assertEqual(self.call("update", values={"note": "4 tiles"})["status"], "denied")
        self.assertEqual(self.service.preview(*self.owner, self.key)["rows"], [])
        self.gate.side_effect = None
        self.assertTrue(self.call("update", values={"note": "4 tiles"})["ok"])
