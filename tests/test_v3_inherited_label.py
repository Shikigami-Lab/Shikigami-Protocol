from unittest import TestCase

from src.memory.long_term_store import LongTermFact
from src.memory.recall_service import _render
from src.memory.v3.management import fact_item
from src.memory.v3.queries import item


class ImportedDisplay(TestCase):
    def test_classic_recall_does_not_require_a_timeline_trace(self):
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace as NS
        from src.memory.memory_manager import MemoryManager
        from src.memory.recall_service import fact_context
        with TemporaryDirectory() as folder:
            manager=MemoryManager("demo",folder,dict(enabled=True,vector_enabled=False,memory_v2_enabled=False))
            try:
                manager.facts.add("Prefers ultramarine ink.")
                ctx=NS(user_msg="ultramarine",extras={},session=NS(profile_id="demo"))
                self.assertIn("ultramarine",fact_context(ctx,manager,8))
            finally:
                manager.shutdown()

    def test_uncited_inherited_notes_cannot_be_presented_as_quotes(self):
        f=LongTermFact("Prefers blue ink.",id="blue",source="auto",is_manual=False)
        for locale,label in [("zh","旧版记忆"),("en","Legacy memory")]:
            trace=dict(budget=400,estimated_tokens=0,reasons={"blue":"related"},skipped=[],chosen=[])
            self.assertIn(label,_render(trace,[f],[],locale))
        self.assertTrue(fact_item(f)["legacy_uncited"])
        self.assertTrue(item(f)["legacy_uncited"])
        self.assertEqual(item(f)["evidence"],[])
        self.assertFalse(fact_item(LongTermFact("User note",id="user"))["legacy_uncited"])
