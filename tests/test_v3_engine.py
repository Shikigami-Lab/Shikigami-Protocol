import concurrent.futures
import tempfile
import unittest
from pathlib import Path

from src.memory.engine import EngineRegistry, StaleEngine


class EngineIsolation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a = EngineRegistry(self.root / 'alpha', 'alpha', legacy_v2=True)
        self.b = EngineRegistry(self.root / 'beta', 'beta', legacy_v2=False)

    def test_read_only_inventory_and_legacy_default(self):
        self.assertEqual(self.a.inspect().engine, 'v2')
        self.assertEqual(self.b.inspect().engine, 'classic')
        self.assertFalse(list(self.root.iterdir()))
        with self.assertRaises(StaleEngine):
            self.a.ensure().validate(self.b.ensure())
        self.assertFalse((self.root / 'alpha' / 'memory_v3').exists())

    def test_competing_switches_and_reopen(self):
        a, b = self.a.ensure(), self.b.ensure()
        def switch(_):
            try:
                return self.a.activate(a, 'v3', 'a' * 32)
            except StaleEngine:
                return None
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(switch, range(2)))
        self.assertEqual(sum(x is not None for x in results), 1)
        cold = EngineRegistry(self.root / 'alpha', 'alpha')
        current = cold.inspect()
        self.assertIn(current, results)
        self.assertEqual(current.epoch, 1)
        self.assertEqual(self.b.inspect(), b)
        back = cold.activate(current, a.engine, a.generation)
        self.assertEqual(back.epoch, 2)
        with self.assertRaises(StaleEngine):
            with self.a.transaction(a):
                self.fail('old tab gained write access')

    def test_mismatched_root_and_invalid_generation(self):
        a = self.a.ensure()
        with self.assertRaises(StaleEngine):
            EngineRegistry(self.root / 'alpha', 'beta').inspect()
        for generation in ('old', '../tmp', 'b' * 33):
            with self.assertRaises(ValueError):
                self.a.activate(a, 'v3', generation)
        self.assertEqual(a, self.a.inspect())

    def test_existing_turn_ledger_keeps_the_same_profile_instance(self):
        import sqlite3
        from contextlib import closing
        self.a.root.mkdir()
        with closing(sqlite3.connect(self.a.root / "chat_records.db")) as db, db:
            db.execute("CREATE TABLE v3_identity(singleton INTEGER PRIMARY KEY,instance TEXT)")
            db.execute("INSERT INTO v3_identity VALUES(1,?)", ("c" * 32,))
        self.assertEqual(self.a.ensure().profile_instance, "c" * 32)
        self.assertEqual(self.a.inspect().profile_instance, "c" * 32)

    def test_ledger_and_engine_coordinate_on_first_open(self):
        from src.memory.conversation_store import ConversationStore
        from src.memory.v3.turns import TurnLedger
        store = ConversationStore(str(self.a.root), max_turns=0)
        self.addCleanup(store.close)
        expected = self.a.ensure()
        # A crash before the first user turn must not split profile identity.
        self.assertEqual(store._conn.execute(
            "SELECT instance FROM v3_identity WHERE singleton=1").fetchone()[0], expected.profile_instance)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            other = ConversationStore(str(self.b.root), max_turns=0)
            self.addCleanup(other.close)
            turn = pool.submit(TurnLedger, other)
            engine = pool.submit(self.b.ensure)
            self.assertEqual(turn.result().instance, engine.result().profile_instance)

    def test_failed_work_rolls_back_and_no_recreate_deleted_profile(self):
        a = self.a.ensure()
        with self.assertRaises(RuntimeError):
            with self.a.transaction(a) as db:
                db.execute('UPDATE engine_pointer SET epoch = epoch+1')
                raise RuntimeError('abort')
        self.assertEqual(self.a.inspect(), a)
        self.a.path.unlink()
        with self.assertRaises(StaleEngine):
            with self.a.transaction(a):
                self.fail()
        self.assertFalse(self.a.path.exists())

    def test_missing_control_never_defaults_to_unversioned_after_cold_start(self):
        stamp = self.a.ensure()
        self.a.activate(stamp, 'v3', 'd' * 32)
        self.a.path.unlink()
        rebooted = EngineRegistry(self.a.root, "alpha")
        for method in (rebooted.inspect, rebooted.ensure):
            with self.assertRaises(StaleEngine):
                method()
            self.assertFalse(self.a.path.exists())

    def test_replacing_control_by_an_older_instance_requires_recovery(self):
        from shutil import copyfile
        self.a.ensure()
        another = EngineRegistry(self.root / 'other', 'alpha')
        another.ensure()
        copyfile(another.path, self.a.path)
        with self.assertRaises(StaleEngine):
            self.a.inspect()

    def test_replacing_control_with_same_profile_older_epoch_is_rejected(self):
        from shutil import copyfile
        first = self.a.ensure()
        before = self.root / 'control.copy'
        copyfile(self.a.path, before)
        second = self.a.activate(first, "v3", "d" * 32)
        self.a.activate(second, "v2", "legacy")
        copyfile(before, self.a.path)
        cold = EngineRegistry(self.a.root, "alpha")
        for read in (cold.inspect, cold.ensure):
            with self.assertRaises(StaleEngine):
                read()
        with self.assertRaises(StaleEngine):
            cold.activate(first, "v3", "b" * 32)

    def test_inventory_reads_no_vectors_and_never_seeds_a_cursor(self):
        import json
        from src.memory.engine import inspect_legacy
        self.a.root.mkdir()
        data = {"source_cursors": {"single": 31},
                "source_offsets": {"single": {"id": 32, "offset": 4, "content_hash": "abcd"}},
                "facts": [{"id": "f_1", "content": "Paper", "pinned": True},
                          {"id": "f_2", "content": "China", "archived": True}],
                "curation": {"extraction": {"pending": {"a": {}}}}}
        path = self.a.root / "long_term_facts.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        before = path.stat().st_mtime_ns
        stats = inspect_legacy(self.a)
        self.assertEqual(stats["fact_count"], 2)
        self.assertEqual(stats["archived"], 1)
        self.assertEqual(stats["protected"], 2)  # old records without is_manual default to manual
        self.assertEqual(stats["pending"], 1)
        self.assertEqual(stats["partial_streams"], 1)
        self.assertEqual(stats["unattributed"], 2)
        self.assertNotIn("Paper", str(stats))
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertEqual(list(self.a.root.iterdir()), [path])
        data["facts"].append(data["facts"][0])
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            inspect_legacy(self.a)

    def test_old_selector_never_upgrades_on_environment_flag(self):
        from src.memory.memory_manager import MemoryManager
        for manager, expected in [(self.a, 'v2'), (self.b, 'classic')]:
            legacy = MemoryManager(manager.profile_id, str(manager.root),
                                   {"enabled": True, "memory_v2_enabled": expected == 'v2'})
            self.addCleanup(legacy.shutdown)
            self.assertEqual(legacy.engine_version.engine, expected)
            self.assertFalse(manager.path.exists())

    def test_parallel_profiles_and_process_reopen_ignore_conflicting_config(self):
        import subprocess
        import sys
        from src.memory.memory_manager import MemoryManager
        def round_trip(registry):
            first = registry.ensure()
            new = registry.activate(first, 'v3', 'a' * 32)
            return registry.activate(new, first.engine, first.generation)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            versions = list(pool.map(round_trip, [self.a, self.b]))
        for registry, stamp in zip([self.a, self.b], versions):
            obj = MemoryManager(stamp.profile_id, str(registry.root),
                                {'memory_v2_enabled': stamp.engine != 'v2'})
            self.addCleanup(obj.shutdown)
            self.assertEqual(obj.engine_version, stamp)
            self.assertEqual(obj._cfg['memory_v2_enabled'], stamp.engine == 'v2')
            got = subprocess.check_output([sys.executable, '-B', '-c',
                'from src.memory.engine import EngineRegistry; import sys; '
                's=EngineRegistry(sys.argv[1],sys.argv[2]).inspect(); '
                'print(s.engine,s.profile_instance,s.epoch)', str(registry.root), stamp.profile_id])
            self.assertEqual(got.decode().strip().split(), [stamp.engine, stamp.profile_instance, '2'])
