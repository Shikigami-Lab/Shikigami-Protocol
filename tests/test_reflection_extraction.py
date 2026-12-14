"""Private thought streams are inputs, not chat turns or direct fact decisions."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from src.api.memory import get_fact_evidence
from src.core import daily_memory_job
from src.core.user_portrait import _get_facts_text
from src.memory.conversation_store import ConversationStore
from src.memory.memory_manager import MemoryManager
from src.memory.reflection_history import ReflectionHistory


def own(text="I like marine fossils", ref="reflection:1", **kw):
    return dict(op="add",subject="self",kind="stable",content=text, evidence=[ref]) | kw


class ThoughtExtraction(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch("src.memory.memory_manager.log_memory_startup"))
        self.enterContext(patch("src.config.profile_loader.ProfileLoader.load",return_value={}))
        self.store = ConversationStore(self.root,max_turns=0)
        self.addCleanup(self.store.close)
        self.session = SimpleNamespace(profile_id="test",storage_root=self.root,conversation_store=self.store)
        self.calls = []
        self.answers = []
        self.preset = {"model":"mock"}
        config = SimpleNamespace(memory={},get_active_llm_preset=lambda:self.preset,
                                 get_llm_preset=lambda _:self.preset)
        self.app = SimpleNamespace(state=SimpleNamespace(config=config, memory_managers={},
            session_manager=SimpleNamespace(get_by_id=lambda _:self.session)))
        self.restart()
        self.enterContext(patch("src.llm.registry.get_provider",return_value=SimpleNamespace(stream_chat=self.stream)))
        for name in ("log_secondary_llm_call","log_secondary_llm_response"):
            self.enterContext(patch("src.utils.debug_logger."+name))

    def restart(self, enabled=True):
        self.manager = MemoryManager("test",self.root,profile_memory_cfg={
            "enabled": True, "reflection_history_enabled": enabled, "extraction_frequency": 1,
            "daily_curation_enabled": True})
        self.app.state.memory_managers["test"] = self.manager

    async def stream(self, messages):
        self.calls.append(messages)
        result = self.answers.pop(0)
        if callable(result):
            result = result()
        yield json.dumps(result) if not isinstance(result,str) else result

    async def chat(self, text="Good morning."):
        key = self.store.append("user", text)
        self.store.append("assistant", "Hello.")
        await self.manager.auto_extract({"single":self.store},{}, self.app,first_message=("single",key))

    async def test_new_thought_and_retry_have_independent_evidence(self):
        self.manager.reflections.append("I like marine fossils", 1700000000.)
        self.answers.append([own(),own("a guess",subject="user"),own("shared guess",subject="shared")])
        await self.chat()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(len(self.store.get_recent()),2)
        facts = self.manager.facts
        self.assertEqual(facts.source_cursors(),{"single":2,"reflection":1})
        record, = facts.get_all()
        self.assertEqual((record.subject,record.source),("self","reflection"))
        self.assertIn("自省",record.contextual_content())
        self.assertNotIn("fossils", _get_facts_text(self.root))
        self.assertEqual(len(facts.curation_snapshot()[-1]["extraction"]["pending"]),2)
        res = await get_fact_evidence("test",record.id,SimpleNamespace(app=self.app))
        self.assertEqual(res["items"][0]["content"],"I like marine fossils")
        self.assertEqual(res["items"][0]["source"],"reflection")

    async def test_reopen_then_update_same_memory_without_replaying_thoughts(self):
        self.manager.reflections.append("Once I studied fossils",1700000000.)
        self.answers.append([own()])
        await self.chat()
        f, = self.manager.facts.get_all()
        self.restart()
        self.manager.reflections.append("I prefer minerals over fossils",1700000010.)
        self.answers.append([own("I prefer minerals", "reflection:2",op="update",fact_id=f.id,expected_version=1)])
        await self.chat("I washed a cup")
        latest, = self.manager.facts.get_all()
        self.assertEqual((latest.id,latest.record_version,latest.content),(f.id,2,"I prefer minerals"))
        self.assertNotIn("Once I studied",self.calls[1][-1]["content"])
        self.assertIn(f.id,self.calls[1][-1]["content"])
        self.assertEqual(self.manager.facts.source_cursors(),{"reflection":2,"single":4})

    async def test_daily_thoughts_without_dialogue(self):
        self.manager.reflections.append("I like marine fossils",1700000000.)
        self.answers.append({"operations":[own()]})
        await daily_memory_job._run_daily_curation(self.session,"2026-01-01",self.app)
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.manager.facts.source_cursors(),{"reflection":1})
        self.assertEqual(self.manager.facts.count(),1)
        daily = self.manager.facts.curation_status()["daily"]
        self.assertEqual((daily["dialogue_messages"],daily["dialogue_slices"],daily["reflection_count"]), (0,0,1))
        self.assertEqual(self.store.memory_tail_id(),0)
        await daily_memory_job._run_daily_curation(self.session,"2026-01-01",self.app)
        self.assertEqual(len(self.calls),1)

    async def test_new_thought_in_flight_is_retained_and_unrelated_chat_intact(self):
        def during():
            self.manager.reflections.append("A new interest",1700000002.)
            return []
        self.manager.reflections.append("Earlier",1700000000.)
        self.answers.extend([during,[]])
        await self.chat()
        self.assertEqual(self.manager.facts.source_cursors()["reflection"],1)
        await self.chat()
        self.assertEqual(self.manager.facts.source_cursors()["reflection"],2)
        self.assertIn("A new interest",self.calls[1][1]["content"])
        self.assertNotIn("Earlier",self.calls[1][1]["content"])

    async def test_turning_off_during_call_discards_output(self):
        self.manager.reflections.append("Original thought",1700000000.)
        def disable():
            self.restart(False)
            return [own()]
        self.answers.append(disable)
        await self.chat()
        self.assertFalse(self.manager.facts.get_all())
        self.assertFalse(self.manager.facts.source_cursors())

    async def test_disabled_sources_and_isolated_profiles(self):
        self.manager.reflections.append("Unspoken",1700000000.)
        self.assertFalse(ReflectionHistory(Path(self.root)/"other").pending(0))
        self.assertNotIn("reflection",self.manager.with_reflections({"group:x":self.store}))
        self.restart(False)
        self.answers.append([])
        await self.chat()
        self.assertNotIn("Unspoken",self.calls[-1][1]["content"])
        self.assertEqual(self.manager.facts.source_cursors(),{"single":2})

    async def test_failure_does_not_advance_cursor(self):
        self.manager.reflections.append("Unspoken",1700000000.)
        self.answers.extend(["[LLM Error: offline]",[own()]])
        await self.chat()
        self.assertFalse(self.manager.facts.source_cursors().get("reflection"))
        await self.chat()
        self.assertIn("Unspoken",self.calls[-1][1]["content"])
        self.assertEqual(self.manager.facts.source_cursors()["reflection"],1)

    async def test_ambiguous_update_cannot_turn_thought_into_user_evidence(self):
        self.answers.append([dict(op="add",content="tea",subject="user",evidence=["single:1"])])
        await self.chat("tea")
        original, = self.manager.facts.get_all()
        self.manager.reflections.append("Maybe they prefer coffee",1700000000.)
        self.answers.append([own("coffee",op="update",fact_id=original.id),
                             own("coffee",op="confirm",fact_id=original.id),
                             own("I prefer tea")])
        await self.chat("tea")
        unchanged = self.manager.facts.get_by_id(original.id)
        self.assertEqual(unchanged,original)
        self.assertEqual(self.manager.facts.count(),2)
        self.assertEqual(len(self.manager.facts.curation_snapshot()[-1]["extraction"]["pending"]),2)

    async def test_manual_retry_keeps_source_and_cursor(self):
        self.manager.reflections.append("shells",1700000000.)
        self.answers.extend([[own(subject="user")],[own("I collect shells")]])
        await self.chat()
        key, = self.manager.facts.curation_snapshot()[-1]["extraction"]["pending"]
        before = self.manager.facts.source_cursors()
        self.assertTrue(await self.manager.retry_deferred(self.session,{},self.app,key))
        self.assertEqual(before,self.manager.facts.source_cursors())
        self.assertEqual(self.manager.facts.get_all()[0].subject,"self")

    async def test_default_off_and_override(self):
        for global_setting,local,expected in [(False,None,False),(True,None,True),(True,False,False),(False,True,True)]:
            manager=MemoryManager("test",self.root,profile_memory_cfg={"reflection_history_enabled":local},
                                  app_memory_cfg={"enabled":True,"reflection_history_enabled":global_setting})
            self.assertEqual(manager.collects_reflections,expected)

    async def test_private_thought_not_sent_to_vector_query(self):
        from unittest.mock import Mock
        from src.memory.long_term_store import LongTermFact
        self.manager.vectors = Mock()
        self.manager.vectors.is_available.return_value = True
        self.manager.reflections.append("private-fossil-thought",1700000000.)
        rows = self.manager.reflections.pending(0)
        prior = [LongTermFact("fossil",subject="self",is_manual=False,source="auto")]
        with patch("src.memory.memory_manager.search_vectors",return_value=[]) as search:
            self.assertEqual(await self.manager.choose_extraction_candidates(prior, rows),prior)
            search.assert_not_called()
            rows.append(dict(source="single",id=1,role="user",content="hello"))
            await self.manager.choose_extraction_candidates(prior,rows)
            self.assertEqual(search.call_args.args[1],"hello")

    async def test_bounded_pending_and_same_timestamp(self):
        for i in range(80):
            self.manager.reflections.append(str(i),1700000000.)
        self.manager.reflections.append("79",1700000000.)
        self.answers.extend([[],[]])
        await self.chat()
        self.assertEqual(self.manager.facts.source_cursors()["reflection"],64)
        await self.chat()
        self.assertEqual(self.manager.facts.source_cursors()["reflection"],80)
