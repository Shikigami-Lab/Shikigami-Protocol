"""Exercise topic projection through the public tool with synthetic local records."""
import json
import unittest

import test_v3_timeline as fixture
from src.memory.v3 import organize, queries, topics


class ToolTopicOutput(unittest.TestCase):
    setUp = fixture.Timeline.setUp
    insert = fixture.Timeline.insert
    tool = fixture.Timeline.tool

    def assert_topic(self, fact, expected):
        for timeline in (False, True):
            result = self.tool(query=fact.id, timeline=timeline, limit=1)
            self.assertTrue(result["ok"], result)
            rows = result["items"] if timeline else result["facts"]
            self.assertEqual([(r["id"], r["topic"]) for r in rows], [(fact.id, expected)])

    def test_organized_topic_and_redirect_outside_search_page(self):
        fact = self.insert("2021-04-03 polished a lens", topic="Supplies")
        other = self.insert("2021-04-04 adjusted a mirror", topic="Optics")
        with self.store.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS v3_organized(fact_id TEXT PRIMARY KEY, revision TEXT NOT NULL)")
            organize._apply(db, {fact.id: fact}, json.dumps({"groups": {"Lenses": [1]}}))
        self.assert_topic(fact, "Lenses")
        with self.store.transaction() as db:
            src = topics.assign(db, fact, "Lenses", [])
            dst = topics.assign(db, other, "Optics", [])
            topics.merge(db, src, dst)
        self.assert_topic(fact, "Optics")
        with self.store.transaction() as db:
            topics.undo_merge(db, src)
        self.assert_topic(fact, "Lenses")
        self.assertEqual(self.store.get_by_id(fact.id).timeline["topic"], "Supplies")

    def test_hidden_redirect_target_is_not_disclosed(self):
        fact = self.insert("2021-04-03 cut a tile", topic="Tile")
        other = self.insert("2021-04-04 mixed grout", topic="Mosaic")
        with self.store.transaction() as db:
            src = topics.assign(db, fact, "Tile", [])
            dst = topics.assign(db, other, "Mosaic", [])
            topics.merge(db, src, dst)
        self.policy.restrict("single", other.evidence[0]["id"], "no_record")
        self.assert_topic(fact, "Tile")

    def test_unscoped_item_does_not_present_historical_label_as_current(self):
        fact = self.insert("2021-04-03 sketched a map", topic="Drafts")
        self.assertEqual(queries.item(fact)["topic"], "")
