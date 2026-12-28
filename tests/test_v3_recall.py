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


def vector_fixture(case, *rows, topic_ids=()):
    """Fixed synthetic ranking, independent of question and document wording."""
    case.m._cfg.update(vector_enabled=True, semantic_fact_quota=30)
    def result(manager, query, allowed, **kwargs):
        return [row.id for row in (rows or ([] if topic_ids else allowed))], list(topic_ids)
    return case.enterContext(patch("src.memory.v3.vectors.recall_hits", side_effect=result))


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

    def reflect(self, q, *previous, include_persona=False):
        from src.core import reflection
        from src.prompt.segments.reflection.memory_facts import ReflectionMemoryFactsSegment
        from src.prompt.segments.reflection.user_persona import ReflectionUserPersonaSegment
        segments = [ReflectionMemoryFactsSegment]
        if include_persona:
            segments.append(ReflectionUserPersonaSegment)
        ctx = ReflectionBuildContext("sample", self.card, [{"role": "user", "content": t} for t in (*previous, q)],
            None, None, None, "Sample", "", None, None, [], None, None,
            app=self.app, memory_manager=self.m, session=self.session)
        with patch("src.prompt.registry.get_registered", return_value=segments), \
                patch.object(reflection, "load_segment_config", return_value=self.segments):
            messages = reflection.build_reflection_messages("sample", ctx)
            self.reflection_trace = getattr(ctx, "memory_trace", {})
            return messages[0]["content"]

    def test_reflection_renders_each_address_once_across_segments(self):
        address = self.fact("Use the nickname Copperwing", kind="address", pinned=True)
        other = self.fact("Copperwing designed a glider", pinned=True)
        for priority, enabled in ((1, True), (90, True), (1, False)):
            with self.subTest(priority=priority, enabled=enabled):
                self.segments.set_meta(SegmentMeta("reflection_user_persona", priority=priority, enabled=enabled))
                text = self.reflect("glider", include_persona=True)
                self.assertEqual(text.count(address.content), 1)
                self.assertEqual(text.count(other.content), 1)
                recalled = [item["id"] for item in self.reflection_trace["chosen"]]
                self.assertEqual(address.id in recalled, not enabled or priority > 70)

    def test_exact_fact_survives_pin_on_same_event(self):
        pin = self.fact("Press setup", pinned=True)
        detail = self.fact("Pressure adjusted")
        detail.timeline["id"] = pin.timeline["id"]
        self.save()
        _, trace = self.prompt(detail.id, max_facts_override=1)
        self.assertEqual({pin.id: "pinned", detail.id: "exact"}, trace["reasons"])
        self.assertEqual(detail.id, trace["chosen"][0]["id"])
        SourcePolicy(self.root).restrict("single", detail.evidence[0]["id"], "deny_model")
        self.assertEqual({pin.id: "pinned"}, self.prompt(detail.id)[1]["reasons"])

    def test_exact_lookups_keep_independent_pin_without_recent_background(self):
        pin = self.fact("Pinned reference", pinned=True)
        target = self.fact("Archived design sketch", updated_at=1)
        recent = self.fact("New frame")
        for key in (target.id, target.timeline["id"]):
            self.assertEqual({target.id: "exact", pin.id: "pinned"}, self.prompt(key)[1]["reasons"])
        self.assertEqual({pin.id: "exact"}, self.prompt(pin.id)[1]["reasons"])
        self.assertEqual("recent", self.prompt("unmatched")[1]["reasons"][recent.id])

    def test_pin_seeds_link_without_taking_fact_or_vector_slot(self):
        seed = self.fact("Mint pigment", pinned=True, updated_at=1)
        peer = self.fact("Burnisher", "Tools", updated_at=1)
        self.m._cfg.update(recent_fact_quota=0, semantic_fact_quota=1)
        with self.m.facts.transaction() as db:
            topics.link(db, seed.id, peer.id, "continues", evidence=["single:1#0-12"])
        trace = self.prompt("Mint", max_facts_override=1)[1]
        self.assertEqual(seed.id, trace["links"][peer.id]["anchor"])
        self.assertEqual({seed.id, peer.id}, {r["id"] for r in trace["chosen"]})
        # Exact lookups never expand links, even if the target is pinned.
        self.assertEqual({seed.id: "exact"}, self.prompt(seed.id)[1]["reasons"])
        self.m._cfg["vector_enabled"] = True
        with patch("src.memory.v3.vectors.recall_hits", return_value=([seed.id], [])):
            self.assertIn(peer.id, self.prompt("verdant", max_facts_override=1)[1]["links"])
        self.m._cfg.update(vector_enabled=False, linked_fact_limit=0)
        self.assertEqual({seed.id: "pinned"}, self.prompt("Mint")[1]["reasons"])
        self.m._cfg["linked_fact_limit"] = 1
        SourcePolicy(self.root).restrict("single", seed.evidence[0]["id"], "deny_model")
        self.assertFalse(self.prompt("Mint")[1]["chosen"])

    def test_zero_reflection_facts_preserves_authorized_directory_only(self):
        row = self.fact("Ochre swatch", "Minerals")
        self.fact("Draft notes", "Restricted", category="project").timeline["hidden"] = True
        self.save()
        self.m._cfg.update(max_facts_in_prompt=0, topic_directory_limit=1, vector_enabled=True)
        with patch("src.memory.v3.vectors.recall_hits") as search:
            text = self.reflect("Ochre")
            self.assertIn("Minerals", text)
            self.assertNotIn("Restricted", text)
            self.assertNotIn(row.content, text)
            self.assertFalse(self.reflection_trace["chosen"])
            self.m._cfg["topic_directory_limit"] = 0
            self.assertNotIn("Minerals", self.reflect("Ochre"))
            self.m._cfg["topic_directory_limit"] = 40
            SourcePolicy(self.root).restrict("single", 1, "deny_model")
            self.assertNotIn("Minerals", self.reflect("Ochre"))
            search.assert_not_called()

    def test_sources_remain_out_of_character_prompts(self):
        fact = self.fact("The exhibit opens in June.", pinned=True)
        chat, _ = self.prompt("Exhibit")
        reflection = self.reflect("Exhibit")
        speech, _ = self.prompt("", pipeline_mode="ase", extra_context={"ase_grounded_topics":True})
        for text in (chat, reflection, speech):
            self.assertIn(fact.content, text)
            self.assertNotIn("[single:", text)
            self.assertNotIn("记忆·计划不等于完成", text)
            self.assertNotIn("【用户】", text)
            self.assertNotIn("记忆背景。", text)

    def test_independent_chat_slots_and_revocation(self):
        import time
        pin = self.fact("Brass stencils", pinned=True, updated_at=1)
        match = self.fact("Glazed tiles", updated_at=1)
        recent = self.fact("Linen swatches", kind="event", event_date="2095-01-03", event_status="planned")
        self.fact("Expired pigment", expires_at=1, pinned=True)
        self.fact("Aged cord", updated_at=time.time()-4*86400)
        self.m._cfg.update(recent_fact_quota=1, semantic_fact_quota=1)
        with patch("src.memory.v3.vectors.recall_hits", return_value=([pin.id, match.id], [])) as search:
            self.m._cfg["vector_enabled"] = True
            text, trace = self.prompt("porcelain", max_facts_override=2)
            search.assert_called_once()
            self.assertEqual({pin.id:"pinned", match.id:"vector", recent.id:"recent"}, trace["reasons"])
            self.assertIn("2095-01-03", text)
            self.assertNotIn("[single:", text)
            self.assertNotIn("仅作背景", text)
            self.assertEqual([pin.id], [x["id"] for x in self.prompt("porcelain", max_facts_override=0)[1]["chosen"]])
            self.m._cfg.update(recent_fact_quota=0, semantic_fact_quota=0, topic_member_limit=0)
            self.assertEqual({pin.id:"pinned"}, self.prompt("porcelain")[1]["reasons"])
            search.assert_called_once()
        self.m._cfg["recent_fact_quota"] = 2
        for f in (pin, recent):
            SourcePolicy(self.root).restrict("single", f.evidence[0]["id"], "deny_model")
        self.assertFalse(self.prompt("porcelain")[1]["chosen"])

    def test_ase_background_uses_authorized_pins_and_unrestricted_categories(self):
        self.fact("Delivery window", kind="event", event_date="2095-01-01", pinned=True)
        self.fact("Old appointment", occurred_from="2020-05-03", category="career")
        self.fact("Unverified rumor", role="assistant", pinned=True)
        self.fact("Project notes", category="project", pinned=True)
        opts = dict(pipeline_mode="ase", extra_context={"ase_grounded_topics":True})
        text, trace = self.prompt("", **opts)
        for body in ("Delivery window", "Old appointment", "Unverified rumor", "Project notes"):
            self.assertIn(body, text)
        self.assertFalse(self.prompt("", current_group_id="room", **opts)[0])
        SourcePolicy(self.root).restrict("single", 1, "deny_model")
        self.m._cfg["recent_fact_quota"] = 0
        text = self.prompt("", **opts)[0]
        self.assertNotIn("Delivery window", text)
        self.assertNotIn("Old appointment", text)
        self.assertIn("Project notes", text)

    def test_private_recall_is_shared_but_revocation_beats_cached_selection(self):
        row = self.fact("Glacier survey", subject="self", role="assistant", weight=.1, updated_at=1)
        self.m._cfg.update(recent_fact_quota=0, topic_directory_limit=0)
        vector = vector_fixture(self, row)
        text = self.reflect("A" * 340 + " Glacier")
        self.assertIn("Glacier", vector.call_args.args[1])
        self.assertIn(row.content, text)
        ctx = TopicSourceContext("sample", str(self.root), memory_manager=self.m, session=self.session)
        source = UserLifeTopicSource()
        chosen, = source.get_candidates(ctx)
        opts = dict(pipeline_mode="ase", extra_context={"ase_grounded_topics":True, "ase_thought":"weather"})
        self.assertIn(row.content, self.prompt("", **opts)[0])
        vector.assert_called_once()
        SourcePolicy(self.root).restrict("single", 1, "no_proactive")
        self.assertIsNone(source.resolve(chosen.item_id, ctx))
        self.assertNotIn(row.content, self.prompt("", **opts)[0])

    def test_pin_cannot_override_no_proactive_or_expiry(self):
        self.fact("Restricted binding", pinned=True, category="habit")
        self.fact("Expired binding", pinned=True, expires_at=1)
        self.fact("Future binding", kind="event", event_status="planned", event_date="2099-06-10")
        SourcePolicy(self.root).restrict("single", 1, "no_proactive")
        opts = dict(pipeline_mode="ase", extra_context={"ase_grounded_topics":True})
        self.assertNotIn("Restricted binding", self.prompt("", **opts)[0])
        self.assertNotIn("Expired binding", self.prompt("", **opts)[0])
        self.assertNotIn("Restricted binding", self.prompt("cover")[0])
        reflection = self.reflect("binding")
        self.assertNotIn("Restricted binding", reflection)
        self.assertIn("Future binding", reflection)
        self.assertIn("Future binding", self.prompt("binding")[0])
        self.assertEqual(len(self.m.get_reflection_context_facts(user_life_only=True)), 1)

    def test_reflection_link_limits_and_zero_facts(self):
        seed = self.fact("Mint pigment")
        peer = self.fact("Burnisher", "Tools")
        with self.m.facts.transaction() as db:
            topics.link(db, seed.id, peer.id, "continues", evidence=["single:1#0-12"])
        self.m._cfg.update(link_seed_limit=1, linked_fact_limit=1, topic_directory_limit=0, recent_fact_quota=0)
        self.assertIn(peer.content, self.reflect("ok", "Mint"))
        for key in ("link_seed_limit", "linked_fact_limit"):
            self.m._cfg[key] = 0
            text = self.reflect("ok", "Mint")
            self.assertIn(seed.content, text)
            self.assertNotIn(peer.content, text)
            self.m._cfg[key] = 1
        self.m._cfg["max_facts_in_prompt"] = 0
        self.assertNotIn(seed.content, self.reflect("Mint"))

    def test_reflection_prior_local_fallback_and_switch(self):
        self.fact("Compass calibration", "Navigation")
        self.fact("Crimson glaze", "Ceramics")
        self.m._cfg.update(context_turns=2, topic_directory_limit=0, vector_enabled=False,
                           topic_member_limit=0, recent_fact_quota=0)
        with patch("src.memory.v3.vectors.recall_hits") as encode:
            self.assertIn("calibration", self.reflect("ok", "Compass", "continue"))
            self.assertIn("calibration", self.reflect("glaze", "Compass", "continue"))
            self.assertIn("Crimson", self.reflect("glaze", "Compass", "continue"))
            self.assertNotIn("calibration", self.reflect("ok", "Navigation"))
            self.m._cfg["topic_member_limit"] = 1
            self.assertIn("calibration", self.reflect("ok", "Navigation"))
            self.m._cfg["context_turns"] = 0
            self.assertNotIn("calibration", self.reflect("ok", "Compass"))
            encode.assert_not_called()

    def test_recent_slots_and_vector_quota_only_promote_relevant_candidates(self):
        import time
        from src.memory.v3.recall import ranked
        old = self.fact("ceramic bowl", updated_at=time.time()-86400*9)
        new = self.fact("ceramic vase with blue patterns", updated_at=time.time()-200)
        other = self.fact("windmill", topic="Wind")
        self.m._cfg.update(recent_days=2,recent_fact_quota=1,semantic_fact_quota=0,vector_enabled=True)
        with patch("src.memory.v3.vectors.recall_hits",return_value=([other.id], [])) as call:
            rows,_,trace = ranked(self.m,"ceramic",limit=1,details=True)
            self.assertEqual(1, len(rows))
            self.assertIn("bm25", trace["channels"][rows[0].id])
            call.assert_not_called()
            self.m._cfg.update(semantic_fact_quota=2)
            call.return_value = ([old.id, new.id], [])
            rows,_,trace = ranked(self.m,"ceramic",limit=2,details=True)
            self.assertNotIn('recent', trace['channels'][new.id])
            call.return_value = ([other.id], [])
            self.m._cfg.update(recent_fact_quota=0,semantic_fact_quota=1)
            rows,_,trace = ranked(self.m,"zephyr",limit=3,details=True)
            self.assertEqual([row.id for row in rows],[other.id])
            self.assertNotIn('recent',trace['channels'][other.id])

    async def test_tools_off_chat_transport_and_group_isolation(self):
        from src.api import chat
        self.fact("Lattice folds use cobalt ink.", updated_at=1)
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
        vector_fixture(self)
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
        self.fact("Copper rivet", "Hardware", updated_at=1)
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
            topical = self.fact("Glider", "Motion", updated_at=1)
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
        vector_fixture(self, topic_ids=[tid])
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
        self.assertIn("37 mm", self.prompt(self.rows[0].id)[0])
        self.assertIn("51 mm", self.prompt(self.rows[1].id)[0])
        SourcePolicy(self.root).restrict("single", 1, "deny_model")
        self.assertNotIn("lengths increased", self.prompt("Paper")[0])
        self.assertNotIn("lengths increased", self.reflect("Paper"))
        self.assertNotIn("37 mm", self.prompt("2022-03-01")[0])
        self.assertNotIn("37 mm", self.prompt(self.rows[0].id)[0])

    def test_context_graph_and_event_dedup(self):
        self.m._cfg["recent_fact_quota"] = 0  # Isolate graph traversal from independent background.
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
        vector_fixture(self, seed, twin)
        text, trace = self.prompt("Mint")
        self.assertEqual(1, text.count("Mint"))
        self.assertIn("Burnisher", text)
        self.assertNotIn("Silk spool", text)
        self.assertEqual(seed.id, trace["links"][peer.id]["anchor"])
        for key in ("link_seed_limit", "linked_fact_limit"):
            self.m._cfg[key] = 0
            self.assertNotIn(peer.id, self.prompt("Mint")[1]["links"])
            self.m._cfg.pop(key)
        self.m._cfg["vector_enabled"] = False
        self.assertNotIn("Mint", self.prompt("Sheet")[0])
        self.assertNotIn("Mint", self.prompt("Pap")[0])
        self.assertIn("Mint", self.prompt("Sheets")[0])
        self.assertIn("Mint", self.prompt("Paper")[0])
        self.chat.append("user", "Mint pigment")
        self.assertIn("Mint", self.prompt("后来呢")[0])

    def test_vector_preserves_long_record(self):
        self.fact("最近一次调整了窗帘", "器具", tags=["器具"])
        self.fact("最近一次检查了风向标", "气象")
        target = self.fact("量筒校准完成" + "蓝色刻线" * 120, "器具", kind="event",
                           event_status="completed", event_date="2021-08-12", updated_at=1)
        vector_fixture(self, target)
        text, trace = self.prompt("最近一次器具量筒校准是什么时候？")
        self.assertIn(target.id, [x["id"] for x in trace["chosen"]])
        self.assertNotIn("exact", trace["reasons"].values())
        self.assertIn(target.content, text)

    def test_context_alone_does_not_answer_a_new_question(self):
        from src.memory.v3.recall import ranked
        prior = self.fact("Pressed the copper plate", "Printmaking")
        direct = self.fact("I planted rosemary", "Gardening")
        vector_fixture(self, direct)
        rows, _, _ = ranked(self.m,"rosemary",limit=12,context="copper plate",details=True)
        self.assertEqual([f.id for f in rows],[direct.id, prior.id])
        self.m._cfg["vector_enabled"] = False
        rows, _, _ = ranked(self.m,"后来呢",limit=12,context="copper plate",details=True)
        self.assertEqual([f.id for f in rows], [prior.id])

    def test_event_and_context_compete_without_intent_filter(self):
        from src.memory.v3.recall import ranked
        day = "2021-08-12"
        event = self.fact("窑炉点火完成", "设备", kind="event", event_status="completed",
                          event_date=day, updated_at=1)
        self.fact("窑炉点火指南", "设备")
        self.fact("砂轮更换", "设备", kind="event", event_status="completed", event_date=day)
        vector_fixture(self)
        for query in ("窑炉点火是什么时候？", "2021年8月12日设备窑炉点火"):
            rows, _, _ = ranked(self.m, query, limit=3, context="砂轮更换 点火指南", details=True)
            self.assertIn(event.id, {r.id for r in rows})

    def test_exposure_does_not_reorder_relevant_matches(self):
        import time
        from src.memory.recall import semantic_version
        from src.memory.v3.recall import ranked
        first = self.fact("clay bowl")
        second = self.fact("clay vase")
        samples = {semantic_version(first): [(time.time(), 1)] * 8}
        self.m._cfg["recent_fact_quota"] = 0
        vector_fixture(self).side_effect = [([first.id, second.id], []), ([first.id], [])]
        with patch("src.memory.activation.history", return_value=samples):
            for query, expected in (("clay", first), ("clay bowl", first)):
                rows, _, _ = ranked(self.m, query, limit=1, details=True)
                self.assertEqual(rows[0].id, expected.id)

    def test_proactive_life_scope_and_revalidation(self):
        self.fact("Lattice snowflake")
        self.fact("Lattice sealed material", "Sealed", source="agent", category="project")
        self.fact("Lattice prediction", role="assistant")
        self.fact("Lattice plan", kind="event", event_date="2020-01-01", event_status="planned")
        self.fact("Lattice old", expires_at=1)
        vector_fixture(self)
        self.assertIn("snowflake", self.reflect("Lattice"))
        self.assertIn("Paper", self.reflect("Lattice"))
        self.assertIn("Sealed", self.reflect("Lattice"))
        for query in ("", "Lattice"):
            life = self.m.get_reflection_context_facts(query=query, user_life_only=True)
            self.assertTrue(any("snowflake" in f["content"] for f in life))
            self.assertFalse(any("old" in f["content"] for f in life))
        ctx = TopicSourceContext("sample", str(self.root), memory_manager=self.m, session=self.session)
        source = UserLifeTopicSource()
        candidates = source.get_candidates(ctx)
        target = next(c for c in candidates if "snowflake" in c.summary)
        self.assertTrue(any("plan" in c.summary for c in candidates))
        ctx.recently_used.add(target.ref)
        self.assertNotIn(target.ref, [c.ref for c in source.get_candidates(ctx)])
        ctx.recently_used.clear()
        SourcePolicy(self.root).restrict("single", 1, "no_proactive")
        self.assertIsNone(source.resolve(target.item_id, ctx))
        self.assertNotIn("snowflake", self.reflect("Lattice"))
        self.assertIn("sealed material", self.reflect("Lattice"))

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
        vector_fixture(self)
        text, trace = self.prompt("fold")
        self.assertIn("Paper", text)
        self.assertIn("x"*96,text)

    def test_visibility_transitions_and_delivery_guard(self):
        from src.memory.long_term_store import fact_action_revision
        from src.memory.v3.recall import select
        f = self.fact("Spiral stencil", topic="Stencilwork")

        vector_fixture(self)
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
        vector_fixture(self, target)
        text, trace = self.prompt("felt 71mm", max_facts_override=1)
        self.assertEqual(target.id, trace["chosen"][0]["id"])
        self.assertNotIn("Bolt", text)

    def test_topic_can_disambiguate_existing_number_evidence(self):
        self.fact("width 43 mm", "Shapes")
        target = self.fact("height 43 mm", "Solids")
        self.chat.append("user", "width")
        vector_fixture(self, target)
        _, trace = self.prompt("Solids 43")
        self.assertIn(target.id, [x["id"] for x in trace["chosen"]])
        self.assertNotIn("exact", trace["reasons"].values())

    def test_time_as_subject_is_searchable(self):
        self.fact("time dilation", "Physics")
        vector_fixture(self)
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

    def test_free_text_date_vs_structured_range(self):
        self.fact("Round plate", "Kiln", kind="event", event_date="2020-01-07", event_status="completed")
        self.fact("Hexagonal plate", "Kiln", kind="event", event_date="2021-01-07", event_status="completed")
        vector_fixture(self)
        text, _ = self.prompt("Kiln 2020年1月7日")
        self.assertIn("Round", text)
        self.assertIn("Hexagonal", text)
        from src.memory.v3.queries import timeline
        page = timeline(self.m, "Kiln", start="2020-01-07", end="2021-01-07")
        self.assertEqual([self.rows[0].id], page["visible_ids"])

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
        self.assertFalse(service.journal_context(ctx,self.m))
        ctx._memory_source_days = ["2024-05-04"]
        self.assertIn("kiln",service.journal_context(ctx,self.m))
        self.assertEqual(trace["directory"]["shown"],25)

    def test_independent_switches_and_diary_epoch(self):
        f = self.fact("Lattice red")
        from datetime import date, timedelta
        self.m.day_store.add_summary((date.today()-timedelta(days=1)).isoformat(), "Lattice diary", experience_ids=[f.id])
        self.segments.set_meta(SegmentMeta("long_term_facts", enabled=False))
        text, _ = self.prompt("Lattice")
        self.assertNotIn("red", text)
        self.assertIn("diary", text)
        self.assertIn("Paper", text)
        source_guard.revoke(self.root)
        self.assertNotIn("diary", self.prompt("Lattice")[0])
        self.segments.set_meta(SegmentMeta("long_term_facts"))
        self.segments.set_meta(SegmentMeta("mid_term_memory", enabled=False))
        vector_fixture(self)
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
            self.assertEqual({"vector", "bm25"}, set(trace.get("channels", {}).get(g.id, ())))
            self.assertEqual("vector", self.prompt("quadrilateral")[1]["chosen"][0]["reason"])
            stub.side_effect = RuntimeError("offline")
            self.assertIn("triangle", self.prompt("Hollow")[0])
            stub.side_effect = lambda *_: (source_guard.revoke(self.root) or [g.id], [])
            self.assertNotIn("square", self.prompt("Hollow")[0])
            stub.side_effect = lambda *_: (SourcePolicy(self.root).restrict("single", 1, "deny_model") or [f.id], [])
            self.assertNotIn("triangle", self.prompt("Hollow")[0])

    def test_default_prompt_quotas_across_topics_and_reflection(self):
        import time
        pin = self.fact("Fixed palette", pinned=True)
        hits = [self.fact(f"Indigo swatch {i}", "Palette", updated_at=1) for i in range(23)]
        now = time.time()
        newest = [self.fact(f"Receipt {i}", "Shelf", updated_at=now-i-1, weight=.1)
                  for i in range(5)]
        older = self.fact("High priority receipt", "Shelf", updated_at=now-200, weight=2)
        for topic in ("Pottery", "Textiles"):
            for i in range(6):
                self.fact(f"Exhibit {topic[0]}-{i}", topic, updated_at=1)
        query = "Indigo Pottery Textiles"
        _, chat = self.prompt(query)
        self.reflect(query)
        _, proactive = self.prompt("", pipeline_mode="ase",
                                   extra_context={"ase_grounded_topics":True, "ase_thought":query})
        for trace in (chat, self.reflection_trace, proactive):
            selected = trace["chosen"]
            ids = {r["id"] for r in selected}
            self.assertEqual(len(ids), 31)
            self.assertEqual(len(ids.intersection(f.id for f in hits)), 20)
            self.assertEqual([r["id"] for r in selected if r["reason"] == "recent"],
                             [f.id for f in newest])
            self.assertNotIn(older.id, ids)
            self.assertEqual(sum(r["reason"] == "member" for r in selected), 5)
            self.assertEqual(trace["reasons"][pin.id], "pinned")

    def test_topic_quota_is_independent_of_hybrid_and_recent_limits(self):
        item = self.fact("Silk ribbon", "Tailoring", updated_at=1)
        self.m._cfg.update(semantic_fact_quota=0, recent_fact_quota=0, topic_member_limit=1)
        with self.m.facts.transaction() as db:
            tid = topics.directory(db)[0]["id"]
        self.m._cfg["vector_enabled"] = True
        with patch("src.memory.v3.vectors.recall_hits", return_value=([], [tid])) as search:
            _, trace = self.prompt("needlework")
        self.assertEqual(trace["reasons"], {item.id:"member"})
        search.assert_called_once()

    def test_fusion_precedes_cut_and_overlapping_slots_refill(self):
        import time
        now = time.time()
        direct = self.fact("Amber glaze", "Glass", updated_at=now-1)
        peer = self.fact("Tinted bottle", "Glass", updated_at=1)
        recent = self.fact("New receipt", "Glass", updated_at=now-2)
        vector = self.fact("Elsewhere", "Storage", updated_at=1)
        self.m._cfg.update(semantic_fact_quota=1, vector_enabled=True, recent_fact_quota=1,
                           topic_member_limit=1)
        with patch("src.memory.v3.vectors.recall_hits", return_value=([vector.id, direct.id], [])):
            _, trace = self.prompt("Amber Glass")
        self.assertEqual([i["id"] for i in trace["chosen"]], [direct.id,recent.id,peer.id])
        self.assertEqual(trace["channels"][direct.id]["vector"], 2)

    def test_thirty_whole_facts_reach_chat_even_with_legacy_cap(self):
        self.m._cfg.update(max_facts_in_prompt=30, recall_budget=1)
        for n in range(32):
            self.fact(f"Notebook color {chr(65+n)} entry {n} " + "例"*80)
        vector_fixture(self)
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
        vector_fixture(self, f)
        text, trace = self.prompt("width 731mm")
        self.assertIn("731 mm", text)
        self.assertIn("未全载", text)
        self.assertEqual(f.id, trace["chosen"][0]["id"])
        self.assertEqual(trace["directory"]["shown"], 40)
        self.assertNotIn("Kirigami", str(trace))
        self.assertEqual(1002, len(self.m.facts.get_active()))

    def test_explicit_topic_bounded_even_with_only_topic_vector(self):
        for body in ("加固护栏", "拆除浮标", "清理沉沙"):
            self.fact(body, "港口维护")
        with self.m.facts._connection(write=False) as db:
            tid = topics.directory(db)[0]["id"]
        self.fact("折叠货架", "仓储", updated_at=1)
        self.m._cfg["topic_directory_limit"] = 1
        for enabled in (False, True):
            self.m._cfg["vector_enabled"] = enabled
            with patch("src.memory.v3.vectors.recall_hits", return_value=([], [tid])) as hits:
                text, info = self.prompt("港口维护有哪些记录？")
                if not enabled:
                    hits.assert_not_called()
                self.assertIn("港口维护", text)
                self.assertNotIn("折叠货架", text)
                self.assertEqual(enabled, hits.called)
                self.assertEqual(3, len(info["chosen"]))
                self.assertEqual(3, len(self.prompt("港口")[1]["chosen"]))
                from src.memory.v3.recall import ranked
                limited, _, _ = ranked(self.m, "港口维护有哪些记录？", details=True, limit=2)
                self.assertEqual(len(limited), 2)

    def test_multiple_days_remain_candidates(self):
        self.fact("烘焙曲奇", event_date="2024-06-03")
        self.fact("烘焙曲奇饼干", event_date="2024-06-03")
        self.fact("领取包裹", event_date="2024-06-04")
        self.assert_vector_candidates("2024年6月3日烘焙曲奇和2024年6月4日取件")

    def assert_vector_candidates(self, query):
        vector_fixture(self)
        trace = self.prompt(query)[1]
        self.assertEqual({f.id: "vector" for f in self.rows}, trace["reasons"])

    def test_quantity_does_not_filter_vector_candidates(self):
        rows = [self.fact("搬运了42公斤"), self.fact("搬运了42分钟", subject="self"),
                self.fact("缝纫用了42分钟"), self.fact("搬运了24分钟"), self.fact("仓库通风")]
        self.m._cfg["vector_enabled"] = True
        with patch("src.memory.v3.vectors.recall_hits", return_value=([rows[-1].id], [])):
            trace = self.prompt("我哪次搬运了42分钟？")[1]
            self.assertEqual({r.id for r in rows}, set(trace["reasons"]))
            self.assertEqual("vector", trace["reasons"][rows[-1].id])
            self.assertNotIn("exact", trace["reasons"].values())

    def test_followup_and_immediate_switch(self):
        self.fact("第一次染布用茜草", "印染", updated_at=1)
        self.fact("第二次染布用靛蓝", "印染", updated_at=1)
        self.fact("第二次配餐用豆腐", "餐点")
        self.chat.append("user", "配餐")
        self.chat.append("user", "第一次染布")
        self.chat.append("assistant", "第一次呢？")
        vector_fixture(self).side_effect = [([self.rows[1].id, self.rows[2].id], [])] * 2 + [([self.rows[2].id], [])]
        text, _ = self.prompt("第二次呢？")
        self.assertIn("靛蓝", text)
        self.assertIn("豆腐", text)
        self.assertEqual(1, len(self.prompt("第二次呢？", max_facts_override=1)[1]["chosen"]))
        switched, _ = self.prompt("配餐呢？")
        self.assertIn("豆腐", switched)
        self.assertIn("靛蓝", switched)
        self.assertLess(switched.index("豆腐"), switched.index("靛蓝"))
        self.m._cfg["vector_enabled"] = True
        with patch("src.memory.v3.vectors.recall_hits", return_value=([], [])) as hits:
            self.assertIn("靛蓝", self.prompt("第二次呢？")[0])
            hits.assert_called_once()
            self.assertEqual("第二次呢？", hits.call_args.args[1])

    def test_one_summary_per_topic_before_second_paragraph(self):
        for label, body in (("制图", "标好坐标\n画出边界"), ("装订", "封面贴膜")):
            f = self.fact("样品" + label, label)
            with self.m.facts.transaction() as db:
                tid = next(e["id"] for e in topics.directory(db) if e["name"] == label)
                topics.summarize(db, self.rows, tid, [f.id], body)
        with self.m.facts._connection(write=False) as db:
            tids = [e["id"] for e in topics.directory(db)]
        vector_fixture(self, topic_ids=tids)
        text, info = self.prompt("制图和装订有哪些记录")
        self.assertEqual(2, len(set(info["summaries"])), text)

    def test_ordinal_ranks_visible_records_without_counting(self):
        early = self.fact("北楼巡检", event_date="2023-03-21")
        late = self.fact("南楼巡检", event_date="2023-07-18")
        other = self.fact("中庭巡检", subject="self")
        vector_fixture(self)
        q = "第一次巡检在哪儿？"
        self.assertEqual({early.id, late.id, other.id}, set(self.prompt(q)[1]["reasons"]))
        SourcePolicy(self.root).restrict("single", other.evidence[0]["id"], "deny_model")
        self.m._cfg["vector_enabled"] = True
        with patch("src.memory.v3.vectors.recall_hits", return_value=([other.id, early.id, late.id], [])) as hits:
            for query in (q, "第2次巡检呢？", "第三次巡检"):
                self.assertEqual({early.id: "vector", late.id: "vector"}, self.prompt(query)[1]["reasons"])
            self.assertEqual(3, hits.call_count)

    def test_ordinal_does_not_depend_on_topic_redirect(self):
        from src.memory.v3.recall import ranked
        attrs = dict(kind="event", event_status="completed", date_basis="explicit")
        self.fact("西馆布展", "旧展厅", event_date="2022-01-02", **attrs)
        late = self.fact("东馆布展", "新展厅", event_date="2022-02-03", **attrs)
        with self.m.facts.transaction() as db:
            ids = {e["name"]: e["id"] for e in topics.directory(db)}
            topics.merge(db, ids["旧展厅"], ids["新展厅"])
        vector_fixture(self)
        rows, _, _ = ranked(self.m, "第二次布展在哪儿？", limit=2, details=True)
        self.assertEqual({self.rows[0].id, late.id}, {f.id for f in rows})
        with self.m.facts.transaction() as db:
            topics.undo_merge(db, ids["旧展厅"])
        self.assert_vector_candidates("第二次布展在哪儿？")

    def test_ordinal_keeps_activities_with_common_suffix(self):
        for i, label in enumerate(("击剑训练", "跳远训练", "击剑训练"), 1):
            self.fact(label + str(i), "校队", event_date=f"2021-01-0{i}")
        self.assert_vector_candidates("第二次击剑训练在哪？")

    def test_unknown_measure_is_not_a_veto(self):
        self.fact("划船训练36分钟", "体能")
        for q in ("攀岩训练36分钟", "划船36圈", "划船36趟"):
            self.assert_vector_candidates(q)

    def test_date_specific_measurements(self):
        self.fact("铺设12米", event_date="2023-01-03")
        self.fact("铺设19米", event_date="2023-01-09")
        self.fact("铺设12米", event_date="2023-01-09")
        for q in ("2023年1月3日铺设12米和2023年1月9日铺设19米",
                  "2023年1月3日和2023年1月9日分别铺设12米、19米"):
            self.assert_vector_candidates(q)

    def test_topic_request_with_quantifier(self):
        f = self.fact("悬挂帘幕", "舞台布置")
        vector_fixture(self)
        self.assertEqual([f.id], [r["id"] for r in self.prompt("舞台布置都有哪些记录？")[1]["chosen"]])

    def test_ordinal_body_anchor_and_related_measured_activities(self):
        early = self.fact("完成三组共14分钟", "设计课", kind="event", event_status="completed",
                          event_date="2020-08-11", date_basis="relative", updated_at=1)
        late = self.fact("外出速写用时27分钟", "设计课", kind="event", event_status="completed",
                         event_date="2020-08-17", date_basis="relative")
        early.timeline["activity"] = "绘制肖像"
        late.timeline.update(activity="图像描绘", metrics=[dict(name="耗时", value=27, unit="分钟")])
        self.save()
        vector_fixture(self, late)
        self.assertEqual({late.id: "vector"}, self.prompt("第一次速写在哪？")[1]["reasons"])

    def test_clause_measure_activity_and_full_unit(self):
        self.fact("游泳消耗了80千卡")
        self.fact("跑步80千瓦")
        self.assert_vector_candidates("我跑步80千卡吗")
        target = self.fact("跑步消耗了80千卡")
        vector_fixture(self, target)
        self.assertEqual(target.id, self.prompt("我跑步消耗了80千卡吗")[1]["chosen"][0]["id"])

    def test_clause_days_do_not_bind_activities(self):
        self.fact("游泳80分钟", event_date="2024-01-01")
        self.fact("跑步60分钟", event_date="2024-01-02")
        self.assert_vector_candidates("2024年1月1日跑步80分钟和2024年1月2日游泳60分钟")

    def test_clause_day_separate_events_and_subject(self):
        self.fact("排练小提琴", event_date="2024-01-01")
        self.fact("购琴", event_date="2024-01-01")
        self.fact("购琴", event_date="2024-01-01", subject="self", role="assistant")
        self.assert_vector_candidates("2024年1月1日我排练小提琴和购琴的情况")

    def test_clause_exact_topic_search_tool_obeys_limit(self):
        from src.agent.business_tools import MemorySearchArgs, _v3_search
        ids = {self.fact(t, "展台搭建").id for t in ("拼接底座", "固定顶棚", "铺设电线")}
        body = self.fact("为展台搭建裁剪布料", "缝制")
        vector_fixture(self, body, *self.rows[:-1])
        for limit in (1, 3):
            result = _v3_search(self.m, MemorySearchArgs(query="展台搭建有哪些记录", limit=limit))
            found = {r["id"] for r in result["facts"]}
            self.assertEqual(limit, len(found))
            self.assertLessEqual(found, ids | {body.id})
            self.assertIn(body.id, found)

    def test_clause_measure_stays_with_its_evidence(self):
        row = self.fact("划船15分钟，骑行40分钟", event_date="2024-02-01")
        vector_fixture(self)
        self.assertIn(row.content, self.prompt("划船40分钟")[0])
        self.assertEqual([row.id], [r["id"] for r in self.prompt("骑行40分钟")[1]["chosen"]])
        self.assert_vector_candidates("2024年2月1日和2024年2月2日分别骑行40分钟")
