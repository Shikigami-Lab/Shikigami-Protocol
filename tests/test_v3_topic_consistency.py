"""Topic membership and proposal contracts across background and user-facing paths."""
import json
import unittest
from unittest.mock import patch
import test_v3_recall as fixture
from src.memory.v3 import topics, queries, decision, organize, visibility, maintenance
from datetime import date


class Consistency(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.Recall.setUp
    fact = fixture.Recall.fact

    def test_organization_and_redirects_authoritative_without_rewriting_original(self):
        first = self.fact("修剪薄荷", "旧目录")
        other = self.fact("种下香草", "植栽")
        with self.m.facts.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS v3_organized(fact_id TEXT PRIMARY KEY,revision TEXT NOT NULL)")
            organize._apply(db, {first.id:first}, json.dumps({"groups":{"阳台园艺":[1]}}))
        def read(label):
            return queries.timeline(self.m, label)["items"]
        self.assertEqual(read("阳台园艺")[0]["topic"], "阳台园艺")
        self.assertFalse(read("旧目录"))
        active = visibility.authorized(self.m, active=True)
        with self.m.facts.transaction() as db:
            a, b = (topics.assign(db, f, name, []) for f, name in [(first,"阳台园艺"),(other,"植栽")])
            topics.merge(db, a, b)
            self.assertEqual(topics.primary_names(db, active)[first.id], "植栽")
            self.assertEqual(topics.primary_names(db, [first])[first.id], "阳台园艺")
            topics.undo_merge(db, a)
            self.assertEqual(topics.primary_names(db, active)[first.id], "阳台园艺")
        self.assertEqual(first.timeline["topic"], "旧目录")

    def test_recheck_competing_headings_and_prevent_split_between_pages(self):
        a = self.fact("每周松土", "阳台园艺")
        b = self.fact("周末松土", "花盆养护")
        active = visibility.authorized(self.m, active=True)
        with self.m.facts.transaction() as db:
            maintenance.init(db)
            db.execute("CREATE TABLE IF NOT EXISTS v3_organized(fact_id TEXT PRIMARY KEY,revision TEXT NOT NULL)")
            catalog = topics.directory(db, facts=active)
            _, _, coverage = maintenance.select(db, active, catalog, [], "policy", date.today())
            maintenance.acknowledge(db, {b.id: coverage[b.id]})
            rows, view, _ = maintenance.select(db, active, catalog, [b], "policy", date.today())
            self.assertEqual({r.id for r in rows}, {a.id, b.id})
            self.assertEqual(view["pending_ids"], [a.id])
            organize._apply(db, {b.id:b}, json.dumps({"groups":{"阳台园艺":[1]}}),
                            {"阳台园艺":"松土"})
            self.assertEqual(topics.for_fact(db, b.id), ["阳台园艺"])

    def test_pair_uses_shared_member_and_both_sides_only_with_context(self):
        from src.memory.v3 import recall
        a = self.fact("新购陀螺仪", "《风铃》展台")
        b = self.fact("交付照片", "《风车》图册")
        shared = self.fact("两边使用同一张封面", "《风铃》展台")
        with self.m.facts.transaction() as db:
            topics.assign(db, shared, "《风铃》展台", ["《风车》图册"])
        with self.m.facts._connection(write=False) as db:
            ids = [t["id"] for t in topics.directory(db, facts=[a,b,shared])]
        self.m._cfg["vector_enabled"] = True
        with patch("src.memory.v3.vectors.recall_hits", return_value=([],ids)):
            rows, _, _ = recall.ranked(self.m, "这两个项目有什么联系？", limit=3,
                                   context="风铃做完了吗？\n风车呢？", details=True)
        self.assertEqual({r.id for r in rows}, {a.id, b.id, shared.id})
        self.m._cfg["vector_enabled"] = False
        rows, _, _ = recall.ranked(self.m, "聊聊电池", limit=3,
                                   context="风铃做完了吗？\n风车呢？", details=True)
        self.assertFalse(rows)

    def test_reuse_and_distinguish(self):
        # A model or the owner must supply the alias; spelling is not evidence.
        heading = {"name":"阳台园艺", "aliases":["阳台园艺与日常养护"]}
        self.assertEqual(topics.proposal("阳台园艺与日常养护", [heading]), "阳台园艺")
        self.assertEqual(topics.proposal("阳台园艺与日常养护", []), "阳台园艺与日常养护")
        self.assertEqual(topics.proposal("设备维修与每周财务审计", ["设备维修"]), "设备维修与每周财务审计")
        self.assertEqual(topics.proposal("Photography and weekly logs", []), "Photography and weekly logs")
        self.assertEqual(topics.proposal("摄影与法律", ["摄影"]), "摄影与法律")
        self.assertEqual(topics.proposal("登山与每周计划", [], distinct=True), "登山与每周计划")
        self.assertEqual(topics.proposal("窑炉 12", ["窑炉 1"]), "窑炉 12")
        self.assertEqual(topics.proposal("Birds and bees", ["Birds"], distinct=True), "Birds and bees")
        self.assertEqual(topics.proposal("A and B", ["A","B"]), "A and B")

    def test_semantic_write_candidates_share_authorized_scope(self):
        seed = self.fact("独立手作陶坯", "工艺")
        other = self.fact("野鸟摄影", "观察")
        self.m._cfg.update(vector_enabled=True,embedding={"provider":"local","local_model":"fixture"})
        with patch("src.memory.v3.vectors.recall_hits", return_value=([other.id,seed.id],[])) as hit:
            rows,_=decision.write_candidates(self.m,[seed],"ceramic wheel")
            self.assertEqual([f.id for f in rows],[seed.id])
            hit.assert_called_once_with(self.m, "ceramic wheel", [seed], compare=True)
        self.m._cfg.update(embedding={"provider":"gemini"})
        seed.timeline["activity"] = "拉坯工序"
        self.assertEqual(decision.write_candidates(self.m, [seed], "拉坯")[0], [seed])
        with patch("src.memory.v3.vectors.recall_hits") as hit:
            rows,_=decision.write_candidates(self.m,[seed],"手作")
            self.assertEqual(rows,[seed])
            hit.assert_not_called()
