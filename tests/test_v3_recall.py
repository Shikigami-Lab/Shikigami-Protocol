"""Synthetic V3 stores, real prompt assembly and an offline chat transport."""
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from src.core.session import Session
from src.core.topics.base import TopicSourceContext
from src.core.topics.sources.user_life import UserLifeTopicSource
from src.memory import source_guard
from src.memory.engine import EngineRegistry
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import LongTermFact
from src.memory.memory_manager import MemoryManager
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import topics
from src.memory.v3.store import save_facts
from src.prompt import pipeline
from src.prompt.base import ReflectionBuildContext
from src.prompt.segment_config import SegmentConfig, SegmentMeta


class Recall(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "profiles" / "sample"
        self.session = Session("sample", "sample", "Sample", str(self.root))
        self.addCleanup(self.session.shutdown)
        self.chat = self.session.conversation_store
        registry = EngineRegistry(self.root, "sample")
        registry.activate(registry.ensure(), "v3", "d"*32)
        cfg = dict(enabled=True, vector_enabled=False, day_summary_enabled=True, recall_budget=300)
        self.m = MemoryManager("sample", str(self.root), cfg)
        self.addCleanup(self.m.shutdown)
        self.card = {"memory_config": cfg}
        self.app = NS(state=NS(memory_managers={"sample": self.m},
            session_manager=NS(get_by_id=lambda _: self.session),
            config=NS(get_memory_config=lambda: cfg, get_active_llm_preset=lambda: dict(
                model="fixture", api_key="stub", base_url="https://unit.invalid/v1"))))
        self.enterContext(patch("src.config.profile_loader.ProfileLoader.load", return_value=self.card))
        self.segments = SegmentConfig()
        self.enterContext(patch.object(pipeline, "_segment_instances", {}))
        self.enterContext(patch("src.memory.recall_service.get_locale", return_value="zh"))
        self.enterContext(patch.object(pipeline, "load_segment_config", return_value=self.segments))
        self.enterContext(patch.object(pipeline, "get_registered", return_value=[
            cls for cls in pipeline.get_registered()
            if cls.segment_id in ("memory_directory", "long_term_facts", "mid_term_memory")]))
        self.rows = []

    def fact(self, text, topic="Paper", role="user", **kw):
        mid = self.chat.append(role, text)
        ref = dict(source="single", id=mid, speaker_role=role, content_hash=message_hash(text),
                   timestamp=self.chat.get_memory_source_message(mid)["timestamp"],
                   start_char=0, end_char=len(text), quote_hash=message_hash(text))
        f = LongTermFact(text, id=f"f_{mid}", is_manual=False, evidence=[ref],
                         source=kw.pop("source", "auto"), kind=kw.pop("kind", "stable"),
                         timeline={"id": f"e_{mid}", "topic": topic}, **kw)
        self.rows.append(f)
        with self.m.facts.transaction() as db:
            topics.assign(db, f, topic, [])
            save_facts(db, self.rows)
        self.chat.reset_context()
        return f

    def save(self):
        with self.m.facts.transaction() as db:
            save_facts(db, self.rows)

    def prompt(self, q, **kw):
        extras = {}
        messages = pipeline.build_messages(self.session, q, self.chat, app=self.app, out_extras=extras, **kw)
        return "\n".join(m["content"] for m in messages if m["role"] == "system"), extras.get("memory_trace", {})

    def reflect(self, q):
        from src.core import reflection
        from src.prompt.segments.reflection.memory_facts import ReflectionMemoryFactsSegment
        ctx = ReflectionBuildContext("sample", self.card, [{"role": "user", "content": q}],
            None, None, None, "Sample", "", None, None, [], None, None,
            app=self.app, memory_manager=self.m, session=self.session)
        with patch("src.prompt.registry.get_registered", return_value=[ReflectionMemoryFactsSegment]), \
                patch.object(reflection, "load_segment_config", return_value=self.segments):
            messages = reflection.build_reflection_messages("sample", ctx)
            self.reflection_trace = getattr(ctx, "memory_trace", {})
            return messages[0]["content"]

    def test_recent_slots_and_vector_quota_only_promote_relevant_candidates(self):
        import time
        from src.memory.v3.recall import ranked
        old = self.fact("ceramic bowl", updated_at=time.time()-86400*9)
        new = self.fact("ceramic vase with blue patterns", updated_at=time.time()-200)
        other = self.fact("windmill", topic="Wind")
        self.m._cfg.update(recent_days=2,recent_fact_quota=1,semantic_fact_quota=0,vector_enabled=True)
        with patch("src.memory.v3.vectors.recall_hits",return_value=([other.id], [])) as call:
            rows,_,trace = ranked(self.m,"ceramic",limit=1,details=True)
            self.assertEqual(rows[0].id,new.id)
            self.assertEqual(trace['channels'][new.id]['recent'],1)
            call.assert_not_called()
            self.m._cfg.update(recent_fact_quota=0,semantic_fact_quota=1)
            rows,_,trace = ranked(self.m,"zephyr",limit=3,details=True)
            self.assertEqual([row.id for row in rows],[other.id])
            self.assertNotIn('recent',trace['channels'][other.id])

    async def test_tools_off_chat_transport_and_group_isolation(self):
        from src.api import chat
        self.fact("Lattice folds use cobalt ink.")
        jobs = [dict(id="j", topic="Paper")]
        self.app.state.memory_commitments = NS(active=lambda *_: jobs)
        self.assertNotIn("委托", self.prompt("你好")[0])
        self.assertNotIn("委托", self.reflect("Paper"))
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: True)
        self.assertIn("委托", self.prompt("你好")[0])
        self.assertIn("委托", self.reflect("Paper"))
        self.app.state.agent_runtime = None
        self.assertNotIn("cobalt", self.prompt("你好")[0])
        self.assertEqual("", self.prompt("lattice", current_group_id="synthetic")[0])
        with SourcePolicy.for_session(self.session).snapshot("group:synthetic").capture():
            self.assertEqual("", self.prompt("lattice")[0])
        captured = []

        async def answer(messages):
            captured.append(messages)
            yield "OK"

        for name in ("log_chat_request", "log_llm_call", "log_llm_response", "_fire_memory_tasks",
                     "_fire_portrait_burst_check", "_fire_persona_evolution_check"):
            self.enterContext(patch.object(chat, name))
        self.enterContext(patch.object(chat, "get_provider", return_value=NS(stream_chat=answer)))
        self.enterContext(patch.object(chat, "get_effective_max_history_turns", return_value=4))
        self.enterContext(patch("src.core.broadcast.broadcast.push"))
        body = chat.ChatRequest(session_id="sample", message="lattice", request_id="sample-1", conversation_only=True)
        stream = await chat.chat_endpoint(NS(app=self.app), body)
        frames = [frame async for frame in stream.body_iterator]
        self.assertTrue(captured, frames)
        self.assertIn("cobalt", str(captured))
        self.assertIn("Paper", str(captured))
        self.app.state.agent_runtime = NS(tools_allowed=lambda _: True)
        jobs[0]["status"] = "revoked"
        self.assertNotIn("委托", self.prompt("你好")[0])

    async def test_chat_remote_embedding_works_without_chat_tools_or_leaking_into_preview(self):
        from src.api import chat
        import threading
        fact=self.fact("Lattice folds use cobalt ink.")
        self.m._cfg["vector_enabled"]=True
        self.m.v3_vector_policy=lambda **kw:None
        thread=threading.get_ident()
        dispatched=[]
        captured=[]

        def remote(manager,query,active,**kw):
            dispatched.append((query,kw.get("allow_remote"),threading.get_ident()!=thread))
            return [fact.id],[]

        async def answer(messages):
            captured.append(messages)
            yield "OK"

        for name in ("log_chat_request","log_llm_call","log_llm_response","_fire_memory_tasks",
                     "_fire_portrait_burst_check","_fire_persona_evolution_check"):
            self.enterContext(patch.object(chat,name))
        self.enterContext(patch.object(chat,"get_provider",return_value=NS(stream_chat=answer)))
        self.enterContext(patch.object(chat,"get_effective_max_history_turns",return_value=0))
        self.enterContext(patch("src.core.broadcast.broadcast.push"))
        with patch("src.memory.v3.vectors.recall_hits",side_effect=remote):
            self.prompt("pigment",extra_context={"local_preview":True})
            self.assertEqual(dispatched,[])
            body=chat.ChatRequest(session_id="sample",message="pigment",request_id="sample-remote",conversation_only=True)
            stream=await chat.chat_endpoint(NS(app=self.app),body)
            frames=[frame async for frame in stream.body_iterator]
        self.assertEqual(dispatched,[("pigment",True,True)],frames)
        self.assertIn("cobalt",str(captured))

    def _consolidate_folds(self):
        a, b = [self.fact(f"Crane fold {n} mm", kind="event", event_status="completed",
                          event_date=f"2022-03-0{i}") for i, n in enumerate((37, 51), 1)]
        with self.m.facts.transaction() as db:
            topics.consolidate(db, self.rows, [a.id, b.id], "Fold lengths increased.")
            for f in self.rows:
                f.versions.append(f.snapshot())
                f.archived, f.archive_reason = True, "consolidated"
            save_facts(db, self.rows)
            return topics.directory(db)[0]["id"]

    def test_semantic_summary_with_unrelated_active_fact_uses_one_query_embedding(self):
        from src.memory.v3 import vectors
        tid = self._consolidate_folds()
        self.fact("Copper rivet", "Hardware")
        self.m._cfg.update(vector_enabled=True, embedding=dict(provider="local", local_model="fixture"))
        with patch.object(vectors, "_local") as local:
            embed = local.return_value.embed
            similar = {"momentum", "Fold lengths increased.", "Steady acceleration", "Motion"}
            embed.side_effect = lambda texts: [[1, 0] if t in similar else [0, 1] for t in texts]
            self.assertEqual(vectors.sync(self.m)["status"], "ready")
            embed.reset_mock()
            text, trace = self.prompt("momentum")
            embed.assert_called_once_with(["momentum"])
            self.assertIn("Fold lengths increased.", text)
            self.assertEqual(trace["summaries"], [tid])
            self.assertNotIn("Copper rivet", text)
            self.assertNotIn("Crane fold", text)

            direct = self.fact("Steady acceleration", "Dynamics")
            topical = self.fact("Glider", "Motion")
            self.assertEqual(vectors.sync(self.m)["status"], "ready")
            embed.reset_mock()
            text, trace = self.prompt("momentum")
            embed.assert_called_once_with(["momentum"])
            self.assertIn("Fold lengths increased.", text)
            self.assertIn(direct.content, text)
            self.assertNotIn(topical.content, text)
            self.assertEqual(trace["reasons"][direct.id], "vector")
            self.assertNotIn(topical.id, trace["reasons"])
            self.assertNotIn("Copper rivet", text)

            # Revoke without reindexing. Stale summary vectors must not revive the text.
            SourcePolicy(self.root).restrict("single", 1, "deny_model")
            embed.reset_mock()
            text, trace = self.prompt("momentum")
            embed.assert_called_once_with(["momentum"])
            self.assertNotIn("Fold lengths increased.", text)
            self.assertNotIn(tid, trace["summaries"])
            self.assertIn(direct.content, text)

    def test_summary_then_exact_detail_and_revoked_source(self):
        tid = self._consolidate_folds()
        text, trace = self.prompt("Paper")
        self.assertIn("lengths increased", text)
        self.assertNotIn("37 mm", text)
        self.assertTrue(trace["summaries"])
        self.assertIn("lengths increased", self.reflect("Paper"))
        self.assertTrue(self.reflection_trace.get("summaries"))
        self.assertNotIn("Paper", str(self.reflection_trace))
        self.assertIn("lengths increased", self.prompt("lengths")[0])
        self.m._cfg["vector_enabled"] = True
        with patch("src.memory.v3.vectors.recall_hits", return_value=([], [tid])):
            self.assertIn("lengths increased", self.prompt("momentum")[0])
        self.m._cfg["vector_enabled"] = False
        self.assertIn("37 mm", self.prompt("2022-03-01")[0])
        self.assertIn("51 mm", self.prompt("Paper 51mm")[0])
        SourcePolicy(self.root).restrict("single", 1, "deny_model")
        self.assertNotIn("lengths increased", self.prompt("Paper")[0])
        self.assertNotIn("lengths increased", self.reflect("Paper"))
        self.assertNotIn("37 mm", self.prompt("2022-03-01")[0])

    def test_context_graph_and_event_dedup(self):
        seed = self.fact("Mint pigment")
        peer = self.fact("Burnisher", "Tools")
        far = self.fact("Silk spool", "Fibres")
        twin = self.fact("Mint pigment duplicate")
        twin.timeline["id"] = seed.timeline["id"]
        with self.m.facts.transaction() as db:
            save_facts(db, self.rows)
            topics.assign(db, seed, "Paper", ["Tints"], aliases=["Sheets"])
            topics.link(db, seed.id, peer.id, "continues", evidence=["single:1#0-12"])
            topics.link(db, peer.id, far.id, "continues", evidence=["single:2#0-9"])
        text, trace = self.prompt("Mint")
        self.assertEqual(1, text.count("Mint"))
        self.assertIn("Burnisher", text)
        self.assertNotIn("Silk spool", text)
        self.assertEqual(seed.id, trace["links"][peer.id]["anchor"])
        self.assertNotIn("Mint", self.prompt("Sheets")[0])
        self.assertNotIn("Mint", self.prompt("Paper")[0])
        self.chat.append("user", "Mint pigment")
        self.assertIn("Mint", self.prompt("后来呢")[0])

    def test_topic_and_conversational_overlap_do_not_fill_slots(self):
        self.fact("最近一次调整了窗帘", "器具", tags=["器具"])
        self.fact("最近一次检查了风向标", "气象")
        target = self.fact("量筒校准完成" + "蓝色刻线" * 120, "器具", kind="event",
                           event_status="completed", event_date="2021-08-12", updated_at=1)
        text, trace = self.prompt("最近一次器具量筒校准是什么时候？")
        self.assertEqual([x["id"] for x in trace["chosen"]], [target.id])
        self.assertIn(target.content, text)

    def test_context_alone_does_not_answer_a_new_question(self):
        from src.memory.v3.recall import ranked
        earlier = self.fact("Pressed the copper plate", "Printmaking")
        direct = self.fact("I planted rosemary", "Gardening")
        rows, _, _ = ranked(self.m,"rosemary",limit=12,context="copper plate",details=True)
        self.assertEqual([f.id for f in rows],[direct.id])
        rows, _, _ = ranked(self.m,"后来呢",limit=12,context="copper plate",details=True)
        self.assertEqual([f.id for f in rows],[earlier.id])

    def test_event_beats_recent_context_and_same_day_topic(self):
        from src.memory.v3.recall import ranked
        day = "2021-08-12"
        event = self.fact("窑炉点火完成", "设备", kind="event", event_status="completed",
                          event_date=day, updated_at=1)
        self.fact("窑炉点火指南", "设备")
        self.fact("砂轮更换", "设备", kind="event", event_status="completed", event_date=day)
        for query in ("窑炉点火是什么时候？", "2021年8月12日设备窑炉点火"):
            rows, _, _ = ranked(self.m, query, limit=1, context="砂轮更换 点火指南", details=True)
            self.assertEqual(rows[0].id, event.id)

    def test_exposure_rotates_peers_even_if_marked_used(self):
        import time
        from src.memory.recall import semantic_version
        from src.memory.v3.recall import ranked
        first = self.fact("clay bowl")
        second = self.fact("clay vase")
        samples = {semantic_version(first): [(time.time(), 1)] * 8}
        with patch("src.memory.activation.history", return_value=samples):
            for query, expected in (("clay", second), ("clay bowl", first)):
                rows, _, _ = ranked(self.m, query, limit=1, details=True)
                self.assertEqual(rows[0].id, expected.id)

    def test_proactive_life_scope_and_revalidation(self):
        self.fact("Lattice snowflake")
        self.fact("Lattice sealed material", "Sealed", source="agent", category="project")
        self.fact("Lattice prediction", role="assistant")
        self.fact("Lattice plan", kind="event", event_date="2020-01-01", event_status="planned")
        self.fact("Lattice old", expires_at=1)
        self.assertIn("snowflake", self.reflect("Lattice"))
        self.assertIn("Paper", self.reflect("Lattice"))
        self.assertNotIn("Sealed", self.reflect("Lattice"))
        for query in ("", "Lattice"):
            life = self.m.get_reflection_context_facts(query=query, user_life_only=True)
            self.assertEqual(["Lattice snowflake"], [f["content"] for f in life])
        ctx = TopicSourceContext("sample", str(self.root), memory_manager=self.m)
        source = UserLifeTopicSource()
        candidates = source.get_candidates(ctx)
        self.assertEqual(["Lattice snowflake"], [c.summary for c in candidates])
        ctx.recently_used.add(candidates[0].ref)
        self.assertFalse(source.get_candidates(ctx))
        ctx.recently_used.clear()
        SourcePolicy(self.root).restrict("single", 1, "no_proactive")
        self.assertIsNone(source.resolve(candidates[0].item_id, ctx))
        self.assertNotIn("snowflake", self.reflect("Lattice"))
        self.assertNotIn("sealed material", self.reflect("Lattice"))

    def test_proactive_result_discarded_on_replacement(self):
        from src.memory.v3 import visibility
        self.fact("Iris brooch")
        ctx = TopicSourceContext("sample", str(self.root), memory_manager=self.m,
                                 session=self.session, app=self.app)
        read = visibility.authorized

        def replace(*args, **kw):
            result = read(*args, **kw)
            self.app.state.memory_managers.clear()
            return result

        with patch.object(visibility, "authorized", side_effect=replace):
            self.assertFalse(UserLifeTopicSource().get_candidates(ctx))

    def test_directory_independent_of_legacy_budget(self):
        from src.memory.recall_service import estimate
        self.fact("Fold " + "x" * 96)
        self.m._cfg["recall_budget"] = 48
        text, trace = self.prompt("fold")
        self.assertIn("Paper", text)
        self.assertIn("x"*96,text)

    def test_visibility_transitions_and_delivery_guard(self):
        from src.memory.long_term_store import fact_action_revision
        from src.memory.v3.recall import select
        f = self.fact("Spiral stencil", topic="Stencilwork")

        def check(visible):
            self.assertEqual(visible, "stencil" in self.prompt("spiral")[0])
            self.assertEqual(visible, "stencil" in self.reflect("spiral"))
            self.assertEqual(visible, bool(select(self.m, "", proactive=True)))

        check(True)
        delivery = SourcePolicy.for_session(self.session).snapshot("single")
        with delivery.capture():
            self.assertIn("stencil", self.prompt("spiral")[0])
        for reason in ("archived", "forgotten"):
            f = self.m.facts.get_by_id(f.id)
            f.versions.append(f.snapshot())
            f.archived, f.archive_reason = True, reason
            self.rows = [f]
            self.save()
            self.assertFalse(delivery.current())
            check(False)
            raw = self.m.facts.get_by_id(f.id)
            self.assertTrue(self.m.facts.restore_version(f.id, 0, fact_action_revision(raw)))
            check(True)
        self.assertTrue(self.m.facts.delete(f.id))
        check(False)

    def test_numeric_decoy_and_current_query_beat_context(self):
        self.fact("Bolt 71 mm", "Metal")
        target = self.fact("Felt 71 mm", "Fabric")
        self.chat.append("user", "Bolt Metal")
        text, trace = self.prompt("felt 71mm", max_facts_override=1)
        self.assertEqual(target.id, trace["chosen"][0]["id"])
        self.assertNotIn("Bolt", text)

    def test_topic_can_disambiguate_existing_number_evidence(self):
        self.fact("width 43 mm", "Shapes")
        target = self.fact("height 43 mm", "Solids")
        self.chat.append("user", "width")
        _, trace = self.prompt("Solids 43")
        self.assertEqual([x["id"] for x in trace["chosen"]], [target.id])

    def test_time_as_subject_is_searchable(self):
        self.fact("time dilation", "Physics")
        self.assertIn("dilation", self.prompt("time")[0])

    def test_manager_replaced_during_vector_query(self):
        f = self.fact("Articulated prism")
        self.m._cfg["vector_enabled"] = True

        def switch(*_):
            self.app.state.memory_managers.clear()
            return [f.id], []

        with patch("src.memory.v3.vectors.recall_hits", side_effect=switch):
            text, trace = self.prompt("prism")
        self.assertNotIn("Articulated", text)
        self.assertTrue(trace["invalidated"])
        self.assertFalse(trace["chosen"])

    def test_mismatched_source_and_silent_project_never_reach_user_life(self):
        from src.memory.v3.recall import select
        self.fact("Marble shell")
        hidden = self.fact("Marble sample")
        hidden.timeline["project_id"] = "closed"
        self.save()
        self.assertEqual(["Marble shell"], [f.content for f in select(self.m, "", proactive=True)])
        SourcePolicy(self.root).restrict("single", 1, "deny_model")
        self.assertFalse(select(self.m, "Marble", proactive=True))

    def test_date_match_does_not_retrieve_wrong_year(self):
        self.fact("Round plate", "Kiln", kind="event", event_date="2020-01-07", event_status="completed")
        self.fact("Hexagonal plate", "Kiln", kind="event", event_date="2021-01-07", event_status="completed")
        text, _ = self.prompt("Kiln 2020年1月7日")
        self.assertIn("Round", text)
        self.assertNotIn("Hexagonal", text)

    def test_date_question_and_directory_have_independent_counts(self):
        from src.memory import recall_service as service
        self.m._cfg["recall_budget"]=180
        self.m.day_store.add_summary("2024-05-04","The kiln fired successfully.")
        ctx=NS(session=self.session,user_msg="你还记得 5 月 4 日写了什么吗？",extras={"app":self.app})
        trace=service.trace_for(ctx,self.m)
        trace["estimated_tokens"]=118
        with patch("src.memory.v3.topics.directory",return_value=[
                dict(id=str(i), name="long topic label "+str(i),aliases=[]) for i in range(25)]):
            service.directory_context(ctx,self.m)
        self.assertIn("kiln",service.journal_context(ctx,self.m))
        self.assertEqual(trace["directory"]["shown"],25)

    def test_independent_switches_and_diary_epoch(self):
        f = self.fact("Lattice red")
        self.m.day_store.add_summary("2020-02-03", "Lattice diary", experience_ids=[f.id])
        self.segments.set_meta(SegmentMeta("long_term_facts", enabled=False))
        text, _ = self.prompt("Lattice")
        self.assertNotIn("red", text)
        self.assertIn("diary", text)
        self.assertIn("Paper", text)
        source_guard.revoke(self.root)
        self.assertNotIn("diary", self.prompt("Lattice")[0])
        self.segments.set_meta(SegmentMeta("long_term_facts"))
        self.segments.set_meta(SegmentMeta("mid_term_memory", enabled=False))
        self.assertIn("red", self.prompt("Lattice")[0])

    def test_vector_rank_failure_and_revocation_in_flight(self):
        f = self.fact("Hollow triangle")
        g = self.fact("Hollow square")
        self.fact("Hollow old", expires_at=1)
        self.m._cfg["vector_enabled"] = True
        seen = []

        def hits(m, q, allowed):
            seen.extend(x.id for x in allowed)
            return ["unknown", g.id, g.id], []

        with patch("src.memory.v3.vectors.recall_hits", side_effect=hits) as stub:
            _, trace = self.prompt("Hollow")
            self.assertEqual([f.id, g.id], seen)
            self.assertEqual(g.id, trace["chosen"][0]["id"])
            self.assertEqual({"keyword", "vector", "recent"}, set(trace.get("channels", {}).get(g.id, ())))
            self.assertEqual("vector", self.prompt("quadrilateral")[1]["chosen"][0]["reason"])
            stub.side_effect = RuntimeError("offline")
            self.assertIn("triangle", self.prompt("Hollow")[0])
            stub.side_effect = lambda *_: (source_guard.revoke(self.root) or [g.id], [])
            self.assertNotIn("square", self.prompt("Hollow")[0])
            stub.side_effect = lambda *_: (SourcePolicy(self.root).restrict("single", 1, "deny_model") or [f.id], [])
            self.assertNotIn("triangle", self.prompt("Hollow")[0])

    def test_thirty_whole_facts_reach_chat_even_with_legacy_cap(self):
        self.m._cfg.update(max_facts_in_prompt=30, recall_budget=1)
        for n in range(32):
            self.fact(f"Notebook color {chr(65+n)} entry {n} " + "例"*80)
        text,trace=self.prompt("Notebook color")
        self.assertEqual(len(trace["chosen"]),30)
        self.assertEqual(text.count("例"*80),30)
        self.m._cfg.update(max_facts_in_prompt=2)
        self.assertEqual(len(self.prompt("Notebook color")[1]["chosen"]),2)

    def test_large_pool_count_exact_and_no_forced_eviction(self):
        f = self.fact("Kirigami width 731 mm", pinned=True, updated_at=1)
        self.rows.extend(LongTermFact(f"Width sample {i}", id=f"other_{i}") for i in range(1100, 2101))
        self.save()
        with self.m.facts.transaction() as db:
            topics.assign(db, f, "Paper", [f"Label{i}" for i in range(70)])
        self.m._cfg["recall_budget"] = 112
        text, trace = self.prompt("width 731mm")
        self.assertIn("731 mm", text)
        self.assertIn("未全载", text)
        self.assertEqual(f.id, trace["chosen"][0]["id"])
        self.assertEqual(trace["directory"]["shown"], 40)
        self.assertNotIn("Kirigami", str(trace))
        self.assertEqual(1002, len(self.m.facts.get_active()))
