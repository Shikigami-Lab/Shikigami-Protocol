"""Offline, synthetic checks at the prompt and ranking boundaries."""
import unittest
from unittest.mock import patch

import test_v3_recall as fixture
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import recall, topics, visibility, vectors


class Channels(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.Recall.setUp
    fact = fixture.Recall.fact
    prompt = fixture.Recall.prompt

    def test_follow_up_reranks_shared_evidence_without_extra_embedding(self):
        first = self.fact("Orchid shelf length 70 cm", "Botany")
        second = self.fact("Maple shelf length 95 cm", "Woodwork")
        self.chat.append("user", "Maple shelf")
        search = fixture.vector_fixture(self, first, second)
        _, trace = self.prompt("length in cm?", max_facts_override=1)
        self.assertEqual([second.id], [x["id"] for x in trace["chosen"]])
        search.assert_called_once()
        self.m._cfg.update(vector_enabled=False, context_turns=0)
        _, trace = self.prompt("length in cm?", max_facts_override=1)
        self.assertEqual(first.id, trace["chosen"][0]["id"])

    def test_prior_topic_can_resolve_shared_attribute_without_vector(self):
        self.fact("色温 3500", "室内灯具")
        target = self.fact("色温 5100", "摄影补光")
        self.chat.append("user", "摄影补光")
        _, trace = self.prompt("色温多少", max_facts_override=1)
        self.assertEqual(target.id, trace["chosen"][0]["id"])
        _, trace = self.prompt("室内灯具色温", max_facts_override=1)
        self.assertNotIn(target.id, trace["reasons"])

    def test_current_topic_breaks_a_tie_without_history(self):
        first = self.fact("Interval 6 h", "Kilns")
        second = self.fact("Interval 9 h", "Pumps")
        self.m._cfg.update(context_turns=0, vector_enabled=False)
        for query, expected in (("Pumps interval", second), ("Kilns interval", first)):
            _, trace = self.prompt(query, max_facts_override=1)
            self.assertEqual(expected.id, trace["chosen"][0]["id"])

    def test_topic_can_add_background_alongside_body_hit(self):
        self.m._cfg["recent_fact_quota"] = 0  # Count topic additions separately.
        direct = self.fact("复查釉色", "工艺")
        self.fact("窑门密封完成", "陶艺")
        self.fact("挑选坯料", "陶艺")
        self.m._cfg["topic_member_limit"] = 1
        text, trace = self.prompt("陶艺釉色")
        self.assertEqual(direct.id, trace["chosen"][0]["id"])
        self.assertEqual(2, len(trace["chosen"]))
        self.assertEqual("member", trace["chosen"][1]["reason"])
        self.m._cfg["topic_member_limit"] = 0
        self.assertEqual([direct.id], [r["id"] for r in self.prompt("陶艺釉色")[1]["chosen"]])

    def test_context_prioritizes_topic_detail_and_respects_reset(self):
        target = self.fact("Station Delta", "Navigation")
        self.fact("Station Echo", "Navigation", updated_at=4102444800)
        self.chat.append("user", "filler " * 60 + "Delta")
        self.m._cfg["topic_member_limit"] = 1
        _, trace = self.prompt("Navigation", max_facts_override=1)
        self.assertEqual(target.id, trace["chosen"][0]["id"])
        self.chat.reset_context()
        self.assertNotIn(target.id, self.prompt("Navigation", max_facts_override=1)[1]["reasons"])

    def test_link_budget_counts_only_additional_matches(self):
        anchor = self.fact("Mint pigment")
        direct = self.fact("Mint sample")
        other = self.fact("Stirring rod")
        with self.m.facts.transaction() as db:
            for peer in (direct, other):
                topics.link(db, anchor.id, peer.id, "related_to", evidence=["single:1#0-12"])
        self.m._cfg["linked_fact_limit"] = 1
        _, trace = self.prompt("Mint")
        self.assertEqual([other.id], list(trace["links"]))

    def test_independent_topic(self):
        f = self.fact("阀芯换成陶瓷件", "水路修复")
        self.fact("裁剪防尘罩", "器材保养", updated_at=1)
        with self.m.facts.transaction() as db:
            topics.assign(db, f, "水路修复", [], aliases=["管网维护"], scope="供水故障排查")
        self.m._cfg["topic_directory_limit"] = 0
        with self.m.facts._connection(write=False) as db:
            tid = next(e["id"] for e in topics.directory(db) if e["name"] == "水路修复")
        fixture.vector_fixture(self, topic_ids=[tid])
        for q in ("管网维护进展顺利吗", "供水故障有解决办法吗"):
            text, trace = self.prompt(q)
            self.assertIn(f.content, text)
            self.assertEqual([f.id], [r["id"] for r in trace["chosen"]])
            self.assertNotIn("[single:", text)
        SourcePolicy(self.root).restrict("single", f.evidence[0]["id"], "deny_model")
        self.assertNotIn(f.content, self.prompt("管网维护进展顺利吗")[0])

    def test_specific_evidence_beats_unrelated_heading(self):
        fixture.vector_fixture(self)
        target = self.fact("飞燕涂料耐热试验", "涂层材料")
        self.fact("调整喂食频率", "飞燕")
        text, trace = self.prompt("飞燕涂料耐热试验结果如何", max_facts_override=1)
        self.assertIn(target.content, text)
        self.assertEqual(target.id, trace["chosen"][0]["id"])

    def test_two_topics_contribute_both_sides_and_shared_member(self):
        left = self.fact("试制底板", "雕版")
        right = self.fact("调配浆料", "造纸")
        common = self.fact("交付样张", "雕版")
        with self.m.facts.transaction() as db:
            topics.assign(db, common, "雕版", ["造纸"])
        with self.m.facts._connection(write=False) as db:
            fixture.vector_fixture(self, topic_ids=[e["id"] for e in topics.directory(db)])
        rows, _, _ = recall.ranked(self.m, "雕版及造纸", limit=3, details=True)
        self.assertEqual({left.id, right.id, common.id}, {f.id for f in rows})

    def test_context_pair_does_not_override_body_evidence(self):
        self.fact("莓果入库", "冷藏")
        self.fact("纸箱封装", "分拣")
        common = self.fact("共用蓝色托盘", "冷藏")
        with self.m.facts.transaction() as db:
            topics.assign(db, common, "冷藏", ["分拣"])

        def search(q, context="冷藏进度\\n分拣进度"):
            rows, _, _ = recall.ranked(self.m, q, details=True, context=context, limit=3)
            return {r.id for r in rows}

        fixture.vector_fixture(self).side_effect = [([common.id], [])] * 2 + [([], []), ([common.id], [])]
        question = "上述两处共用了哪些设施"
        self.assertEqual(search(question), {common.id})
        self.assertEqual(search(question, ""), {common.id})
        self.assertFalse(search("改用光纤通信"))
        SourcePolicy(self.root).restrict("single", common.evidence[0]["id"], "deny_model")
        self.assertFalse(search(question))

    def test_current_fact_precedes_context_and_disabling_history_removes_it(self):
        prior = self.fact("Restored a mural", "Conservation")
        current = self.fact("Studied thermodynamics", "Physics")
        def hits(query):
            rows, _, _ = recall.ranked(self.m, query, context="mural", details=True, limit=3)
            return [row.id for row in rows]
        self.assertEqual(hits("thermodynamics"), [current.id, prior.id])
        self.assertEqual(hits("what happened next?"), [prior.id])
        self.m._cfg["context_turns"] = 0
        self.assertEqual(hits("thermodynamics"), [current.id])
        self.assertEqual(hits("what happened next?"), [])

    def test_reported_actor_and_plan_are_not_confirmations(self):
        fixture.vector_fixture(self)
        self.fact("复印了32页", subject="self")
        self.fact("复印了32页", kind="event", event_status="planned")
        text, trace = self.prompt("你复印了32页")
        self.assertEqual(2, len(trace["chosen"]))
        self.assertEqual({"related"}, {x["reason"] for x in trace["chosen"]})
        self.assertNotIn("仅作背景", text)
        self.assertEqual(text.count("复印了32页"), 1)

    def test_expiry_and_change_of_read_scope(self):
        import time
        now = time.time()
        self.fact("Reviewed the glaze", "Ceramics", expires_at=now + 100)
        view = recall.RecallView(self.m, details=True)
        self.assertTrue(view.current(self.m))
        with patch.object(time, "time", return_value=now + 101):
            self.assertFalse(view.current(self.m))
        self.m._cfg["group_chat_merge_into_history"] = not self.m._cfg.get("group_chat_merge_into_history")
        self.assertFalse(view.current(self.m))

    def test_one_view(self):
        self.fact("Polished brass", "Metalwork")
        self.m._cfg["vector_enabled"] = True
        with patch.object(visibility, "authorized", wraps=visibility.authorized) as auth, \
             patch.object(topics, "_catalog", wraps=topics._catalog) as catalog, \
             patch.object(vectors, "_documents", wraps=vectors._documents) as docs, \
             patch.object(vectors, "_permitted", return_value=True), \
             patch.object(vectors, "_rows", return_value=[]):
            self.assertIn("brass", self.prompt("brass")[0])
            self.assertEqual((1, 1, 1), (auth.call_count, catalog.call_count, docs.call_count))

    def test_changed_topic_during_embedding(self):
        f = self.fact("Laced spokes", "Wheel")
        self.m._cfg["vector_enabled"] = True

        def change(*args):
            with self.m.facts.transaction() as db:
                topics.assign(db, f, "Workshop", [])
            return [f.id], []

        with patch.object(vectors, "recall_hits", side_effect=change):
            rows, _, trace = recall.ranked(self.m, "spokes", details=True, limit=2)
            self.assertFalse(rows)
            self.assertTrue(trace["invalidated"])

    def test_month_day_and_value(self):
        fixture.vector_fixture(self)
        self.fact("装订17册", event_date="2021-07-09")
        self.fact("装订17册", event_date="2021-07-19")
        self.fact("装订117册", event_date="2021-07-09")
        self.fact("装订17箱", event_date="2021-07-09")
        rows, _, _ = recall.ranked(self.m, "7月9日装订17册", limit=5, details=True)
        self.assertEqual({r.id for r in self.rows}, {r.id for r in rows})

    def test_weight_adjacent_to_action_in_either_order(self):
        fixture.vector_fixture(self)
        first = self.fact("烘干18.5公斤", "加工", event_date="2024-08-12")
        second = self.fact("23公斤粉碎", "加工", event_date="2024-08-13")
        self.fact("18.5公斤粉碎", "加工", event_date="2024-08-12")
        self.fact("烘干18.5吨", "加工", event_date="2024-08-12")
        self.fact("烘干18.5公斤", "加工", event_date="2024-09-12")
        self.fact("23公斤烘干", "加工", event_date="2024-08-13")
        for q, expected in [
            ("2024年8月12日18.5公斤烘干", first),
            ("8月12日烘干18.5公斤", first),
            ("粉碎23公斤", second),
            ("23公斤粉碎", second),
        ]:
            with self.subTest(query=q):
                text, trace = self.prompt(q)
                self.assertIn(expected.id, [x["id"] for x in trace["chosen"]], text)
                self.assertNotIn("exact", trace["reasons"].values())
        for q in ("8月14日18.5公斤烘干", "23吨粉碎", "18.5公斤分拣"):
            with self.subTest(query=q):
                self.assertTrue(self.prompt(q)[1]["chosen"])

    def test_numeric_clause_returns_whole_record(self):
        fixture.vector_fixture(self)
        row = self.fact("过滤580毫升，蒸馏350毫升", "制备")
        self.assertIn(row.content, self.prompt("350毫升过滤")[0])
        self.assertEqual([row.id], [x["id"] for x in self.prompt("580毫升过滤")[1]["chosen"]])

    def test_measure_with_long_question_and_location(self):
        fixture.vector_fixture(self)
        target = self.fact("东区灌装24公斤", "车间")
        self.fact("西区称重24公斤", "车间")
        _, trace = self.prompt("我想知道那回24公斤灌装究竟在什么时候")
        self.assertEqual(target.id, trace["chosen"][0]["id"])

    def test_shared_topic_ids_follow_authorized_vector_order(self):
        self.fact("Glass sphere", "A")
        self.fact("Red prism", "B")
        self.m._cfg.update(vector_enabled=True)
        view = recall.RecallView(self.m, details=True)
        a, b = view.entries
        self.assertEqual([], view.topic_hits)
        with patch.object(vectors, "recall_hits", return_value=([], [b, "hidden", a, b])) as call:
            recall._ranked(self.m, "optics", details=True, limit=1, view=view)
            self.assertEqual([b, a], view.topic_hits)
            recall._ranked(self.m, "optics", details=True, limit=1, view=view, preview=True)
            self.assertEqual([], view.topic_hits)
            call.assert_called_once()

    def test_bm25_across_channels_and_revocation(self):
        from src.memory.v3.queries import timeline
        from src.agent.business_tools import _v3_search, MemorySearchArgs
        f = self.fact("Quartz", "Minerals", event_date="2023-01-02")
        def results(q):
            return [
                [r.id for r in recall.ranked(self.m, q, details=True, limit=2)[0]],
                [r.id for r in recall.select(self.m, q, proactive=True)],
                [r["id"] for r in _v3_search(self.m, MemorySearchArgs(query=q))["facts"]],
                timeline(self.m, q)["visible_ids"],
            ]
        self.assertEqual([[f.id]]*4, results("Minerals"))
        self.assertEqual([[]]*4, results("Miner"))
        for q in ("Quartz", "2023-01-02"):
            self.assertEqual([[f.id]]*3+[[]], results(q))
        for q in (f.id, f.timeline["id"]):
            self.assertEqual([[f.id]]*4, results(q))
        self.m._cfg.update(vector_enabled=True)
        with patch.object(vectors, "recall_hits", return_value=([], [])):
            self.assertEqual([[f.id]]*3+[[]], results("Quartz"))
        with patch.object(vectors, "recall_hits", return_value=([f.id], [])):
            self.assertEqual([[f.id]]*4, results("crystal"))
            SourcePolicy(self.root).restrict("single", f.evidence[0]["id"], "deny_model")
            self.assertEqual([[]]*4, results("crystal"))
            self.assertEqual([[]]*4, results("Quartz"))
            self.assertEqual([[]]*4, results(f.id))


class HybridRanking(unittest.TestCase):
    setUp = fixture.Recall.setUp
    fact = fixture.Recall.fact

    def test_both_channels_vote_before_output_limit(self):
        first = self.fact("Aster Aster Aster")
        both = self.fact("Aster beta")
        nearest = self.fact("gamma")
        self.m._cfg.update(vector_enabled=True, semantic_fact_quota=2, recent_fact_quota=0)
        with patch.object(vectors, "recall_hits", return_value=([nearest.id, both.id], [])) as call:
            hits, _, trace = recall.ranked(self.m, "Aster", limit=1, details=True)
        call.assert_called_once()
        self.assertEqual([f.id for f in hits], [both.id])
        self.assertEqual(trace["channels"][both.id], {"vector": 2, "bm25": 2})
        self.m._cfg["vector_enabled"] = False
        self.assertEqual(recall.select(self.m, "Aster", limit=1)[0].id, first.id)

    def test_no_substrings_or_legacy_tokenizer(self):
        from src.memory.v3.lexical import bm25, tokens
        self.assertIn("not", list(tokens("I do not agree")))
        self.assertIn("之前", list(tokens("之前")))
        self.assertFalse(bm25([(1, "education")], "cat"))
        self.assertFalse(bm25([(1, "110.5")], "10"))
        hit = self.fact("Archive XZ971")
        with patch("src.memory.fact_operations._terms", side_effect=AssertionError()), \
             patch("src.memory.recall_ranking.terms", side_effect=AssertionError()):
            self.assertEqual([r.id for r in recall.select(self.m, "XZ971")], [hit.id])

    def test_bm25_stop_words_and_boundaries(self):
        from src.memory.v3.lexical import bm25, tokens
        self.assertEqual([], list(tokens("ＴＨＥ and is 我们的这个吗 请问这个是什么呢")))
        self.assertEqual(["thea", "island", "and7", "orion"],
                         list(tokens("Thea Island AND7 Orion")))
        self.assertEqual(["铜", "银"], list(tokens("铜以及银")))
        self.assertEqual(["琥珀", "标本"], list(tokens("琥珀以及标本吗")))
        self.assertFalse(bm25([(1, "琥珀以及标本")], "珀以 及标 珀标"))
        self.assertFalse(bm25([(1, "the 这个")], "THE 这个"))
        self.assertEqual([1, 2], bm25([(1, "the and quartz 这个"), (2, "quartz")], "quartz"))

    def test_bm25_preserves_meaningful_terms(self):
        from src.memory.v3.lexical import tokens
        for text, expected in [
            ("A-17 BX_A US IT", "a 17 bx a us it"),
            ("not no never without before May 2028-03-09 12.5 XZ971",
             "not no never without before may 2028 03 09 12.5 xz971"),
            ("我们不是没有三十件", "不是 是没 没有 有三 三十 十件"),
            ("之前 之后 2028年3月9日 目的地 了解 和田", "之前 之后 2028 年 3 月 9 日 目的 的地 了解 和田"),
        ]:
            self.assertEqual(expected.split(), list(tokens(text)))

    def test_indexed_hybrid_keeps_original_query(self):
        both = self.fact("Quartz 石英")
        other = self.fact("the 我们的 basalt")
        self.m._cfg.update(vector_enabled=True, embedding=dict(provider="local", local_model="sample"),
                           semantic_fact_quota=2, recent_fact_quota=0)
        with patch.object(vectors, "_local") as local:
            embed = local.return_value.embed
            embed.side_effect = lambda texts: [[4, 1] if t.startswith("Quartz") else [1, 0] for t in texts]
            self.assertGreater(vectors.sync(self.m)["indexed"], 0)
            for query in ("the Quartz", "我们的石英", "我们的 the Quartz 石英"):
                hits, _, trace = recall.ranked(self.m, query, limit=2, details=True)
                embed.assert_called_with([query])
                self.assertEqual(both.id, hits[0].id)
                self.assertEqual(1, trace["channels"][both.id]["bm25"])
                self.assertEqual(2, trace["channels"][both.id]["vector"])
                self.assertEqual(1, trace["channels"][other.id]["vector"])
                self.assertNotIn("bm25", trace["channels"][other.id])
