"""Use real temporary cursors with local, deterministic model outputs."""
import unittest
from datetime import date, timedelta
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.memory.conversation_store import ConversationStore
from src.memory.extraction_review import InvalidExtraction, parse_operations
from src.memory.long_term_store import LongTermStore
from src.memory.memory_manager import MemoryManager
from src.prompt.base import BuildContext
from src.prompt.segments.long_term_facts import LongTermFactsSegment


class ReconciliationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.chat = ConversationStore(self.root, max_turns=0)
        self.addCleanup(self.chat.close)
        self.session = SimpleNamespace(conversation_store=self.chat, profile_id="fixture")
        self.manager = MemoryManager("fixture", self.root, profile_memory_cfg={
            "enabled": True, "vector_enabled": False, "extraction_frequency": 1,
        })
        self.model = self.enterContext(patch.object(self.manager, "_extract_facts_llm", new_callable=AsyncMock))
        self.app = SimpleNamespace(state=SimpleNamespace(memory_managers={"fixture":self.manager}))

    async def run_once(self, ops):
        self.model.return_value = ops
        await self.manager.auto_extract({"single":self.chat}, {}, self.app, first_message=("single", 1))
        self.store = LongTermStore(self.root)
        return self.store.get_all()

    def audit(self):
        return self.store.curation_snapshot()[-1]["extraction"]

    def recall(self, text):
        result = LongTermFactsSegment().build(BuildContext(self.session, {}, self.chat, text,
                                                         extras={"app":self.app}))
        return result.messages[0]["content"]

    async def test_single_rejection_isolated_and_retry_uses_unchanged_evidence(self):
        self.chat.append("user", "昨天是第一次去办公室。")
        good = {"op":"add", "kind":"experience", "date_basis":"relative",
                "occurred_from":(date.today() - timedelta(days=1)).isoformat(),
                "content":"昨天第一次去办公室", "category":"career", "evidence":["single:1"]}
        items = await self.run_once([dict(good, occurred_from="2026-02-30"), good])
        self.assertEqual(len(items), 1)
        self.assertEqual(self.store.source_cursors(), {"single":1})
        self.assertEqual(self.audit()["latest"]["failed"], 1)
        pending, = self.audit()["pending"]
        self.chat.append("user", "我喜欢歌曲《明天会更好》。")
        items = await self.run_once([{"op":"add", "content":"喜欢歌曲《明天会更好》",
                                      "category":"music", "evidence":["single:2"]}])
        self.assertEqual([x.category for x in items], ["career", "music"])
        self.model.return_value = [good]
        self.assertTrue(await self.manager.retry_deferred(self.session, {}, self.app, pending))
        self.assertFalse(await self.manager.retry_deferred(self.session, {}, self.app, pending))
        self.assertEqual(self.store.source_cursors(), {"single":2})
        self.assertEqual(self.store.count(), 2)

    async def test_null_and_unknown_operation_cannot_block_valid_siblings(self):
        self.chat.append("user", "学习代数")
        ops = parse_operations('[null,{"op":"unknown"}]')
        items = await self.run_once(ops + [{"op":"add", "category":"education",
            "content":"学习代数", "evidence":["single:1"]}])
        self.assertEqual(items[0].category, "education")
        self.assertEqual(self.audit()["latest"]["failed"], 2)
        self.chat.delete_by_id(1)
        for key in self.audit()["pending"]:
            self.assertFalse(await self.manager.retry_deferred(self.session, {}, self.app, key))

    async def test_subject_does_not_relabel_the_original_speaker(self):
        self.chat.append("assistant", "以后我就叫你小树。")
        own = {"op":"add","subject":"self","category":"relationship",
               "content":"我喜欢叫对方小树", "evidence":["single:1"]}
        items = await self.run_once([own,dict(own, subject="user"),dict(own, subject="shared")])
        self.assertEqual([f.subject for f in items], ["self", "user", "shared"])
        self.assertTrue(all(f.character_only for f in items))
        self.assertEqual(self.audit()["latest"]["failed"], 0)
        self.chat.append("user", "喜欢这个昵称")
        self.chat.append("assistant", "说定啦")
        items = await self.run_once([dict(own, subject="shared",kind="experience",
                                    content="双方商量确定昵称", evidence=["single:2","single:3"])])
        self.assertEqual(items[-1].subject, "shared")
        self.assertFalse(items[-1].character_only)

    async def test_same_snapshot_confirm_update_conflict_and_relationships(self):
        self.chat.append("user","学习课程")
        a = {"op":"add", "category":"education", "content":"学习课程", "evidence":["single:1"]}
        first, = await self.run_once([a])
        self.chat.append("user","课程进入第二阶段")
        self.chat.append("user","对")
        op = dict(a, op="update", fact_id=first.id, expected_version=1, evidence=["single:2"],
                  content="课程进入第二阶段", category="academic_research")
        current, = await self.run_once([op, dict(op, op="confirm", evidence=["single:3"])])
        self.assertEqual(current.record_version, 2)
        self.assertEqual([e["id"] for e in current.evidence], [2,3])
        self.chat.append("user","课程开始我又回学校了")
        op = dict(op, expected_version=2, evidence=["single:4"])
        current, other = await self.run_once([op,dict(op,content="冲突"),
                             dict(a,content="再次回到学校",related_ids=[first.id],evidence=["single:4"])])
        self.assertEqual(current.record_version,2)
        self.assertEqual(other.related_ids,[first.id])
        self.assertEqual(self.audit()["latest"]["failed"],1)

    async def test_malformed_response_replans_then_parks_network_errors_never_advance(self):
        self.chat.append("user","test")
        self.model.side_effect = RuntimeError("offline")
        for _ in range(3):
            await self.run_once([])
        self.assertEqual(self.store.source_cursors(), {"single":0})
        self.model.side_effect = InvalidExtraction("invalid json")
        for _ in range(3):
            await self.run_once([])
        self.assertEqual(self.store.source_cursors(), {"single":1})
        self.assertEqual(len(self.audit()["pending"]), 1)
        self.chat.append("user","后续对话")
        self.model.side_effect = None
        await self.run_once([{"op":"add","category":"health","content":"后续对话","evidence":["single:2"]}])
        self.assertEqual(self.store.get_all()[0].category, "health")

    async def test_stale_retry_gets_current_candidate_not_a_forced_version(self):
        self.chat.append("user", "first name")
        first, = await self.run_once([dict(op="add",content="first name",evidence=["single:1"])])
        self.chat.append("user", "first name change")
        change = dict(op="update", fact_id=first.id, expected_version=1,
                      content="second label", evidence=["single:2"])
        current, = await self.run_once([change])
        self.assertEqual(current.record_version, 2)
        self.chat.append("user", "second label")
        keep = dict(op="add", content="other report", evidence=["single:3"])
        stale = dict(change,content="unsafe overwrite",evidence=["single:3"])
        items = await self.run_once([stale, keep])
        self.assertEqual([f.content for f in items], ["second label", "other report"])
        key, = self.audit()["pending"]
        seen = []
        async def decide(rows, profile, app, *, candidates):
            seen.extend((c.id,c.record_version) for c in candidates)
            return [dict(change,content="model reconsidered",expected_version=2,evidence=["single:3"])]
        self.model.side_effect = decide
        with patch.object(self.manager, "choose_extraction_candidates", return_value=[]):
            self.assertTrue(await self.manager.retry_deferred(self.session, {}, self.app, key))
        self.assertEqual(seen,[(first.id,2)])
        self.assertEqual(self.store.get_by_id(first.id).content, "model reconsidered")
        self.assertEqual(self.store.get_by_id(first.id).record_version,3)
        self.assertFalse(self.audit()["pending"])
        self.assertEqual(self.store.source_cursors(), {"single":3})

    async def test_historical_event_and_overdue_plan_are_distinct(self):
        self.chat.append("user","有场面试，但没有说结果。另外一个面试去了。")
        plan = {"op":"add","kind":"event","event_date":"2025-01-15",
                "content":"面试计划", "event_status":"planned", "evidence":["single:1"]}
        a,b = await self.run_once([plan,dict(plan, content="面试已去", event_status="completed")])
        self.assertEqual((a.status_on(),b.status_on()),("unconfirmed","completed"))
        self.assertEqual(len(self.store.get_active()),2)
        self.assertIn("结果未确认",self.recall("面试"))
        self.assertIn("已发生",self.recall("面试"))

    async def test_three_unpinned_experiences_and_one_pin_reach_chat(self):
        ops = []
        for n in range(1,4):
            mid = self.chat.append("user",f"参加第{n}次读书会")
            ops.append({"op":"add","kind":"experience","content":f"读书会第{n}次",
                        "evidence":[f"single:{mid}"]})
        await self.run_once(ops)
        pin = self.manager.facts.add("一直置顶")
        self.manager.facts.update(pin.id, pinned=True)
        text = self.recall("读书会")
        self.assertEqual(text.count("读书会第"),3)
        self.assertIn("一直置顶",text)
