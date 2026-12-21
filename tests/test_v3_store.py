import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.memory.engine import EngineRegistry, StaleEngine
from src.memory.long_term_store import LongTermFact, fact_action_revision
from src.memory.v3.api_guard import fact_write
from src.memory.v3.store import V3Store, load_facts, save_facts


class StoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.registry = EngineRegistry(self.root, "fixture")
        self.legacy = self.registry.ensure()
        self.version = self.registry.activate(self.legacy, "v3", "a" * 32)
        self.path = self.root / "memory_v3" / self.version.generation / "memory.sqlite3"

    def open(self):
        return V3Store(self.registry, self.version)

    def test_manual_api_and_restore_across_restart_without_legacy_import(self):
        legacy = self.root / "long_term_facts.json"
        original = b'{"facts":[{"id":"old","content":"legacy"}]}'
        legacy.write_bytes(original)
        store = self.open()
        self.assertTrue(self.path.is_file())
        self.assertEqual(store.get_all(), [])
        manager = SimpleNamespace(engine_registry=self.registry, engine_version=self.version,
                                  fact_index=None)
        with fact_write(manager):
            fact = store.add("blue tile")
            token = fact_action_revision(fact)
            self.assertTrue(store.update(fact.id, expected_revision=token, content="green tile"))
        reopened = self.open()
        self.assertFalse(reopened.update(fact.id, expected_revision=token, content="red tile"))
        changed = reopened.get_by_id(fact.id)
        self.assertEqual(changed.versions[0]["content"], "blue tile")
        self.assertTrue(reopened.restore_version(fact.id, 0, fact_action_revision(changed)))
        self.assertEqual(store.get_by_id(fact.id).record_version, 3)
        self.assertEqual(store.get_by_id(fact.id).content, "blue tile")
        self.assertEqual(legacy.read_bytes(), original)

    def test_batch_rollback_cache_and_stale_snapshot(self):
        store = self.open()
        revision, cursors, facts = store.extraction_snapshot()
        with self.assertRaisesRegex(RuntimeError, "interrupt"):
            with store.transaction() as db:
                self.assertIs(db.row_factory, sqlite3.Row)
                save_facts(db, [LongTermFact("tile")])
                self.assertEqual(load_facts(db)[0].content, "tile")
                raise RuntimeError("interrupt")
        self.assertEqual(self.open().extraction_snapshot(), (revision, cursors, facts))
        with self.open().transaction() as db:
            save_facts(db, [LongTermFact("tile")])
        self.assertFalse(store.apply_extraction(revision, facts, cursors))
        self.assertEqual(store.get_active()[0].content, "tile")

    def test_switch_rejects_old_handle_and_keeps_generations_separate(self):
        store = self.open()
        store.add("tile")
        first = self.version
        self.version = self.registry.activate(first, "v3", "b" * 32)
        self.assertEqual(self.open().count(), 0)
        with self.assertRaises(StaleEngine):
            store.add("late")
        with self.assertRaises(StaleEngine):
            store.clear_all()
        self.assertFalse((self.root / ".memory-generation").exists())
        self.version = self.registry.activate(self.version, "v3", first.generation)
        with self.assertRaises(StaleEngine):
            with store.transaction():
                self.fail("old epoch admitted")
        self.assertEqual([fact.content for fact in self.open().get_all()], ["tile"])

    def test_snapshot_token_cannot_cross_epoch_even_with_matching_row_counts(self):
        store = self.open()
        store.add("tile")
        revision, cursors, facts = store.extraction_snapshot()
        self.version = self.registry.activate(self.version, "v3", "b" * 32)
        other = self.open()
        other.add("square")
        self.assertFalse(other.apply_extraction(revision, facts, cursors))
        self.assertEqual(other.get_all()[0].content, "square")
        self.version = self.registry.activate(self.version, "v3", "a" * 32)
        self.assertFalse(self.open().apply_extraction(revision, [], cursors))

    def test_control_switch_cannot_commit_during_write(self):
        store = self.open()
        contender = EngineRegistry(self.root, "fixture")
        connect = contender._connect

        def no_wait(mode):
            db = connect(mode)
            db.execute("PRAGMA busy_timeout=0")
            return db

        with store.transaction() as db:
            save_facts(db, [LongTermFact("tile")])
            with patch.object(contender, "_connect", no_wait), self.assertRaisesRegex(
                    sqlite3.OperationalError, "locked"):
                contender.activate(self.version, "classic", "legacy")
        self.assertEqual(self.registry.inspect(), self.version)
        self.assertEqual(self.open().count(), 1)

    def test_progress_and_manual_removal_survive_reopen(self):
        store = self.open()
        revision, _, _, _, _ = store.curation_progress_snapshot()
        facts = [LongTermFact("tile", evidence=[dict(source="single", id=5, timestamp=100.)]),
                 LongTermFact("square", archived=True)]
        offsets = {"single": dict(id=6, offset=2, content_hash="hash")}
        state = {"latest": {"status": "ok"}}
        self.assertTrue(store.apply_curation_progress(revision, facts, {"single": 5}, offsets, state))
        reopened = self.open()
        self.assertEqual(reopened.curation_progress_snapshot()[1:], ({"single": 5}, facts, state, offsets))
        self.assertEqual(store.get_recallable(), facts[:1])
        store.get_all()[0].content = "unsaved"
        self.assertEqual(store.get_by_id(facts[0].id), facts[0])
        self.assertTrue(store.delete(facts[0].id))
        self.assertTrue(reopened.excluded_diary_dates())
        self.assertEqual(reopened.clear_all(), 1)
        self.assertTrue((self.root / ".memory-generation").is_file())
        self.assertEqual(self.open().count(), 0)
        self.assertEqual(store.source_cursors(), {"single": 5})
        self.assertFalse((self.root / "long_term_facts.json").exists())

    def test_snapshot_from_peer_keeps_current_progress(self):
        first, second = self.open(), self.open()
        revision, cursors, facts, state = first.curation_snapshot()
        state["latest"] = {"status": "ok"}
        self.assertTrue(first.apply_curation(revision, facts, cursors, state))
        revision, cursors, facts = first.extraction_snapshot()
        self.assertTrue(second.apply_extraction(revision, facts, cursors))
        self.assertEqual(self.open().curation_snapshot()[-1], state)

    def test_no_rebinding_database_of_another_generation(self):
        with self.assertRaises(StaleEngine):
            V3Store(self.registry, self.legacy)
        self.assertFalse((self.root / "memory_v3").exists())
        self.open().add("tile")
        self.version = self.registry.activate(self.version, "v3", "b" * 32)
        wrong = self.path.parent.parent / self.version.generation / self.path.name
        wrong.parent.mkdir()
        wrong.write_bytes(self.path.read_bytes())
        with self.assertRaises(StaleEngine):
            self.open()

    def test_missing_generation_binding_does_not_adopt_existing_rows(self):
        store = self.open()
        store.add("tile")
        with store.transaction() as db:
            db.execute("DELETE FROM v3_fact_state")
        with self.assertRaises(StaleEngine):
            self.open()

    def test_lost_control_does_not_serve_cached_rows_or_reinitialize(self):
        store = self.open()
        store.add("tile")
        self.assertEqual(store.count(), 1)
        self.registry.path.rename(self.root / "unavailable")
        with self.assertRaises(StaleEngine):
            store.get_all()
        with self.assertRaises(StaleEngine):
            store.add("late")
        self.assertFalse(self.registry.path.exists())

    def test_order_versions_and_batch_identity(self):
        store = self.open()
        first = LongTermFact("tile", kind="experience", timeline={"id": "e1"},
                             evidence=[dict(source="single", id=1)])
        second = LongTermFact("square")
        with store.transaction() as db:
            save_facts(db, [first, second])
            first.versions.append(first.snapshot())
            first.content = "circle"
            save_facts(db, [second, first])
            with self.assertRaises(ValueError):
                save_facts(db, [first, first])
            self.assertEqual(load_facts(db), [second, first])
        reopened = self.open()
        self.assertEqual(reopened.get_all(), [second, first])
        self.assertEqual(fact_action_revision(reopened.get_by_id(first.id)), fact_action_revision(first))
        reopened.invalidate_single_sources([1])
        self.assertEqual(store.get_active(), [second])
        self.assertTrue(store.get_by_id(first.id).versions[0]["source_changed"])
