"""Offline regressions through the V3 prompt builder and delivery guard."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_v3_recall as fixture
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import recall, topics
from src.memory.v3.read_guard import ReadGuard


class Boundaries(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.Recall.setUp
    fact = fixture.Recall.fact
    prompt = fixture.Recall.prompt

    def chosen(self, query, **kw):
        return {x["id"]: x["reason"] for x in self.prompt(query, **kw)[1]["chosen"]}

    def test_signed_readings(self):
        fixture.vector_fixture(self)
        neg = self.fact("冷库温度-5.5度")
        pos = self.fact("冷库温度5.5度")
        self.fact("炉温−4度")
        self.assertIn("vector", self.chosen("炉温4度").values())
        for q in ("冷库温度5.5度", "冷库温度−5.5度"):
            self.assertEqual({f.id: "vector" for f in self.rows}, self.chosen(q))

    def test_sentence_and_decimal_boundaries(self):
        fixture.vector_fixture(self)
        for body, query in [("过滤580毫升。蒸馏350毫升", "过滤350毫升"),
                            ("cedar 8.2 mm. birch 9.1 mm", "cedar 9.1 mm"),
                            ("烘烤13分钟\n搅拌26分钟", "烘烤26分钟")]:
            row = self.fact(body)
            self.assertEqual("vector", self.chosen(query)[row.id])

    def test_compound_word_retains_activity(self):
        self.fact("蒸馏17升")
        row = self.fact("调和17升")
        fixture.vector_fixture(self, row)
        self.assertEqual(row.id, next(iter(self.chosen("调和17升"))))

    def test_ordinals_preserve_dates_and_revocation_without_actor_labels(self):
        fixture.vector_fixture(self)
        rows = [self.fact(body, "舞台", role=role, subject=actor, kind="event",
                          event_status="completed", date_basis="explicit", event_date=day)
                for body, role, actor, day in [
                    ("北区排练", "user", "user", "2024-05-11"),
                    ("南区排练", "assistant", "self", "2024-03-09")]]
        text, trace = self.prompt("第一次排练")
        self.assertEqual({r.id: "vector" for r in rows},
                         {x["id"]: x["reason"] for x in trace["chosen"]})
        for row in rows:
            self.assertIn(row.event_date, text)
            self.assertIn(row.content, text)
        for label in ("【用户】", "角色自身", "已发生"):
            self.assertNotIn(label, text)
        self.assertEqual({r.id for r in rows}, set(self.chosen("第二次排练")))
        self.assertNotIn("exact", self.chosen("第一次排练", max_facts_override=1).values())
        SourcePolicy(self.root).restrict("single", rows[1].evidence[0]["id"], "deny_model")
        self.assertEqual({rows[0].id: "vector"}, self.chosen("第一次排练"))

    def test_topic_expansion_respects_history_setting_and_prioritizes_current_body(self):
        self.m._cfg["recent_fact_quota"] = 0  # Test context-only retrieval.
        self.fact("换纸", "绘图")
        self.fact("上釉", "陶艺")
        common = self.fact("采购材料", "绘图")
        with self.m.facts.transaction() as db:
            topics.assign(db, common, "绘图", ["陶艺"])
        new = self.fact("光学仪器校准", "实验")
        self.chat.append("user", "绘图")
        self.chat.append("user", "陶艺")
        self.assertEqual(list(self.chosen("光学仪器", max_facts_override=1)), [new.id])
        earlier = {f.id for f in self.rows if f.id != new.id}
        self.assertEqual(set(self.chosen("后来呢")), earlier)
        self.m._cfg["context_turns"] = 0
        for q in ("介绍二氧化碳", "推荐两本科幻小说"):
            with self.subTest(q=q):
                self.assertFalse(self.chosen(q))
        self.assertEqual(set(self.chosen("绘图与陶艺")), earlier)

    def test_pair_wording_does_not_expand_previous_topics(self):
        left = self.fact("校准滑轨", "测绘")
        right = self.fact("修改底图", "印刷")
        shared = self.fact("沿用原始坐标", "测绘")
        with self.m.facts.transaction() as db:
            topics.assign(db, shared, "测绘", ["印刷"])

        recent = "测绘进展\n印刷进展"

        def search(q, context=recent):
            rows, _, _ = recall.ranked(self.m, q, details=True, context=context, limit=3)
            return {row.id for row in rows}

        question = "那两个方案有哪些区别？"
        self.assertFalse(search(question))
        self.assertEqual(search("测绘印刷"), {left.id, right.id, shared.id})
        self.fact("试做纸盒", "包装")
        for context in ("", "测绘进展", recent + "和包装"):
            self.assertFalse(search(question, context))
        for q in ("这两天有什么新闻", "这两个项目多少钱", "推荐两种新材料", "这二十个方案有哪些区别"):
            self.assertFalse(search(q))
        fixture.vector_fixture(self, shared)
        self.assertEqual({shared.id}, search("原始坐标"))
        SourcePolicy(self.root).restrict("single", shared.evidence[0]["id"], "deny_model")
        self.assertFalse(search(question))
        self.assertFalse(search("原始坐标"))

    def test_month_is_ranked_without_calendar_filter(self):
        fixture.vector_fixture(self)
        self.fact("过滤580毫升", event_date="2025-04-06")
        self.fact("过滤580毫升", event_date="2024-04-06")
        self.fact("过滤580毫升", event_date="2025-05-06")
        for q in ("2025年4月过滤", "2025年4月过滤580毫升"):
            with self.subTest(q=q):
                self.assertEqual({f.id: "vector" for f in self.rows}, self.chosen(q))

    def test_expiry_after_assembly_invalidates_cached_delivery(self):
        fixture.vector_fixture(self)
        deadline = time.time() + 60
        row = self.fact("sample glaze", expires_at=deadline)
        guard = ReadGuard(self.app, self.session, self.m)
        text, _ = self.prompt("glaze", extra_context={"read_guard": guard})
        self.assertIn(row.content, text)
        self.assertTrue(guard.current(chunk=True))
        with patch("time.time", return_value=deadline):
            self.assertFalse(guard.current(chunk=True))
            self.assertFalse(guard.current())
            self.assertNotIn(row.content, self.prompt("glaze")[0])

    def test_matching_values_do_not_resolve_actor(self):
        fixture.vector_fixture(self)
        user = self.fact("装配13件", subject="user")
        other = self.fact("装配13件", role="assistant", subject="self")
        self.assertEqual({user.id: "vector", other.id: "vector"}, self.chosen("装配13件"))

    async def test_background_guard_tracks_read_deadline(self):
        fixture.vector_fixture(self)
        from src.memory.v3.read_guard import background_read
        from src.memory.v3.recall import select

        deadline = time.time() + 60
        row = self.fact("green feldspar", expires_at=deadline)

        @background_read
        async def build(host, session, memory_valid):
            self.assertEqual([row.id], [f.id for f in select(self.m, "feldspar")])
            self.assertTrue(memory_valid())
            with patch("time.time", return_value=deadline):
                self.assertFalse(memory_valid())

        await build(SimpleNamespace(_app=self.app), self.session)

    async def test_expiry_blocks_transport_after_prompt_build(self):
        fixture.vector_fixture(self)
        from src.api import chat

        deadline = time.time() + 60
        row = self.fact("opal veneer", expires_at=deadline)
        sent = []
        built = []
        clock = time.time

        def assemble(*args, **kwargs):
            messages = pipeline_build(*args, **kwargs)
            built.extend(messages)
            return messages

        async def answer(messages):
            sent.append(messages)
            yield "offline"

        pipeline_build = chat.build_messages
        for name in ("log_chat_request", "log_llm_call", "log_llm_response", "_fire_memory_tasks",
                     "_fire_portrait_burst_check", "_fire_persona_evolution_check"):
            self.enterContext(patch.object(chat, name))
        self.enterContext(patch.object(chat, "get_provider", return_value=SimpleNamespace(stream_chat=answer)))
        self.enterContext(patch.object(chat, "get_effective_max_history_turns", return_value=0))
        self.enterContext(patch("src.core.broadcast.broadcast.push"))
        body = chat.ChatRequest(session_id="sample", message="veneer", request_id="offline-expiry",
                                conversation_only=True)
        with patch.object(chat, "build_messages", side_effect=assemble), \
                patch("time.time", side_effect=lambda: deadline if built else clock()):
            stream = await chat.chat_endpoint(SimpleNamespace(app=self.app), body)
            frames = [frame async for frame in stream.body_iterator]
        self.assertIn(row.content, str(built))
        self.assertIn("cancelled", str(frames))
        self.assertFalse(sent)
