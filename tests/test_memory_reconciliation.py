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
        text = self.recall("面试")
        for fact in (a, b):
            self.assertIn(fact.content, text)
        self.assertEqual(text.count(plan["event_date"]), 2)
        self.assertNotIn("结果未确认", text)
        self.assertNotIn("已发生", text)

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

    async def test_carry_previous_changes_across_restart_even_without_matching_words(self):
        self.chat.append("user","I plan to practice scales every morning.")
        first, = await self.run_once([dict(op="add",content="Daily piano practice",category="music",
                                           evidence=["single:1"])])
        for n in range(22):
            self.manager.facts.add("second attempt number " + str(n), source="auto")
        self.manager = MemoryManager("fixture", self.root, profile_memory_cfg={
            "enabled":True, "extraction_frequency":1, "vector_enabled":False})
        self.model = self.enterContext(patch.object(self.manager, "_extract_facts_llm", new_callable=AsyncMock))
        self.chat.append("user","Second attempt.")
        items = await self.run_once([dict(op="update",fact_id=first.id,expected_version=1,
                                     content="Daily piano practice, second session", evidence=["single:2"])])
        candidates = self.model.call_args.kwargs["candidates"]
        self.assertEqual(len({f.id for f in candidates}), 16)
        self.assertIn(first.id, [f.id for f in candidates])
        self.assertEqual(len(items), 23)
        self.assertEqual(items[0].record_version, 2)
        self.manager.facts.update(first.id, pinned=True)
        self.chat.append("user","Again.")
        await self.run_once([])
        self.assertNotIn(first.id,[x.id for x in self.model.call_args.kwargs["candidates"]])

    async def test_automatic_review_runs_inside_next_request_and_survives_ordinary_commit(self):
        self.chat.append("user","The rehearsal is at Hall A.")
        first, = await self.run_once([dict(op="add",content="Hall A rehearsal",evidence=["single:1"])])
        self.chat.append("user","Rehearsal moved to Hall B.")
        change = dict(op="update",fact_id=first.id,content="Hall B rehearsal",expected_version=1)
        await self.run_once([change])
        key, = self.audit()["pending"]
        self.chat.append("user","Coffee without sugar.")
        await self.run_once([dict(change,evidence=["single:2"],retry_id="R1"),
                             dict(op="add",content="Unsweetened coffee",evidence=["single:3"])])
        kw = self.model.call_args.kwargs
        self.assertIn(first.id,[f.id for f in kw["candidates"]])
        self.assertEqual(kw["review"].key,key)
        self.assertEqual(self.model.await_count,3)
        self.assertFalse(self.audit()["pending"])
        self.assertEqual(self.store.get_by_id(first.id).content,"Hall B rehearsal")
        self.assertEqual(self.store.source_cursors()["single"],3)
        self.assertEqual(self.store.count(),2)

    async def test_ignored_review_is_not_repeated_and_never_consumes_new_evidence(self):
        self.chat.append("user","My old plan.")
        await self.run_once([dict(op="add",content="My plan")])
        key, = self.audit()["pending"]
        self.chat.append("user","A different subject.")
        await self.run_once([dict(op="add",content="Unrelated",evidence=["single:2"],retry_id="R1")])
        self.assertEqual(self.model.call_args.kwargs["review"].key,key)
        self.assertEqual(self.store.count(),0)
        self.assertIn(key,self.audit()["pending"])
        self.chat.append("user","Some more news.")
        await self.run_once([])
        self.assertIsNone(self.model.call_args.kwargs.get("review"))
        self.assertEqual(self.audit()["pending"][key]["attempts"],2)
        self.assertEqual(self.store.source_cursors()["single"],3)

    async def test_deleted_retry_source_is_never_injected_or_applied(self):
        message = self.chat.append("user", "Private former address")
        await self.run_once([dict(op="add", content="missing reference")])
        self.chat.delete_by_id(message)
        self.chat.append("user", "Unrelated news")
        await self.run_once([])
        self.assertIsNone(self.model.call_args.kwargs.get("review"))
        self.assertEqual(self.store.count(), 0)
        self.assertEqual(len(self.audit()["pending"]), 1)

    async def test_changed_review_source_does_not_block_independent_work(self):
        mid = self.chat.append("user", "A previously expressed preference")
        await self.run_once([dict(op="add", content="proposed")])
        self.chat.append("user", "Another preference")
        async def decide(*args, review, **kw):
            self.chat.delete_by_id(mid)
            return [dict(op="add", evidence=["single:1"], content="deleted proposal", retry_id=review.token),
                    dict(op="add", evidence=["single:2"], content="Independent preference")]
        self.model.side_effect = decide
        item, = await self.run_once([])
        self.assertEqual(item.content, "Independent preference")
        self.assertEqual(len(self.audit()["pending"]), 1)

    async def test_review_cannot_redirect_to_a_different_record(self):
        self.chat.append("user", "Studio and orchestra")
        a,b = await self.run_once([dict(op="add", content=text, evidence=["single:1"])
                                    for text in ("Studio", "Orchestra")])
        self.chat.append("user", "The studio moved")
        await self.run_once([dict(op="update", fact_id=a.id, content="new studio")])
        self.chat.append("user", "Other news")
        await self.run_once([dict(op="update", fact_id=b.id, content="wrong record",
                                  evidence=["single:2"], retry_id="R1")])
        self.assertEqual(self.store.get_by_id(b.id).content,"Orchestra")
        self.assertEqual(len(self.audit()["pending"]), 1)

    async def test_revoked_group_material_is_not_reoffered(self):
        group = ConversationStore(self.root + "/other", max_turns=0)
        self.addCleanup(group.close)
        membership = {"other"}
        self.app.state.group_manager = SimpleNamespace(get_group_ids_for_profile=lambda _: membership)
        group.append("user", "Private group statement")
        src = {"group:other":group}
        self.model.return_value = [dict(op="add",content="Missing evidence")]
        await self.manager.auto_extract(src, {}, self.app, first_message=("group:other",1))
        membership.clear()
        self.chat.append("user","Separate topic")
        self.model.return_value = []
        await self.manager.auto_extract({**src, "single":self.chat}, {}, self.app, first_message=("single",1))
        self.assertEqual(self.model.await_count,2)
        self.assertIsNone(self.model.call_args.kwargs.get("review"))

    async def test_current_version_wins_when_retry_and_new_update_overlap(self):
        self.chat.append("user","First venue")
        f, = await self.run_once([dict(op="add",content="First venue",evidence=["single:1"])])
        self.chat.append("user","Moved to a second venue")
        await self.run_once([dict(op="update",fact_id=f.id,content="Second venue")])
        self.chat.append("user","It finally moved to the third venue")
        fresh = dict(op="update",fact_id=f.id,content="Third venue",evidence=["single:3"])
        await self.run_once([dict(fresh,content="Second venue",evidence=["single:2"],retry_id="R1"),fresh])
        self.assertEqual(self.store.get_by_id(f.id).content,"Third venue")
        self.assertEqual(self.store.get_by_id(f.id).record_version,2)
        self.assertEqual(len(self.audit()["pending"]),1)

    async def test_unoffered_review_cannot_write_and_null_field_is_ordinary(self):
        self.chat.append("user","Observation")
        op = dict(op="add", content="Unmarked", evidence=["single:1"])
        items = await self.run_once([dict(op, retry_id="other"),dict(op, retry_id=None)])
        self.assertEqual(len(items),1)
        self.assertEqual(self.audit()["latest"]["failed"],1)
        self.assertEqual(len(self.audit()["pending"]),1)
