"""Request fences must survive catalog-only changes and slow verification."""
import sqlite3
import time
from contextlib import closing
import unittest
from unittest.mock import patch

import test_v3_recall as fixture
from src.memory.v3.recall import RecallView


class RecallFence(unittest.TestCase):
    setUp = fixture.Recall.setUp
    fact = fixture.Recall.fact

    def test_membership_only_change(self):
        self.fact("Filed the lens", "Optics")
        view = RecallView(self.m, details=True)
        with self.m.facts.transaction() as db:
            self.assertEqual(db.execute("DELETE FROM topic_member").rowcount, 1)
        self.assertFalse(view.current(self.m))

    def test_expires_while_rechecking_sources(self):
        deadline = time.time() + 300
        self.fact("Ordered a case", "Optics", expires_at=deadline)
        view = RecallView(self.m, details=True)
        with patch.object(time, "time", return_value=deadline - 1) as clock:
            def delayed():
                clock.return_value = deadline
                return True

            with patch.object(view.original, "recheck", delayed):
                self.assertFalse(view.current(self.m, verify=True))

    def test_source_deleted_during_encoding_without_epoch_bump(self):
        from src.memory.v3 import recall, vectors

        fact = self.fact("Calibrated prism", "Optics")
        self.m._cfg.update(vector_enabled=True, embedding=dict(provider="local", local_model="sample"))

        def delete_source(texts):
            with closing(sqlite3.connect(self.root / "chat_records.db")) as db, db:
                self.assertEqual(db.execute("DELETE FROM messages WHERE id=?",
                                            (fact.evidence[0]["id"],)).rowcount, 1)
            return [[1, 0] for _ in texts]

        with patch.object(vectors, "_local") as model:
            model.return_value.embed.side_effect = lambda texts: [[1, 0] for _ in texts]
            self.assertEqual(vectors.sync(self.m)["facts_indexed"], 1)
            model.return_value.embed.side_effect = delete_source
            rows, _, trace = recall.ranked(self.m, "prism", details=True, limit=2)
            self.assertFalse(rows)
            self.assertTrue(trace["invalidated"])
