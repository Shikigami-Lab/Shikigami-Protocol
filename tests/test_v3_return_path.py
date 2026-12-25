"""Offline, disposable profile. The migration host alone moves the pointer."""
import json
import sqlite3
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from src.memory.conversation_store import ConversationStore
from src.memory.day_store import DaySummaryStore
from src.memory.engine import EngineRegistry
from src.memory.extraction_batches import message_hash
from src.memory.reflection_history import ReflectionHistory
from src.memory.extraction_review import recover_sources
from src.memory.memory_manager import MemoryManager
from src.memory.long_term_store import LongTermFact, LongTermStore
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import return_path as route
from src.memory.v3.store import V3Store, save_facts
from src.memory.v3.turns import TurnLedger


class ReturnTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / "profiles" / "unit"
        self.chat = ConversationStore(str(self.root))
        self.addCleanup(self.chat.close)
        self.chat.append("user", "ceramic tile")
        registry = EngineRegistry(self.root, "unit", legacy_v2=True)
        self.old = registry.ensure()
        self.legacy = LongTermStore(str(self.root))
        self.key = self.legacy.add("square tile").id
        self.original = self.root / "long_term_facts.json"
        self.app = NS(state=NS(memory_snapshot_root=base / "copies", memory_snapshot_key=b"s"*32))
        self.m = NS(_storage_root=str(self.root), _profile_id="unit", _cfg={},
                    engine_registry=registry, engine_version=self.old, facts=self.legacy)
        self.args = self.app, NS(profile_id="unit"), self.m
        self.target = self.root / "memory_legacy" / ("b"*32)

    def enter(self, *, imported=False):
        self.before = self.original.read_bytes()
        result = route.capture(*self.args, "a"*32)
        self.assertTrue(result["ready"], result)
        registry = self.m.engine_registry
        self.m.engine_version = registry.activate(self.old, "v3", "a"*32)
        self.m.facts = V3Store(registry, self.m.engine_version)
        if not imported:
            with self.m.facts.transaction() as db:
                save_facts(db, self.legacy.get_all())

    def test_correct_and_append_without_overwriting_original(self):
        self.enter()
        self.m.facts.update(self.key, content="hexagonal tile")
        self.chat.append("user", "glaze")
        card = self.root / "profile.json"
        card.write_bytes(b'{"style":"matte"}')
        plan = route.preview(*self.args)
        self.assertTrue(plan["ready"], plan)
        self.assertEqual(plan["engine"], "v2")
        self.assertEqual(plan, route.preview(*self.args))
        self.assertFalse(self.target.exists())
        self.assertNotIn("tile", str(plan))
        result = route.stage(*self.args, "b"*32, plan)
        self.assertTrue(result["ready"], result)
        self.assertEqual(plan["digest"], result["digest"])
        store = LongTermStore(str(self.target))
        self.assertEqual(store.get_by_id(self.key).content, "hexagonal tile")
        self.assertTrue(store.get_by_id(self.key).curation_protected)
        self.assertEqual(store.source_cursors()["single"], 0)
        self.assertEqual(self.original.read_bytes(), self.before)
        self.assertEqual(card.read_bytes(), b'{"style":"matte"}')
        self.assertEqual(len(self.chat.memory_messages_after(0, 10)), 2)
        self.assertEqual(self.m.engine_registry.inspect(), self.m.engine_version)

    def test_stale_messages_and_tampered_baseline(self):
        self.enter()
        plan = route.preview(*self.args)
        self.chat.append("user", "kiln")
        self.assertFalse(route.stage(*self.args, "b"*32, plan)["ready"])
        self.assertFalse(self.target.exists())
        for path in self.app.state.memory_snapshot_root.rglob("*"):
            if path.is_file():
                path.write_bytes(path.read_bytes() + b"x")
        self.assertFalse(route.preview(*self.args)["ready"])

    def test_no_record_and_manual_deletion(self):
        self.enter()
        self.m.facts.delete(self.key)
        SourcePolicy(self.root, self.old.profile_instance).restrict("single", 1, "no_record")
        plan = route.preview(*self.args)
        self.assertTrue(plan["ready"], plan)
        self.assertGreater(plan["counts"]["excluded"], 0)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"])
        self.assertEqual(LongTermStore(str(self.target)).get_all(), [])
        self.assertEqual(self.original.read_bytes(), self.before)

    def test_changed_original_and_unknown_receipt_block(self):
        self.enter()
        with self.m.facts.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS entry_receipts(message_key,start_char,end_char,payload_hash,receipt)")
            db.execute("INSERT INTO entry_receipts VALUES('x',0,1,'y',NULL)")
        self.assertFalse(route.preview(*self.args)["ready"])
        with self.m.facts.transaction() as db:
            db.execute("DELETE FROM entry_receipts")
        self.assertTrue(route.preview(*self.args)["ready"])
        self.legacy.update(self.key, content="hand edited")
        self.assertFalse(route.preview(*self.args)["ready"])
        self.assertFalse(self.target.exists())

    def test_real_restart_early_edit_new_group_and_correction(self):
        from src.memory.v3 import importer
        self.chat.append("user", "unchanged")
        rev, _, facts = self.legacy.extraction_snapshot()
        self.assertTrue(self.legacy.apply_extraction(rev, facts, {"single": 2}))
        self.m._cfg.update(enabled=True)
        self.assertTrue(importer.stage(*self.args, "a"*32)["ready"])
        self.enter(imported=True)
        self.m.facts.update(self.key, content="round tile")
        messages = self.chat.get_all()
        messages[0].content = "edited tile"
        self.chat.save_all(messages)
        self.chat.append("user", "new tile")
        folder = self.root.parents[1] / "groups" / "geometry"
        group = ConversationStore(str(folder))
        self.addCleanup(group.close)
        (folder / "group_config.json").write_text(json.dumps({"participants": [{"profile_id":"unit"}]}))
        ledger = TurnLedger(group)
        turn = ledger.accept("group:geometry", [self.old.profile_instance], "g1", {})
        group.append("user", "new shape", turn=turn)
        turn.finish("completed")
        plan = route.preview(*self.args)
        self.assertTrue(plan["ready"], plan)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"])
        self.m.engine_registry.activate(self.m.engine_version, "v2", "b"*32)
        manager = MemoryManager("unit", str(self.root), dict(enabled=True, vector_enabled=False))
        self.addCleanup(manager.shutdown)
        _, cursors, facts, state, _ = manager.facts.curation_progress_snapshot()
        self.assertEqual(facts[0].content, "round tile")
        self.assertTrue(facts[0].curation_protected)
        self.assertEqual(cursors, {"single": 2, "group:geometry": 0})
        proposal, = state["extraction"]["pending"].values()
        self.assertEqual(proposal["operations"], [])
        row, = recover_sources(proposal, {"single": self.chat}, {})
        self.assertEqual(row["content"], "edited tile")
        self.assertEqual([r["content"] for r in self.chat.memory_messages_after(cursors["single"], 5)], ["new tile"])
        self.assertEqual(self.original.read_bytes(), self.before)

    def test_changed_card_after_preview_and_missing_chat_proof(self):
        self.enter()
        plan = route.preview(*self.args)
        card = self.root.with_suffix(".json")
        card.write_bytes(b'{"profile_id":"unit"}')
        self.assertFalse(route.stage(*self.args, "b"*32, plan)["ready"])
        self.assertFalse(self.target.exists())
        with self.chat._conn as db:
            db.execute("DELETE FROM messages")
        self.assertFalse(route.preview(*self.args)["ready"])

    def test_manual_cognition_cannot_silently_disappear(self):
        self.enter()
        with self.m.facts.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS v3_cognition(action TEXT)")
            db.execute("INSERT INTO v3_cognition(action) VALUES('manual')")
        plan = route.preview(*self.args)
        self.assertEqual((plan["warnings"], plan["blockers"]), (["cognition_left_behind"], []))
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"])

    def test_rules_cannot_be_removed_under_a_later_version(self):
        policy = SourcePolicy(self.root, self.old.profile_instance)
        policy.restrict("single", 1, "no_record")
        policy.restrict("single", 2, "deny_model")
        self.enter()
        with policy._write() as db:
            db.execute("DELETE FROM rules WHERE mid=1")
        self.assertFalse(route.preview(*self.args)["ready"])

    def test_reflection_restriction_needs_a_legacy_reader(self):
        self.m._cfg["reflection_history_enabled"] = True
        ReflectionHistory(self.root).append("rough edge", 1)
        self.enter()
        SourcePolicy(self.root, self.old.profile_instance).restrict("reflection", 1, "no_record")
        self.assertFalse(route.preview(*self.args)["ready"])

    def test_no_record_revokes_evidence_and_partial_cursor_survives(self):
        self.chat.append("user", "first|second")
        rev, _, facts = self.legacy.extraction_snapshot()
        row = self.chat.get_memory_source_message(1)
        facts[0].source, facts[0].is_manual = "auto", False
        facts[0].evidence = [dict(source="single", id=1, timestamp=row["timestamp"],
                                  role="user", content_hash=message_hash(row["content"]))]
        off = {"single": dict(id=2, offset=6, content_hash=message_hash("first|second"))}
        self.assertTrue(self.legacy.apply_curation_progress(rev, facts, {"single": 1}, off, {}))
        self.enter()
        self.assertEqual(route.preview(*self.args)["counts"]["facts"], 1)
        SourcePolicy(self.root, self.old.profile_instance).restrict("single", 1, "no_record")
        plan = route.preview(*self.args)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"], plan)
        data = json.loads((self.target / "long_term_facts.json").read_bytes())
        self.assertEqual(data["facts"], [])
        self.assertEqual(data["source_offsets"], off)
        self.assertEqual(self.chat.count_all(), 2)
        self.assertEqual([r["id"] for r in self.chat.memory_messages_after(0, 5)], [2])

    def test_mandates_scoped_unchanged_and_version_bound(self):
        folder = self.root.parents[1] / "data" / "agent" / "workspaces"
        folder.mkdir(parents=True)
        path = folder / "versions.sqlite3"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        with db:
            db.execute("CREATE TABLE commitments(id,profile,instance,status,version,file_id,epoch)")
            db.executemany("INSERT INTO commitments VALUES(?, 'unit', ?, 'active',1,'x',1)",
                           [("one", self.old.profile_instance), ("two", "other")])
        self.app.state.memory_commitments = NS(store=NS(root=folder))
        self.enter()
        report = route.preview(*self.args)
        self.assertEqual(report["counts"]["commitments"], 1)
        with db:
            db.execute("UPDATE commitments SET version=2")
        self.assertFalse(route.stage(*self.args, "b"*32, report)["ready"])
        before = path.read_bytes()
        self.assertTrue(route.stage(*self.args, "b"*32, route.preview(*self.args))["ready"])
        self.assertEqual(before, path.read_bytes())

    def inherit(self, **fields):
        from src.memory.v3 import importer
        row = LongTermFact("porcelain", id="glaze", source="auto", is_manual=False, **fields).to_dict()
        data = dict(facts=[row, dict(row, id="removed", archived=True, archive_reason="source_changed"),
                           dict(row, id="expired", expires_at=1), dict(row, id="missing", evidence=[{}])],
                    source_cursors={"single": 1})
        self.original.write_text(json.dumps(data))
        self.m._cfg["enabled"] = True
        staged = importer.stage(*self.args, "a"*32)
        self.assertEqual(staged["counts"]["inherited"], 1)
        self.enter(imported=True)
        return row

    def test_live_inheritance_survives_return_without_fake_provenance(self):
        row = self.inherit(curation_protected=True, pinned=True)
        self.chat.append("user", "second sample")
        plan = route.preview(*self.args)
        self.assertTrue(plan["ready"], plan)
        self.assertEqual(plan["counts"]["inherited"], 1)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"])
        self.assertEqual([f.to_dict() for f in LongTermStore(str(self.target)).get_all()], [row])
        self.assertEqual(self.original.read_bytes(), self.before)

    def test_inheritance_revoked_after_preview_never_falls_back_to_original(self):
        self.inherit()
        plan = route.preview(*self.args)
        self.assertEqual(plan["counts"]["facts"], 1)
        SourcePolicy(self.root, self.old.profile_instance).restrict("single", 1, "no_record")
        self.assertFalse(route.stage(*self.args, "b"*32, plan)["ready"])
        fresh = route.preview(*self.args)
        self.assertEqual(fresh["counts"]["inherited"], 0)
        self.assertTrue(route.stage(*self.args, "b"*32, fresh)["ready"])
        self.assertEqual(LongTermStore(str(self.target)).get_all(), [])

    def test_wrong_generation_or_unverified_manual_rewrite_is_not_inherited(self):
        self.inherit()
        with self.m.facts.transaction() as db:
            db.execute("UPDATE v3_legacy_inheritance SET generation=?", ("c"*32,))
        self.assertEqual(route.preview(*self.args)["counts"]["facts"], 0)
        with self.m.facts.transaction() as db:
            db.execute("UPDATE v3_legacy_inheritance SET generation=?", ("a"*32,))
        self.assertTrue(self.m.facts.update("glaze", content="unglazed"))
        self.assertFalse(route.preview(*self.args)["ready"])

    def test_revocation_during_copy_never_seals_target(self):
        self.inherit()
        plan = route.preview(*self.args)
        write = route._write_new

        def revoke_after_write(path, data):
            write(path, data)
            if path.name == "long_term_facts.json":
                SourcePolicy(self.root, self.old.profile_instance).restrict("single", 1, "no_record")

        with patch.object(route, "_write_new", side_effect=revoke_after_write):
            self.assertFalse(route.stage(*self.args, "b"*32, plan)["ready"])
        self.assertFalse((self.target / ".legacy-instance").exists())
        self.assertEqual(self.m.engine_registry.inspect(), self.m.engine_version)

    def test_disabled_visibility_cannot_empty_active_inheritance(self):
        self.inherit()
        self.m._cfg["enabled"] = False
        self.assertFalse(route.preview(*self.args)["ready"])

    def diary_trial(self):
        from src.memory.v3 import importer
        diary = DaySummaryStore(self.root)
        for day in ("2092-01-01", "2092-01-02", "2092-01-03"):
            diary.add_summary(day, "Shape " + day, 3, experience_ids=[self.key])
        self.m._cfg["enabled"] = True
        self.assertTrue(importer.stage(*self.args, "a"*32)["ready"])
        self.enter(imported=True)
        return diary, DaySummaryStore(self.m.facts.path.parent)

    def test_old_diary_real_manager_round_trip(self):
        diary, _ = self.diary_trial()
        before = diary.get_all()
        plan = route.preview(*self.args)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"])
        self.m.engine_registry.activate(self.m.engine_version, "v2", "b"*32)
        manager = MemoryManager("unit", str(self.root), dict(enabled=True, vector_enabled=False))
        self.addCleanup(manager.shutdown)
        self.assertEqual(manager.day_store.get_all(), before)
        self.assertEqual(diary.get_all(), before)

    def test_old_diary_invalidation_and_deletion_survive_return(self):
        diary, trial = self.diary_trial()
        stale = route.preview(*self.args)
        trial.invalidate(["2092-01-01"])
        trial.delete("2092-01-02")
        self.assertFalse(route.stage(*self.args, "b"*32, stale)["ready"])
        plan = route.preview(*self.args)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"])
        self.assertEqual(DaySummaryStore(self.target).get_all(include_stale=True), diary.get_all()[2:])

    def test_withdrawal_suppresses_unattributed_diary_even_if_copy_remains(self):
        _, trial = self.diary_trial()
        policy = SourcePolicy(self.root, self.old.profile_instance)
        with patch.object(policy, "_withdraw"):
            policy.restrict("single", 1, "deny_model")
        self.assertEqual(len(trial.get_all()), 3)
        plan = route.preview(*self.args)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"])
        self.assertEqual(DaySummaryStore(self.target).get_all(include_stale=True), [])

    def test_changed_original_diary_blocks_return(self):
        diary, _ = self.diary_trial()
        diary.add_summary("2092-01-01", "user revision")
        self.assertFalse(route.preview(*self.args)["ready"])

    def archive_trial(self):
        from src.memory.v3 import importer
        def row(key, reason="", **kw):
            return LongTermFact(key, id=key, source="auto", is_manual=False,
                                archived=True, archive_reason=reason, **kw).to_dict()
        sample = self.chat.get_memory_source_message(1)
        ref = dict(source="single", id=1, role="user", timestamp=sample["timestamp"],
                   content_hash=message_hash(sample["content"]))
        rows = [row("plain"), row("batch", "consolidated"), row("joined", "merged", merged_into="live"),
                row("cold", "cold_memory"), row("prior", "forgotten"), row("indexed", "low_value"),
                row("cited", "low_value", evidence=[ref]),
                dict(row("vector"), archived=False), dict(row("live"), archived=False),
                row("revoked", "source_changed"), row("invalid", "low_value", evidence=[{}]),
                row("damaged", "low_value", versions=[dict(source_changed=True)])]
        self.original.write_text(json.dumps(dict(facts=rows, source_cursors={"single": 1})))
        log = [dict(rollback_data=dict(consolidation=dict(vectors_removed=["vector", "indexed"]))),
               dict(rolled_back=True, rollback_data=dict(consolidation=dict(vectors_removed=["cold"])))]
        (self.root / "memory_changelog.json").write_text(json.dumps(log))
        self.m._cfg["enabled"] = True
        self.assertTrue(importer.stage(*self.args, "a"*32)["ready"])
        self.enter(imported=True)

    def test_archive_and_removed_vector_round_trip_without_activation(self):
        self.archive_trial()
        plan = route.preview(*self.args)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"], plan)
        store = LongTermStore(str(self.target))
        self.assertEqual({f.id: f.archive_reason for f in store.get_all() if f.archived},
                         dict(plain="", batch="consolidated", joined="merged", cold="cold_memory",
                              prior="forgotten", indexed="forgotten", cited="low_value", vector="forgotten"))
        self.assertEqual([f.id for f in store.get_active()], ["live"])
        self.assertEqual(store.get_by_id("joined").merged_into, "live")
        self.assertEqual(plan["counts"]["archived"], 8)
        self.assertEqual(plan["counts"]["forgotten"], 3)
        self.assertEqual(self.original.read_bytes(), self.before)

    def test_archive_withdrawal_never_restores_from_old_copy(self):
        self.archive_trial()
        SourcePolicy(self.root, self.old.profile_instance).restrict("single", 1, "no_record")
        plan = route.preview(*self.args)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"], plan)
        self.assertEqual(LongTermStore(str(self.target)).get_all(), [])

    def test_unproven_reactivation_of_old_archive_blocks_return(self):
        self.archive_trial()
        with self.m.facts.transaction() as db:
            from src.memory.v3.store import load_facts
            facts = load_facts(db)
            f = next(f for f in facts if f.id == "cited")
            f.archived, f.archive_reason = False, ""
            save_facts(db, facts)
        self.assertFalse(route.preview(*self.args)["ready"])

    def test_compensated_return_checks_generation_epoch_not_current_fence(self):
        self.inherit()
        reg = self.m.engine_registry
        active = self.m.engine_version
        old = reg.activate(active, "v2", "legacy")
        self.m.engine_version = reg.activate(old, "v3", active.generation, restoring_epoch=active.epoch)
        self.m.facts = V3Store(reg, self.m.engine_version)
        plan = route.preview(*self.args)
        self.assertTrue(plan["ready"], plan)
        self.assertEqual(plan["counts"]["inherited"], 1)
        self.assertEqual(plan["version"]["epoch"], active.epoch + 2)
        with patch.object(reg, "generation_epoch", return_value=active.epoch + 1):
            from src.memory.engine import StaleEngine
            with self.assertRaises(StaleEngine):
                route.preview(*self.args)

    def test_trial_source_changed_overrides_plain_archive(self):
        self.archive_trial()
        from src.memory.v3.store import load_facts
        with self.m.facts.transaction() as db:
            facts = load_facts(db)
            next(f for f in facts if f.id == "plain").archive_reason = "source_changed"
            save_facts(db, facts)
        plan = route.preview(*self.args)
        self.assertTrue(route.stage(*self.args, "b"*32, plan)["ready"], plan)
        self.assertIsNone(LongTermStore(str(self.target)).get_by_id("plain"))
