"""Regression checks on disposable per-character storage."""
import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch, MagicMock

from src.memory.curation import CurationConflict, MemoryCuration
from src.memory.memory_manager import MemoryManager
from src.memory.long_term_store import LongTermStore, LongTermFact
from src.memory.conversation_store import ConversationStore


class SourceChecks(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.store = LongTermStore(self.root)
        self.conv = ConversationStore(self.root, max_turns=0)
        self.addCleanup(self.conv.close)

    def test_withdraw_after_archive(self):
        mid = self.conv.append("user", "I play oboe.")
        fact = LongTermFact("Oboe", source="auto", is_manual=False, archived=True,
                            archive_reason="low_value", archive_revision="v",
                            evidence=[dict(source="single", id=mid)])
        rev, cursors, _ = self.store.extraction_snapshot()
        self.assertTrue(self.store.apply_extraction(rev, [fact], cursors))
        self.conv._read_scope()[0].restrict("single", mid, "deny_model")
        self.conv.delete_by_id(mid)
        with self.assertRaises(CurationConflict):
            MemoryCuration("demo", self.store).restore(fact.id, "v")

    def test_evolution_rollback_after_withdrawal(self):
        from src.core import persona_evolution as evo
        mid = self.conv.append("user", "Oboe")
        self.conv._read_scope()[0].restrict("single", mid, "deny_model")
        self.conv.delete_by_id(mid)
        with patch.object(evo, "get_changelog", return_value=[
            dict(version=2, base_prompt_before="Oboe", style_constraint_before="")]), patch.object(
                evo, "_load_profile_card", return_value={"display_name":"Muse"}), patch.object(
                evo, "_save_profile_card"):
            self.assertFalse(evo.rollback("demo", self.root, 2))

    def test_open_does_not_import_orphan(self):
        vec = MagicMock()
        vec.get_all.return_value = [dict(id="x", document="old note", metadata={})]
        with patch("src.memory.memory_manager.VectorMemoryStore", return_value=vec):
            mgr = MemoryManager("demo", self.root, {"enabled":True, "vector_enabled":True})
        self.assertFalse(mgr.facts.get_all())
        vec.link_fact.assert_not_called()
