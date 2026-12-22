"""Synthetic, generation-local tests for explicit reversal of committed changes."""
from contextlib import closing
import json
import sqlite3
import unittest

from src.memory.engine import EngineVersion
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import fact_action_revision as revision
from src.memory.v3 import operations, runner, store, topics, undo, visibility


class Scope(list):
    """Independent authorization for command citations and earlier versions."""
    def __init__(self, facts, denied=()):
        super().__init__(f for f in facts if not f.merged_into and f.archive_reason != "forgotten")
        self.denied = denied

    def verify(self, evidence):
        return {key for key, refs in evidence.items() if all(e["id"] not in self.denied for e in refs)}


class UndoTests(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row
        self.db.execute("BEGIN")
        store._init(self.db, EngineVersion("fixture", "a"*32, "v3", "b"*32, 1))
        for module in (operations, topics, runner):
            module.init(self.db)
        self.rows = {}
        for mid, text in enumerate(("Blue glaze", "Amber glaze", "Both samples", "Add evidence"), 1):
            self.rows[str(mid)] = dict(source="single", id=mid, role="user", timestamp=1700000000.,
                                       content=text, reference=f"single:{mid}", content_hash=message_hash(text))

    def facts(self):
        return store.load_facts(self.db)

    def write(self, op, n, fact=None, *, job_id=None, **fields):
        text = self.rows[str(n)]["content"]
        command = dict(op=op, evidence=[str(n)], quote=text, **fields)
        if fact:
            command.update(id=fact.id, expected_revision=revision(fact))
        if op == "add":
            command.update(content=text, topic="Kiln")
        options = {"job_id": job_id} if job_id else {}
        receipt, = operations.apply(self.db, [command], self.rows, allow_forget=True, **options)
        self.assertEqual(receipt["status"], "applied", receipt)
        return receipt

    def undo(self, receipt, denied=()):
        return operations.undo(self.db, receipt["change_id"], allowed=Scope(self.facts(), denied))

    def job(self, *receipts, pending=None):
        results = [dict(r, operation_id=str(i)) for i, r in enumerate(receipts)]
        self.db.execute("""INSERT OR REPLACE INTO runner_jobs(page,binding,status,checkpoint,pending)
                           VALUES('batch','scope','completed',?,?)""", (json.dumps(dict(results=results)), pending))

    def test_add_removes_membership_but_keeps_replay_evidence(self):
        r = self.write("add", 1)
        self.assertEqual(self.undo(r), [r["id"]])
        self.assertFalse(self.facts())
        self.assertFalse(topics.for_fact(self.db, r["id"]))
        self.assertTrue(self.db.execute("SELECT evidence FROM v3_changes").fetchone())
        with self.assertRaisesRegex(operations.Blocked, "already_undone"):
            self.undo(r)
        op = dict(op="add", evidence=["1"], quote="Blue glaze", content="Blue glaze", topic="Kiln")
        self.assertEqual(operations.apply(self.db, [op], self.rows)[0]["reason"], "replay")
        self.assertFalse(self.facts())

    def test_correction_requires_old_evidence_and_restores_topic_and_versions(self):
        self.write("add", 1)
        original, = self.facts()
        r = self.write("update", 2, original, content="Amber glaze", topic="Tiles")
        with self.assertRaisesRegex(operations.Blocked, "source_denied"):
            self.undo(r, {1})
        with self.assertRaises(operations.Blocked):
            operations.undo(self.db, r["change_id"], allowed=self.facts())
        self.assertEqual(self.facts()[0].content, "Amber glaze")
        self.undo(r)
        restored, = self.facts()
        self.assertEqual(restored.content, original.content)
        self.assertEqual(restored.evidence, original.evidence)
        self.assertEqual(restored.versions[-1]["content"], "Amber glaze")
        self.assertEqual(topics.for_fact(self.db, original.id), ["Kiln"])
        self.assertTrue(restored.curation_protected)

    def test_revalidated_withdrawal_is_final(self):
        self.write("add", 1)
        r = self.write("update", 2, self.facts()[0], content="Amber glaze", topic="Kiln", related_topics=[])
        operations.revalidate_source(self.db, self.rows["1"], None)
        self.assertTrue(self.facts()[0].versions[-1]["source_changed"])
        with self.assertRaises(operations.Blocked):
            self.undo(r)
        self.assertEqual(self.facts()[0].content, "Amber glaze")

    def test_reinforce_and_character_retention(self):
        for n, op, fields in [(1, "reinforce", {}), (2, "update", {"retention_reason": "Rare finish"})]:
            self.write("add", n)
            f = self.facts()[-1]
            r = self.write(op, 3, f, **fields)
            self.assertGreater(len(self.facts()[-1].evidence), 1)
            self.undo(r)
            restored = self.facts()[-1]
            self.assertEqual(restored.evidence, f.evidence)
            self.assertFalse(restored.retention_reason)

    def test_link_preserves_prior_edge_and_checks_both_endpoints(self):
        self.db.execute("CREATE TEMP TABLE projection_changed(id INTEGER PRIMARY KEY)")
        self.write("add", 1)
        self.write("add", 2)
        a, b = self.facts()
        pair = dict(target_id=b.id, target_revision=revision(b))
        first = self.write("link", 3, a, **pair)
        before = topics.edges(self.db, a.id)[0]
        second = self.write("link", 4, a, **pair)
        with self.assertRaises(operations.Blocked):
            self.undo(first)
        with self.assertRaisesRegex(operations.Blocked, "source_denied"):
            self.undo(second, {4})
        self.undo(second)
        edge, = topics.edges(self.db, a.id)
        self.assertEqual(edge["evidence"], before["evidence"])
        self.assertGreater(edge["version"], before["version"])
        self.assertEqual(self.facts(), [a, b])
        self.assertTrue(self.db.execute("SELECT id FROM projection_changed").fetchone())

    def test_merge_requires_all_citations_and_restores_both(self):
        self.write("add", 1)
        self.write("add", 2)
        a, b = self.facts()
        r = self.write("merge", 3, a, target_id=b.id, target_revision=revision(b), content="Two glazes")
        with self.assertRaisesRegex(operations.Blocked, "source_denied"):
            self.undo(r, {1})
        self.undo(r)
        self.assertEqual([f.content for f in self.facts()], [a.content, b.content])
        self.assertTrue(all(f.is_active() and not f.merged_into for f in self.facts()))

    def test_consolidation_checks_command_source_then_retires_digest(self):
        for n in (1, 2):
            self.write("add", n, kind="experience")
        versions = {f.id: revision(f) for f in self.facts()}
        r = self.write("consolidate", 3, member_ids=list(versions), member_revisions=versions, content="Pair")
        with self.assertRaisesRegex(operations.Blocked, "source_denied"):
            self.undo(r, {3})
        self.assertTrue(topics.directory(self.db)[0]["summary"])
        self.undo(r)
        self.assertTrue(all(f.is_active() for f in self.facts()))
        self.assertFalse(topics.directory(self.db)[0]["summary"])

    def test_job_chain_reverse_commit_order_read_only_preview(self):
        self.write("add", 1)
        before, = self.facts()
        a = self.write("update", 2, before, content="Amber glaze", job_id="batch")
        b = self.write("reinforce", 3, self.facts()[0], job_id="batch")
        self.job(b, a)
        writes = self.db.total_changes
        plan = undo.preview_job(self.db, "batch", allowed=Scope(self.facts()))
        self.assertTrue(plan["can_apply"], plan)
        self.assertEqual([r["id"] for r in plan["changes"]], [b["change_id"], a["change_id"]])
        self.assertEqual(writes, self.db.total_changes)
        self.assertEqual(undo.undo_job(self.db, "batch", allowed=Scope(self.facts())), [before.id])
        self.assertEqual(self.facts()[0].content, before.content)
        self.assertEqual(self.facts()[0].evidence, before.evidence)

    def test_job_rejects_foreign_receipt_pending_delivery_and_later_user_edit(self):
        a = self.write("add", 1, job_id="batch")
        b = self.write("add", 2, job_id="batch")
        for results, pending in [([a], None), ([a, b], '{"deliveries":{"x":{}}}'),
                                 ([a, b, dict(op="record", status="applied")], None)]:
            self.job(*results, pending=pending)
            with self.assertRaises(operations.Blocked):
                undo.undo_job(self.db, "batch", allowed=Scope(self.facts()))
            self.assertEqual(len(self.facts()), 2)
        self.job(a, b)
        current = self.facts()
        current[0].pinned = True
        store.save_facts(self.db, current)
        with self.assertRaises(operations.Blocked):
            undo.undo_job(self.db, "batch", allowed=Scope(self.facts()))
        self.assertEqual(self.facts(), current)
        self.assertTrue(undo.preview(self.db, b["change_id"], allowed=Scope(current))["can_undo"])

    def test_invalid_proof_and_missing_owner_are_conflicts(self):
        r = self.write("add", 1, job_id="batch")
        self.assertFalse(undo.preview(self.db, r["change_id"], allowed=Scope(self.facts()))["can_undo"])
        self.job(r)
        self.db.execute("UPDATE v3_undo SET proof='{'")
        with self.assertRaisesRegex(operations.Blocked, "incomplete_receipt"):
            self.undo(r)
        self.assertEqual(len(self.facts()), 1)

    def test_no_change_portrait_does_not_block_undo(self):
        from src.memory.v3 import cognition
        cognition.init(self.db)
        r = self.write("add", 1, job_id="batch")
        self.job(r)
        self.db.execute("""UPDATE runner_jobs SET checkpoint=json_set(
            checkpoint,'$.cognition_completed',json_array('portrait'),
            '$.cognition_results',json_object('portrait','unchanged'))""")
        self.assertEqual(self.undo(r), [r["id"]])

    def test_specialist_effect_is_not_a_facts_only_job(self):
        r = self.write("add", 1, job_id="batch")
        self.job(r)
        self.db.execute("""UPDATE runner_jobs SET checkpoint=json_set(
            checkpoint,'$.cognition_completed',json_array('portrait'))""")
        with self.assertRaisesRegex(operations.Blocked, "external_effect"):
            self.undo(r)

    def test_user_topic_redirect_after_correction_blocks_restore(self):
        self.write("add", 1)
        r = self.write("update", 2, self.facts()[0], content="Amber glaze", topic="Tiles")
        labels = dict(self.db.execute("SELECT name,id FROM topic"))
        topics.merge(self.db, labels["Kiln"], labels["Tiles"])
        with self.assertRaisesRegex(operations.Blocked, "stale_revision"):
            self.undo(r)

    def test_undo_is_atomic_on_write_error_and_requires_transaction(self):
        r = self.write("add", 1)
        self.db.commit()
        with self.assertRaises(RuntimeError):
            self.undo(r)
        self.db.execute("BEGIN")
        self.db.execute("""CREATE TEMP TRIGGER fail_undo BEFORE UPDATE ON v3_undo
                           BEGIN SELECT RAISE(ABORT,'simulated'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.undo(r)
        self.assertEqual(self.facts()[0].id, r["id"])
        self.assertEqual(topics.for_fact(self.db, r["id"]), ["Kiln"])
        self.db.execute("DROP TRIGGER fail_undo")
        self.undo(r)
        self.db.rollback()
        self.assertEqual(self.facts()[0].id, r["id"])

    def test_group_withdrawal_and_new_link(self):
        a = self.write("add", 1, job_id="batch")
        b = self.write("add", 2, job_id="batch")
        one, two = self.facts()
        link = self.write("link", 3, one, target_id=two.id, target_revision=revision(two), job_id="batch")
        self.job(a, b, link)
        with self.assertRaises(operations.Blocked):
            self.undo(a)
        with self.assertRaisesRegex(operations.Blocked, "source_denied"):
            undo.undo_job(self.db, "batch", allowed=Scope(self.facts(), {1}))
        self.assertTrue(topics.edges(self.db, one.id))
        undo.undo_job(self.db, "batch", allowed=Scope(self.facts()))
        self.assertFalse(topics.edges(self.db, one.id))
        self.assertFalse(self.facts())

    def test_forget_requires_explicit_recovery(self):
        self.write("add", 1)
        r = self.write("forget", 2, self.facts()[0])
        with self.assertRaisesRegex(operations.Blocked, "source_denied"):
            operations.undo(self.db, r["change_id"], allowed=self.facts())

    def manager(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from src.memory.conversation_store import ConversationStore
        from src.memory.engine import EngineRegistry

        root = Path(self.enterContext(TemporaryDirectory())) / "profiles" / "unit"
        chat = ConversationStore(root)
        self.addCleanup(chat.close)
        registry = EngineRegistry(root, "unit")
        version = registry.activate(registry.ensure(), "v3", "c"*32)
        facts = store.V3Store(registry, version)
        manager = SimpleNamespace(engine_version=version, facts=facts, _cfg={}, _storage_root=root,
                                  _profile_id="unit")
        for row in self.rows.values():
            mid = chat.append("user", row["content"])
            self.assertEqual(mid, row["id"])
            row["timestamp"] = chat.get_memory_source_message(mid)["timestamp"]
        return manager, registry

    def test_actual_projection_with_unprocessed_withdrawal_after_preview(self):
        from unittest.mock import patch
        from src.memory.source_policy import SourcePolicy
        manager, registry = self.manager()
        facts = manager.facts
        with facts.transaction() as self.db:
            self.write("add", 1)
            r = self.write("update", 2, self.facts()[0], content="Amber glaze", topic="Kiln", related_topics=[])
        allowed = visibility.authorized(manager, history=True)
        with facts._connection(write=False) as db:
            self.assertTrue(undo.preview(db, r["change_id"], allowed=allowed)["can_undo"])
        policy = SourcePolicy(registry.root, manager.engine_version.profile_instance)
        with patch.object(policy, "_withdraw"):
            policy.restrict("single", 1, "no_record")
        fresh = visibility.authorized(manager, history=True)
        self.assertEqual([f.content for f in fresh], ["Amber glaze"])
        with facts.transaction() as db, self.assertRaisesRegex(operations.Blocked, "source_denied"):
            operations.undo(db, r["change_id"], allowed=fresh)
        self.assertEqual(facts.get_all()[0].content, "Amber glaze")

    def test_checkpoint_target_mismatch_rejects_single_and_whole_job(self):
        r = self.write("add", 1, job_id="batch")
        self.job(dict(r, changed_ids=["wrong"]))
        self.assertFalse(undo.preview_job(self.db, "batch", allowed=Scope(self.facts()))["can_apply"])
        with self.assertRaisesRegex(operations.Blocked, "incomplete_receipt"):
            self.undo(r)

    def test_changed_digest_coverage_preserves_both_members(self):
        for n in (1, 2):
            self.write("add", n, kind="experience")
        versions = {f.id: revision(f) for f in self.facts()}
        r = self.write("consolidate", 3, member_ids=list(versions), member_revisions=versions, content="Pair")
        self.db.execute("DELETE FROM topic_coverage WHERE fact_id=?", (next(iter(versions)),))
        with self.assertRaisesRegex(operations.Blocked, "stale_revision"):
            self.undo(r)
        self.assertTrue(all(f.archived for f in self.facts()))

    def test_real_runner_ownership_fresh_projection_and_reopen(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        manager, registry = self.manager()
        facts = manager.facts
        row = self.rows["1"]
        work = dict(key="batch", rows={"1": row}, mandates=[])
        cmd = dict(op="add", evidence=["1"], quote=row["content"], content=row["content"])
        decide = AsyncMock(return_value=dict(operations=[cmd]))
        with patch("src.memory.v3.scheduler.ack", return_value=True):
            result = asyncio.run(runner.run(manager, work, decide=decide, read=None, validate=lambda: True))
        self.assertEqual(result["status"], "completed", result)
        applied, = result["results"]
        self.assertNotEqual(applied["change_id"], applied["operation_id"])
        with facts.transaction() as db:
            allowed = visibility.authorized(manager, history=True)
            self.assertEqual(undo.undo_job(db, "batch", allowed=allowed), applied["changed_ids"])
        self.assertEqual(store.V3Store(registry, manager.engine_version).get_all(), [])
