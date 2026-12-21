import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.memory import engine
from src.memory.memory_manager import MemoryManager
from src.memory.conversation_store import ConversationStore
from src.memory.source_policy import SourcePolicy
from src.memory.source_guard import epoch


class LegacyIO(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "profiles" / "fixture"
        self.root.mkdir(parents=True)
        self.registry = engine.EngineRegistry(self.root, "fixture")
        self.copy = self.root / "memory_legacy" / ("b" * 32)
        self.marker = self.copy / ".legacy-instance"

    def manager(self, flag=False):
        return MemoryManager("fixture", str(self.root), dict(enabled=True, memory_v2_enabled=flag))

    def switch_back(self, version, mode="v2"):
        self.copy.mkdir(parents=True)
        self.marker.write_bytes(version.profile_instance.encode())
        return self.registry.activate(version, mode, self.copy.name)

    def test_original_and_return(self):
        original = self.manager()
        original.facts.add("alpha")
        original.day_store.add_summary("2001-02-03", "alpha")
        self.assertFalse(self.registry.path.exists())
        version = self.switch_back(self.registry.ensure())
        m = self.manager()
        self.assertTrue(m._cfg["memory_v2_enabled"])
        self.assertEqual(engine.legacy_root(self.registry, version), self.copy)
        for path in (m._meta_path, m.rolling._path, m.facts._path, m.day_store._path):
            self.assertEqual(Path(path).parent, self.copy)
        self.assertFalse(m.facts.get_all())
        fact = m.facts.add("beta")
        m.day_store.add_summary("2001-02-03", "beta")
        from src.core.user_portrait import _get_facts_text, _get_recent_day_summaries_text
        from src.core.persona_evolution import _get_recent_facts_text
        from src.agent.diary_tools import _entries
        for read in (_get_facts_text, _get_recent_facts_text, _get_recent_day_summaries_text):
            self.assertIn("beta", read(str(self.root)))
        self.assertEqual(list(_entries(m, SimpleNamespace(storage_root=self.root), "daily"))[0][-1], "beta")
        before = epoch(self.root)
        self.assertTrue(m.facts.delete(fact.id))
        self.assertNotEqual(before, epoch(self.root))
        self.assertEqual(engine.inspect_legacy(self.registry)["fact_count"], 0)
        with self.assertRaises(engine.StaleEngine):
            original.facts.add("stale")
        self.assertIn("alpha", Path(original.facts._path).read_text("utf-8"))

    def test_changelog_is_scoped(self):
        from src.memory.memory_changelog import record_run, get_changelog
        record_run(self.root, {"run_id": "prior"})
        self.switch_back(self.registry.ensure())
        self.assertEqual(get_changelog(self.root), [])
        record_run(self.root, {"run_id": "later"})
        self.assertEqual(get_changelog(self.root), [{"run_id": "later"}])
        self.assertIn("prior", (self.root / "memory_changelog.json").read_text())
        self.assertIn("later", (self.copy / "memory_changelog.json").read_text())

    def test_standalone_profile_root_and_wrong_canonical_binding(self):
        from src.memory.day_store import DaySummaryStore
        from src.memory.rolling_store import RollingSummaryStore
        root = self.root.parents[1] / "scratch"
        reg = engine.EngineRegistry(root, "fixture")
        version = reg.activate(reg.ensure(), "v3", "e" * 32)
        folder = root / "memory_v3" / version.generation
        m = MemoryManager("fixture", str(root), dict(enabled=True))
        self.assertEqual(engine.projection_root(root), folder)
        self.assertEqual(Path(DaySummaryStore(root)._path).parent, folder)
        self.assertEqual(Path(RollingSummaryStore(root)._path).parent, folder)
        chat = ConversationStore(root)
        self.addCleanup(chat.close)
        mid = chat.append("user", "sample")
        m.rolling.update("sample", mid)
        self.assertTrue(chat.delete_by_id(mid))
        self.assertIsNone(m.rolling.get())
        self.assertFalse((root / "rolling_summary.json").exists())
        with self.assertRaises(engine.StaleEngine):
            MemoryManager("wrong", str(root))
        engine.EngineRegistry(self.root, "wrong").ensure()
        with self.assertRaises(engine.StaleEngine):
            engine.projection_root(self.root)

    def test_binding(self):
        version = self.switch_back(self.registry.ensure(), "classic")
        self.assertFalse(self.manager(True)._cfg["memory_v2_enabled"])
        for raw in (b"", b"c" * 32, version.profile_instance.encode() + b"\n"):
            self.marker.write_bytes(raw)
            with self.assertRaises(engine.StaleEngine):
                self.manager()
        self.marker.unlink()
        with self.assertRaises(engine.StaleEngine):
            self.manager()

    def test_wrong_identity_and_hardlink_block_activation(self):
        import os
        old = self.registry.ensure()
        self.copy.mkdir(parents=True)
        self.marker.write_bytes(b"d" * 32)
        with self.assertRaises(engine.StaleEngine):
            self.registry.activate(old, "classic", self.copy.name)
        self.marker.write_bytes(old.profile_instance.encode())
        original = self.root / "long_term_facts.json"
        original.write_bytes(b"{}")
        os.link(original, self.copy / original.name)
        with self.assertRaises(engine.StaleEngine):
            self.registry.activate(old, "classic", self.copy.name)
        self.assertEqual(old, self.registry.inspect())

    def test_v3_edit_keeps_original_files_and_rejects_indirect_projection(self):
        import os
        chat = ConversationStore(str(self.root))
        self.addCleanup(chat.close)
        mid = chat.append("user", "row")
        old = self.manager()
        old.rolling.update("original", mid)
        old.facts.add("original")
        old.day_store.add_summary("2001-01-01", "original")
        files = [Path(store._path) for store in (old.day_store, old.facts, old.rolling)]
        before = [f.read_bytes() for f in files]
        self.registry.activate(self.registry.ensure(), "v3", "a" * 32)
        current = self.manager()
        current.rolling.update("new", mid)
        self.assertTrue(chat.delete_by_id(mid))
        self.assertIsNone(current.rolling.get())
        self.assertEqual(before, [f.read_bytes() for f in files])
        os.link(files[-1], current.rolling._path)
        with self.assertRaises(engine.StaleEngine):
            self.manager()

    def test_chat_and_withdrawal(self):
        chat = ConversationStore(str(self.root))
        self.addCleanup(chat.close)
        mid = chat.append("user", "delta")
        old = self.manager()
        old.day_store.add_summary("2001-01-01", "original")
        snap = Path(old.day_store._path).read_bytes()
        v3 = self.registry.activate(self.registry.ensure(), "v3", "a" * 32)
        m = self.manager()
        self.assertEqual(Path(m.rolling._path).parent, m.facts.path.parent)
        self.assertEqual(Path(m._meta_path).parent, m.facts.path.parent)
        from src.core.user_portrait import _get_recent_day_summaries_text
        self.assertFalse(_get_recent_day_summaries_text(str(self.root)))
        chat.append("assistant", "epsilon")
        version = self.switch_back(v3)
        m = self.manager()
        from datetime import datetime
        day = datetime.fromtimestamp(chat.get_all()[0].timestamp).date().isoformat()
        m.day_store.add_summary(day, "derived")
        m.facts.add("linked", source="auto")
        revision, cursors, facts = m.facts.extraction_snapshot()
        facts[0].evidence = [{"source": "single", "id": mid}]
        self.assertTrue(m.facts.apply_extraction(revision, facts, cursors))
        SourcePolicy(self.root, version.profile_instance).restrict("single", mid, "no_record")
        self.assertFalse(self.manager().day_store.get_all())
        self.assertFalse(self.manager().facts.get_recallable())
        self.assertEqual(Path(old.day_store._path).read_bytes(), snap)
        self.assertEqual(len(chat.get_all()), 2)
