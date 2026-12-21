import sqlite3
import unittest
from contextlib import closing

from src.memory.extraction_batches import plan_batch
from src.memory.v3.identity import Anchor, EventMap, Conflict


class StableEvents(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(':memory:')))
        self.ids = EventMap(self.db)
        self.row = dict(id=18, source='single', role='user', content='red red', timestamp=400.)
        self.parts = plan_batch({'single': [self.row]}, {}, {}, limit=4)[0]

    def test_reordered_slices_and_receipts(self):
        whole = plan_batch({'single': [self.row]}, {}, {})[0][0]
        second = plan_batch({'single': [self.row]}, {}, {'single': dict(
            id=18, content_hash=whole['content_hash'], offset=4)})[0][0]
        one = Anchor.at(self.parts[0], 0, 3)
        two = Anchor.at(second, 0, 3)
        self.assertNotEqual(one, two)
        with self.db:
            b = self.ids.resolve(two)
            a = self.ids.resolve(one)
            self.assertNotEqual(a, b)
            self.assertTrue(self.ids.claim('add', a, 0, one))
            self.assertTrue(self.ids.claim('add', b, 0, two))
        ids = EventMap(self.db)
        with self.db:
            for start, expected in [(0, a), (4, b)]:
                anchor = Anchor.at(whole, start, start + 3)
                self.assertEqual(ids.resolve(anchor), expected)
                self.assertFalse(ids.claim('add', expected, 0, anchor))
            edit = Anchor.at(dict(whole, id=19), 0, 3)
            self.assertTrue(ids.claim('correct', a, 1, edit))
            self.assertFalse(ids.claim('correct', a, 1, edit))
            self.assertEqual(ids.resolve(edit), a)
            with self.assertRaises(Conflict):
                ids.resolve(one, b)

    def test_replay_after_correction_does_not_append_a_second_log_row(self):
        full = plan_batch({'single': [self.row]}, {}, {})[0][0]
        marks = [Anchor.at(full, start, start + 3) for start in (0, 4)]
        change = Anchor.at(dict(full, id=22), 0, 3)
        external = {}
        for batch in (marks, marks[::-1]):
            with self.db:
                for mark in batch:
                    event = self.ids.resolve(mark)
                    if self.ids.claim('add', event, 0, mark):
                        self.assertNotIn(event, external)
                        external[event] = 1
                first = self.ids.resolve(marks[0])
                if self.ids.claim('correct', first, 1, change):
                    external[first] += 1
        self.assertEqual(external, {self.ids.resolve(change): 2, self.ids.resolve(marks[1]): 1})

    def test_invalid_evidence_and_rolled_back_action(self):
        for bounds in ((-1, 3), (1, 6), (0, 0), (True, 2)):
            with self.assertRaises(ValueError):
                Anchor.at(self.parts[0], *bounds)
        anchor = Anchor.at(self.parts[0], 0, 3)
        with self.assertRaises(RuntimeError):
            with self.db:
                event = self.ids.resolve(anchor)
                self.ids.claim('new', event, 0, anchor)
                raise RuntimeError()
        with self.db:
            self.assertTrue(self.ids.claim('new', self.ids.resolve(anchor), 0, anchor))
