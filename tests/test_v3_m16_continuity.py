"""Offline continuity and source withdrawal at the chat and topic boundaries."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_proactive_recall_source as topics
import test_v3_identity as identity
import test_v3_withdrawal as withdrawal
from src.core.topics.base import TopicSourceContext
from src.core.user_portrait import extract_style_address_form
from src.memory.v3.cognition import effective
from src.memory.memory_manager import MemoryManager
from src.memory.extraction_batches import message_hash
from src.prompt import pipeline
from src.prompt.segment_config import SegmentConfig
from src.prompt.segments.persona import PersonaSegment
from src.prompt.segments.user_persona import UserPersonaSegment


class Continuity(unittest.IsolatedAsyncioTestCase):
    setUp = identity.Identity.setUp
    capture = identity.Identity.capture
    process = identity.Identity.process

    def render(self):
        self.session.set_segment_last_fired = lambda *_: None
        self.m.get_address_facts = lambda: []
        with (patch.object(pipeline._profile_loader, "load", return_value=self.profile),
              patch.object(pipeline, "get_registered", return_value=[PersonaSegment, UserPersonaSegment]),
              patch.object(pipeline, "load_segment_config", return_value=SegmentConfig()),
              patch.object(pipeline, "_segment_instances", {})):
            messages = pipeline.build_messages(self.session, "Continue.", self.chat, app=self.app)
        return "\n".join(m["content"] for m in messages if m["role"] == "system")

    async def test_chat_uses_both_without_another_send(self):
        self.profile["persona_evolved"] = {"core_anchor": self.evolution["core_anchor"]}
        self.replies = [self.evolution, self.portrait]
        result = await self.process("evolution", "portrait")
        self.assertEqual(result["status"], "completed")
        prompt = self.render()
        self.assertIn(self.portrait["content"], prompt)
        self.assertIn(self.evolution["base_prompt"], prompt)
        self.policy.restrict("single", 2, "no_record")
        prompt = self.render()
        self.assertIn(self.portrait["content"], prompt)
        self.assertNotIn(self.evolution["base_prompt"], prompt)
        self.policy.restrict("single", 1, "no_record")
        self.assertNotIn(self.portrait["content"], self.render())
        self.assertEqual(len(self.sent), 2)

    async def test_disabled_evolution_during_portrait_refresh_rejects_stale_result(self):
        self.profile["persona_evolved"] = {"base_prompt": "Evolved", "evolution_count": 1}
        self.replies = [self.portrait]
        self.during_send = lambda: self.m._cfg.update(v3_evolution_enabled=False)
        result = await self.process("portrait")
        self.assertIn("Evolved", str(self.sent[0]["messages"]))
        self.assertEqual(result["status"], "conflict")
        self.assertNotIn(self.portrait["content"], self.render())

    async def test_retired_setting_cannot_hide_forms_or_restore_old_context(self):
        self.profile["user_portrait_config"] = {"address_forms_enabled": False}
        self.profile["user_portrait"] = {
            "address_forms": {"forms": [{"form": "OldAlias"}]},
            "recent_context": {"content": "Expired", "updated_at": 1}}
        self.replies = [{"unchanged": True}]
        await self.process("portrait")
        prompt = str(self.sent[0]["messages"])
        self.assertNotIn("Expired", prompt)
        self.assertIn("OldAlias", prompt)

    def test_style_is_in_context_never_promoted_to_a_name(self):
        for rule in ('剧本台词：称呼用户为「领航员」。', 'A quotation: Call the user "Pilot".',
                     '称呼用户为「Pilot」只是示例。', 'Do not call the user "Pilot".'):
            self.profile["style_constraint"] = rule
            self.assertEqual(extract_style_address_form(effective(self.m, self.profile)), "")
            self.assertIn(rule, self.render())

    def test_same_style_only_legacy_emits_a_second_address_line(self):
        self.profile["style_constraint"] = 'Call the user "Navigator".'
        self.assertEqual(extract_style_address_form(self.profile), "Navigator")
        self.assertEqual(self.render().count("Navigator"), 1)
        self.assertEqual(extract_style_address_form(self.profile), "Navigator")

    def test_explicit_name_wins_in_chat_and_diary(self):
        self.app.state.config.user_name = "Sender"
        self.app.state.config.user_persona = {"name": "Global"}
        self.profile["style_constraint"] = 'In a play, call the user "Pilot".'
        for configured, expected in (("", "Global"), ("Local", "Local")):
            self.profile["user_persona"]["name"] = configured
            self.assertIn(expected, self.render())
            diary = MemoryManager._build_day_summary_context(
                self.m, "2026-01-01", 1, self.profile, self.app)
            self.assertEqual(diary["user_name"], expected)

    def test_query_compatibility_does_not_inject_history_or_identity(self):
        self.assertEqual(MemoryManager.build_retrieval_query(
            self.m, "  current  ", [{"role": "user", "content": "withdrawn"}],
            {"memory_anchor_keywords": ["stale"]}), "current")


class Agreement(unittest.IsolatedAsyncioTestCase):
    capture = identity.Identity.capture
    process = identity.Identity.process
    render = Continuity.render

    async def test_condition_is_available_on_an_unrelated_turn_without_tools(self):
        from src.memory.v3 import host
        from src.memory.v3.turns import TurnLedger

        # Seal the first page only after adding the agreement.
        with patch.object(host, "capture", return_value={}):
            identity.Identity.setUp(self)
        rule = "讨论设计时请先给草图，除非我要求文字说明。"
        turns = TurnLedger(self.chat)
        turn = turns.accept("single", [turns.instance], None, {"message": rule})
        mid = self.chat.append("user", rule, turn=turn)
        self.chat.append("assistant", "好。", turn=turn, speaker="unit", final_status="completed")
        self.work = host.capture(self.m, self.session, self.app, self.profile, reason="manual")
        self.work["locale"] = "zh"
        self.replies = [dict(self.portrait, content=rule, quote=rule, evidence=[f"single:{mid}"])]
        result = await self.process("portrait")
        self.assertEqual(result["results"].get("portrait"), "applied", result)
        self.assertIn(rule, self.render())
        self.m._cfg["v3_portrait_enabled"] = False
        self.assertNotIn(rule, self.render())
        self.assertEqual(len(self.sent), 1)


class GroundedTopics(unittest.TestCase):
    open_chat = withdrawal.Withdrawal.open_chat
    switch = withdrawal.Withdrawal.switch
    save_facts = withdrawal.Withdrawal.save
    message = topics.ProactiveRecallSourceTests.message

    def setUp(self):
        from datetime import date
        from src.core.topics import get_source

        withdrawal.Withdrawal.setUp(self)
        self.today = date.today()
        self.source = get_source("conversation_recall")
        session = SimpleNamespace(id="unit", profile_id="unit", storage_root=str(self.root), _store=self.chat)
        self.ctx = TopicSourceContext("unit", str(self.root), session=session, memory_manager=self.manager)
        self.manager._cfg["enabled"] = True

    def experience(self, row, **fields):
        return topics.ProactiveRecallSourceTests.experience(
            self, row, source="auto", is_manual=False, **fields)

    def test_command_uses_current_scope_and_revokes_old_pick(self):
        import asyncio
        from src.commands.base import dispatch_command

        row = self.message(12, "El taller de cerámica.", message_id=1)
        self.chat.save_all([row])
        fact = self.experience(row)
        self.save_facts(fact)
        app = SimpleNamespace(state=SimpleNamespace(memory_managers={"unit": self.manager}))

        def command():
            with (patch("src.config.profile_loader.load_profile_card", return_value={}),
                  patch("src.config.effective_config.get_effective_topic_discovery_config", return_value={})):
                return asyncio.run(dispatch_command("/topic recall", self.ctx.session, app)).context_for_llm

        candidate, = self.source.get_candidates(self.ctx)
        self.assertIn(row.content, command())
        fact.event_status = "completed"
        self.save_facts(fact)
        self.assertIsNone(self.source.resolve(candidate.item_id, self.ctx))
        self.assertIn(row.content, command())
        self.policy.restrict("single", 1, "no_proactive")
        self.assertNotIn(row.content, command())

    def test_same_evidence_reimported_does_not_reactivate_a_pending_pick(self):
        row = self.message(6, "I visited a studio.", message_id=1)
        self.chat.save_all([row])
        fact = self.experience(row, event_status="completed")
        self.save_facts(fact)
        previous, = self.source.get_candidates(self.ctx)
        self.switch("d")
        self.save_facts(fact)
        self.assertIsNone(self.source.resolve(previous.item_id, self.ctx))
        current, = self.source.get_candidates(self.ctx)
        self.assertIn(row.content, self.source.resolve(current.item_id, self.ctx).material)

    def test_reopening_legacy_restores_raw_topic_but_v3_rejects_its_pick(self):
        from src.memory.engine import EngineRegistry

        row = self.message(10, "I visited a gallery.", message_id=1)
        self.chat.save_all([row])
        self.ctx.memory_manager = None
        for engine, key in (("classic", "b"), ("v2", "c")):
            self.registry.activate(self.registry.inspect(), engine, "legacy")
            self.assertEqual(EngineRegistry(self.root, "unit").inspect().engine, engine)
            candidate, = self.source.get_candidates(self.ctx)
            self.assertIn(row.content, self.source.resolve(candidate.item_id, self.ctx).material)
            self.switch(key)
            self.ctx.memory_manager = self.manager
            self.assertIsNone(self.source.resolve(candidate.item_id, self.ctx))
            self.ctx.memory_manager = None
            self.assertFalse(self.source.get_candidates(self.ctx))

    def test_undated_experience_is_quotable_without_asserting_completion(self):
        row = self.message(19, "Un ensayo en el taller.", message_id=1)
        self.chat.save_all([row])
        self.save_facts(self.experience(row))
        candidate, = self.source.get_candidates(self.ctx)
        material = self.source.resolve(candidate.item_id, self.ctx)
        self.assertEqual(material.meta["event_status"], "unknown")
        self.assertIn(row.content, material.material)
        for text in (candidate.summary, material.material):
            self.assertTrue("未确认" in text or "unconfirmed" in text)
        self.policy.restrict("single", 1, "no_proactive")
        self.assertIsNone(self.source.resolve(candidate.item_id, self.ctx))

    def test_missing_manager_does_not_fall_back_to_classic_in_v3(self):
        self.chat.save_all([self.message(10, "I visited a gallery.", message_id=1)])
        self.ctx.memory_manager = None
        self.assertFalse(self.source.get_candidates(self.ctx))

    def test_completed_evidence_beats_punctuation_and_rechecks_permission(self):
        row = self.message(8, "染色完成，覆盖率 97%！", message_id=1)
        self.chat.save_all([row])
        self.save_facts(self.experience(row, event_status="completed"))
        candidate, = self.source.get_candidates(self.ctx)
        self.assertIn(row.content, self.source.resolve(candidate.item_id, self.ctx).material)
        self.ctx.memory_manager._cfg = {"enabled": False}
        self.assertIsNone(self.source.resolve(candidate.item_id, self.ctx))
        self.assertFalse(self.source.get_candidates(self.ctx))

    def test_rechecks_span_cooldown_and_discovery_switch(self):
        quote = "El mural está listo."
        row = self.message(22, "Draft. " + quote, message_id=1)
        self.chat.save_all([row])
        fact = self.experience(row, event_status="completed")
        fact.evidence[0].update(start_char=7, end_char=len(row.content), quote_hash=message_hash(quote))
        self.save_facts(fact)
        candidate, = self.source.get_candidates(self.ctx)
        material = self.source.resolve(candidate.item_id, self.ctx)
        self.assertIn(quote, material.material)
        self.assertNotIn("Draft", material.material)
        self.ctx.recently_used.add(candidate.ref)
        self.assertFalse(self.source.get_candidates(self.ctx))
        self.assertIsNone(self.source.resolve(candidate.item_id, self.ctx))
        self.ctx.recently_used.clear()
        self.ctx.config["enabled"] = False
        self.assertIsNone(self.source.resolve(candidate.item_id, self.ctx))
        self.ctx.config["enabled"] = True
        self.chat.save_all([self.message(22, "Changed.", message_id=1)])
        self.assertIsNone(self.source.resolve(candidate.item_id, self.ctx))

    def test_own_and_shared_statements_share_a_day_and_keep_speaker(self):
        mine = self.message(0, "I assembled a small telescope.", role="assistant", message_id=1)
        shared = self.message(0, "We aligned the mirrors.", message_id=2)
        self.chat.save_all([mine, shared])
        first = self.experience(mine, subject="self", event_status="completed")
        first.evidence[0].update(speaker_role="assistant")
        self.save_facts(first, self.experience(shared, subject="shared", event_status="completed"))
        values = [self.source.resolve(c.item_id, self.ctx) for c in self.source.get_candidates(self.ctx)]
        self.assertEqual({v.meta["speaker_role"] for v in values}, {"assistant","user"})

    def test_all_ages_respect_configured_candidate_cap(self):
        rows = [self.message(days, f"Plate {i} cooled.", message_id=i)
                for i, days in enumerate((1, 2, 180, 181), 1)]
        self.chat.save_all(rows)
        self.save_facts(*(self.experience(row, event_status="completed") for row in rows))
        candidates = self.source.get_candidates(self.ctx)
        ids = {self.source.resolve(item.item_id, self.ctx).meta["message_id"] for item in candidates}
        self.assertEqual(ids, {1, 2, 3, 4})
        self.ctx.config["candidate_cap"] = 1
        self.assertEqual(len(self.source.get_candidates(self.ctx)), 1)
        self.ctx.config["sources"] = {"conversation_recall": {"enabled": False}}
        self.assertIsNone(self.source.resolve(candidates[0].item_id, self.ctx))

    def test_plan_does_not_reenter_from_raw_history(self):
        row = self.message(8, "I finished the draft in a rehearsal.", message_id=1)
        self.chat.save_all([row])
        self.save_facts(self.experience(row, event_status="planned"))
        self.assertFalse(self.source.get_candidates(self.ctx))


    def test_proactive_scope_and_late_source_denial(self):
        source, ctx = self.source, self.ctx
        rows = [self.message(7, "We glazed the bowls.", message_id=1),
                self.message(9, "We tested a kiln.", message_id=2)]
        self.chat.save_all(rows)
        facts = [self.experience(row, event_status="completed")
                 for row in rows]
        facts[1].timeline["project_id"] = "unshared"
        self.save_facts(*facts)
        candidate, = source.get_candidates(ctx)
        self.assertIn(rows[0].content, source.resolve(candidate.item_id, ctx).material)
        self.policy.restrict("single", 1, "no_proactive")
        self.assertIsNone(source.resolve(candidate.item_id, ctx))
        self.assertFalse(source.get_candidates(ctx))
