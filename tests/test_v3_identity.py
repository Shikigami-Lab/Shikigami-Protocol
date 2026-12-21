"""Generation-local cognition with synthetic turns and an offline memory preset."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from src.config.prompt_loader import get_prompt
from src.memory.conversation_store import ConversationStore
from src.memory.engine import EngineRegistry
from src.memory.source_guard import bind_card
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import host
from src.memory.v3.budget import BudgetLedger, Limits
from src.memory.v3.store import V3Store
from src.memory.v3.turns import TurnLedger
from src.utils.persona_context import persona_prompt_parts


class Identity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())) / "profiles" / "unit"
        self.chat = ConversationStore(root)
        self.addCleanup(self.chat.close)
        reg = EngineRegistry(root, "unit")
        ver = reg.activate(reg.ensure(), "v3", "a" * 32)
        self.m = SimpleNamespace(_storage_root=root, _profile_id="unit", engine_registry=reg,
                                 engine_version=ver, facts=V3Store(reg, ver),
                                 _cfg={"enabled": True, "extraction_llm_preset": "memory"},
                                 _global_memory_cfg={})
        self.session = SimpleNamespace(profile_id="unit", conversation_store=self.chat)
        presets = {k: dict(model=k, base_url="https://unit.invalid/v1", api_key="offline",
                           max_tokens=512) for k in ("memory", "chat", "tools", "analysis")}
        cfg = SimpleNamespace(llm_presets=presets, get_llm_preset=presets.get,
                              get_active_llm_preset=lambda: presets["chat"])
        self.app = SimpleNamespace(state=SimpleNamespace(config=cfg, memory_managers={"unit": self.m}))
        self.profile = bind_card(dict(display_name="Unit", base_prompt="Describe the exhibits.",
                                      style_constraint="Use short sentences.",
                                      user_persona={"introduction": "I design labels."}), root)
        self.enterContext(patch.object(host, "_profile", side_effect=lambda s: deepcopy(self.profile)))
        self.policy = SourcePolicy(root, ver.profile_instance, profile_id="unit")
        turns = TurnLedger(self.chat)
        for query, answer in [("I always prefer square tags.", "I list the color first."),
                              ("Sort the next tray.", "Again I list the color first.")]:
            turn = turns.accept("single", [turns.instance], None, {"message": query})
            self.chat.append("user", query, turn=turn)
            self.chat.append("assistant", answer, turn=turn, speaker="unit", final_status="completed")
        self.work = host.capture(self.m, self.session, self.app, self.profile, reason="manual")
        self.work["locale"] = "en"
        self.ledger = BudgetLedger(root / "usage.db", Limits(), strict=False)
        self.sent, self.replies = [], []
        self.during_send = None
        self.portrait = dict(content="Prefers square tags.", evidence=["single:1"],
                             quote="prefer square tags", reason="Stated preference")
        self.evolution = dict(base_prompt="Describe the exhibits. Mention color first.",
                              core_anchor="Describe the exhibits.", anchor_preserved=True,
                              style_preserved=True, evidence=["single:2", "single:4"],
                              quote="color first", quotes={"single:4": "color first"},
                              reason="Repeated ordering")

    def capture(self, request):
        self.sent.append(json.loads(request.content))
        if self.during_send:
            self.during_send()
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(self.replies.pop(0))}}],
                                         "usage": {"prompt_tokens": 40, "completion_tokens": 15}})

    async def process(self, *requested):
        from src.memory.v3 import cognition
        return await cognition.process(self.app, self.session, self.m, self.work, list(requested),
                                       ledger=self.ledger, transport=httpx.MockTransport(self.capture))

    def history(self, kind="portrait"):
        from src.memory.v3 import cognition
        return cognition.history(self.m, self.profile, kind)

    def effective(self):
        from src.memory.v3 import cognition
        return cognition.effective(self.m, self.profile)

    def edit(self, content, revision):
        from src.memory.v3 import cognition
        return cognition.manual_edit(self.m, self.profile, "portrait", {"content": content},
                                     expected_revision=revision)

    def test_specialist_templates_are_bilingual(self):
        for key in ("portrait", "anchor", "evolution"):
            zh, en = [get_prompt("memory_cognition." + key, locale=x) for x in ("zh", "en")]
            self.assertTrue(zh and en and zh != en, key)

    async def test_portrait_only_template_route_and_replay(self):
        self.m._global_memory_cfg["v3_prompts"] = {"portrait": "Global marker"}
        self.profile["memory_config"] = {"v3_prompts": {"portrait": "Local {{char}} marker"}}
        original = deepcopy(self.profile)
        self.replies = [self.portrait]
        self.assertEqual((await self.process("portrait"))["status"], "completed")
        self.assertEqual((await self.process("portrait"))["requests"], 0)
        call, = self.sent
        self.assertEqual(call["model"], "memory")
        self.assertIn("Local Unit marker", str(call))
        self.assertNotIn("Global marker", str(call))
        self.assertIn("Use short sentences.", str(call))
        self.assertIn("I design labels.", str(call))
        self.assertEqual(self.effective()["user_portrait"]["content"], self.portrait["content"])
        self.assertEqual(self.history("evolution")["entries"], [])
        self.assertEqual(self.profile, original)

    async def test_anchor_progress_one_request_per_run_across_restart(self):
        self.work["requests_left"] = 1
        self.replies = [{"core_anchor": self.evolution["core_anchor"]}, self.evolution]
        first = await self.process("evolution")
        self.assertEqual((first["status"], first["requests"]), ("paused_budget", 1))
        self.assertNotIn("Mention color", str(self.effective()))
        self.m.facts = V3Store(self.m.engine_registry, self.m.engine_version)
        second = await self.process("evolution")
        self.assertEqual((second["status"], second["requests"]), ("completed", 1))
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(persona_prompt_parts(self.effective())[0], self.evolution["base_prompt"])
        self.assertEqual(self.history()["entries"], [])
        self.assertEqual((await self.process("evolution"))["requests"], 0)

    async def test_no_request_and_independent_switches(self):
        self.profile["user_portrait_config"] = {"enabled": False}
        self.m._cfg["v3_evolution_enabled"] = False
        await self.process()
        await self.process("portrait", "evolution")
        self.assertFalse(self.sent)
        self.m._cfg["v3_portrait_enabled"] = True
        self.replies = [self.portrait]
        self.assertEqual((await self.process("portrait", "evolution"))["requests"], 1)
        self.assertTrue(self.effective()["user_portrait_config"]["enabled"])

    async def test_manual_edit_during_send_wins_and_rejects_late_form(self):
        rev = self.history()["revision"]
        self.during_send = lambda: self.edit("Handwritten.", rev)
        self.replies = [self.portrait]
        self.assertEqual((await self.process("portrait"))["status"], "conflict")
        self.assertEqual(self.edit("Stale.", rev)["status"], "conflict")
        self.assertEqual(self.effective()["user_portrait"]["content"], "Handwritten.")

    async def test_history_and_rollback_preserve_evidence_until_withdrawal(self):
        from src.memory.v3 import cognition
        self.replies = [self.portrait]
        await self.process("portrait")
        self.edit("Reworded.", self.history()["revision"])
        current = self.history()
        version = max(e["version"] for e in current["entries"])
        result = cognition.rollback(self.m, self.profile, "portrait", version,
                                     expected_revision=current["revision"])
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.effective()["user_portrait"]["content"], self.portrait["content"])
        self.policy.restrict("single", 1, "no_record")
        redacted = self.history()
        self.assertNotIn("square", str(redacted) + str(self.effective()))
        self.assertNotIn("Reworded", str(redacted))
        self.assertNotEqual(cognition.rollback(self.m, self.profile, "portrait", version,
                                               expected_revision=redacted["revision"])["status"], "applied")

    async def test_reject_forged_quote_anchor_or_single_turn(self):
        self.profile["persona_evolved"] = {"core_anchor": self.evolution["core_anchor"]}
        for i, (kind, bad) in enumerate([
            ("portrait", dict(self.portrait, quote="triangle")),
            ("portrait", dict(self.portrait, evidence=["single:2"], quote="color first")),
            ("evolution", dict(self.evolution, anchor_preserved=False)),
            ("evolution", dict(self.evolution, style_preserved=False)),
            ("evolution", dict(self.evolution, core_anchor="Different")),
            ("evolution", dict(self.evolution, evidence=["single:2"]))]):
            self.replies = [bad]
            with self.subTest(i=i):
                self.assertEqual((await self.process(kind))["status"], "failed")
                self.assertFalse(self.history(kind)["entries"])

    def test_inherit_clean_legacy_then_suppress_unverifiable_derivatives(self):
        self.profile.update(user_portrait={"content": "Old label.", "refresh_count": 3,
                                           "recent_context": {"content": "Expired", "updated_at": 1}},
                            persona_evolved={"base_prompt": "Old habit.", "evolution_count": 1,
                                             "min_interval_turns": 90})
        card = self.effective()
        self.assertIn("Old label.", str(card))
        self.assertEqual(persona_prompt_parts(card)[0], "Old habit.")
        self.assertNotIn("Expired", str(card))
        self.policy.restrict("single", 1, "no_record")
        card = self.effective()
        self.assertNotIn("Old", str(card))
        self.assertEqual(card["persona_evolved"]["min_interval_turns"], 90)
        self.assertEqual(card["user_persona"], self.profile["user_persona"])

    async def test_host_one_call_per_run_then_ack_and_no_repeat(self):
        self.m._cfg["v3_max_requests"] = 1
        self.replies = [dict(operations=[], cognition=["portrait", "evolution"]),
                        {"core_anchor": self.evolution["core_anchor"]}, self.evolution, self.portrait]
        for expected in ("paused_budget", "paused_budget", "paused_budget", "completed", "idle"):
            result = await host.process(self.app, self.session, reason="manual", ledger=self.ledger,
                                        transport=httpx.MockTransport(self.capture))
            self.assertEqual(result["status"], expected, result)
        self.assertEqual([row["purpose"] for row in self.ledger.rows()],
                         ["memory_v3", "anchor", "evolution", "portrait"])
        self.assertEqual([call["model"] for call in self.sent], ["memory"] * 4)
        self.assertIn(self.evolution["base_prompt"], str(self.sent[-1]))
        self.assertNotIn("square tags", str(self.sent[1]))
        self.assertEqual(self.history()["current"]["content"], self.portrait["content"])

    async def test_revoked_before_or_during_send_rejects_without_writing(self):
        self.replies = [self.portrait]
        self.during_send = lambda: self.policy.restrict("single", 1, "no_record")
        self.assertEqual((await self.process("portrait"))["status"], "conflict")
        self.assertEqual((await self.process("portrait"))["status"], "conflict")
        self.assertFalse(self.history()["entries"])
        self.assertEqual(len(self.sent), 1)

    async def test_timed_out_send_cannot_be_replayed(self):
        def timeout():
            raise httpx.ReadTimeout("offline")
        self.during_send = timeout
        for _ in range(2):
            self.assertEqual((await self.process("portrait"))["status"], "interrupted")
        self.assertEqual(len(self.sent), 1)

    async def test_blank_override_uses_global_and_unchanged_is_durable(self):
        self.profile["memory_config"] = {"v3_prompts": {"portrait": "  "}}
        self.m._global_memory_cfg = {"v3_prompts": {"portrait": "Shared template"}}
        self.replies = [{"unchanged": True}]
        self.assertEqual((await self.process("portrait"))["results"]["portrait"], "unchanged")
        self.assertIn("Shared template", str(self.sent[0]))
        self.assertEqual((await self.process("portrait"))["requests"], 0)
        self.assertFalse(self.history()["entries"])

    async def test_evolution_rollback_and_masking_its_evidence(self):
        from src.memory.v3 import cognition
        self.profile["persona_evolved"] = {"core_anchor": self.evolution["core_anchor"]}
        self.replies = [self.evolution]
        await self.process("evolution")
        h = self.history("evolution")
        self.assertEqual(len(h["entries"][0]["sources"]), 2)
        result = cognition.rollback(self.m, self.profile, "evolution", 1, expected_revision=h["revision"])
        self.assertEqual(result["status"], "applied")
        self.assertEqual(persona_prompt_parts(self.effective())[0], self.profile["base_prompt"])
        self.policy.restrict("single", 2, "no_record")
        self.assertNotIn("Mention color", str(self.history("evolution")))
        self.assertFalse(any(e["can_rollback"] for e in self.history("evolution")["entries"]))

    async def test_no_change_to_old_engines(self):
        from src.memory.v3 import cognition
        legacy = SimpleNamespace(engine_version=SimpleNamespace(engine="v2"))
        self.assertIs(cognition.effective(legacy, self.profile), self.profile)
        self.assertEqual((await cognition.process(self.app, self.session, legacy, self.work,
                                                  ["portrait"]))["status"], "disabled")

    async def test_invalid_anchor_does_not_advance(self):
        self.replies = [{"core_anchor": "  "}]
        self.assertEqual((await self.process("evolution"))["status"], "failed")
        self.assertFalse(self.history("evolution")["entries"])
        self.assertEqual(len(self.sent), 1)

    async def test_edited_original_during_request_rejects_reply(self):
        self.during_send = lambda: self.profile.update(base_prompt="Revised card.")
        self.replies = [self.portrait]
        self.assertEqual((await self.process("portrait"))["status"], "conflict")
        self.assertFalse(self.history()["entries"])

    async def test_disabled_memory_and_edited_style_never_erase_manual_portrait(self):
        self.edit("Manual label.", self.history()["revision"])
        self.profile["style_constraint"] = "Plain prose."
        self.assertEqual(self.effective()["user_portrait"]["content"], "Manual label.")
        self.m._cfg["enabled"] = False
        self.assertNotIn("Manual label.", str(self.effective()))
        self.assertEqual((await self.process("portrait"))["status"], "disabled")
        self.assertFalse(self.sent)

    async def test_wrong_profile_card_is_never_overlaid_or_saved(self):
        from src.memory.engine import StaleEngine
        from src.memory.v3 import cognition
        other = bind_card(dict(self.profile), self.m._storage_root.parent / "other")
        revision = self.history()["revision"]
        with self.assertRaises(StaleEngine):
            cognition.effective(self.m, other)
        with self.assertRaises(StaleEngine):
            cognition.history(self.m, other, "portrait")
        result = cognition.manual_edit(self.m, other, "portrait", {"content": "Wrong owner"},
                                       expected_revision=revision)
        self.assertEqual(result["status"], "conflict")
        self.assertFalse(self.history()["entries"])

    async def test_manual_edit_across_generation_switch_conflicts(self):
        old = self.history()["revision"]
        self.edit("First generation.", old)
        old = self.history()["revision"]
        registry = self.m.engine_registry
        version = registry.activate(self.m.engine_version, "v3", "b" * 32)
        self.m.engine_version = version
        self.m.facts = V3Store(registry, version)
        self.assertEqual(self.edit("Stale page.", old)["status"], "conflict")
        self.assertFalse(self.history()["entries"])
        self.assertNotIn("First generation.", str(self.effective()))

    async def test_unrelated_denial_preserves_verified_evolution_and_manual_data(self):
        self.replies = [{"core_anchor": self.evolution["core_anchor"]}, self.evolution]
        self.edit("Manual.", self.history()["revision"])
        await self.process("evolution")
        extra = self.chat.append("user", "Check the shelf.")
        self.policy.restrict("single", extra, "no_record")
        self.assertEqual(self.effective()["user_portrait"]["content"], "Manual.")
        self.assertIn("Mention color", str(self.effective()))
        # Losing the user side of a cited turn also removes its reply as proof.
        self.policy.restrict("single", 1, "no_record")
        self.assertNotIn("Mention color", str(self.effective()))

    async def test_unsupported_json_does_not_add_history(self):
        self.replies = [dict(self.portrait, recent_context=["bad"])]
        self.assertEqual((await self.process("portrait"))["status"], "failed")
        self.assertFalse(self.history()["entries"])

    async def test_zero_task_budget_then_strict_unpriced_ledger_sends_nothing(self):
        self.work["requests_left"] = 0
        paused = await self.process("portrait")
        self.assertEqual((paused["status"], paused["requests"]), ("paused_budget", 0))
        self.work["requests_left"] = 1
        self.ledger = BudgetLedger(self.m._storage_root / "strict.db", Limits(profile_cost=100))
        self.assertEqual((await self.process("portrait"))["status"], "paused_budget")
        self.assertFalse(self.sent)

    async def test_projection_checks_only_its_own_sources_and_rejects_missing_proof(self):
        self.replies = [self.portrait]
        await self.process("portrait")
        with patch.object(self.m.facts, "read_snapshot", side_effect=AssertionError("full fact scan")):
            self.assertIn("Prefers square", str(self.effective()))
        with self.m.facts.transaction() as db:
            draft = json.loads(db.execute("SELECT draft FROM v3_cognition").fetchone()[0])
            draft["refs"] = []
            db.execute("UPDATE v3_cognition SET draft=?", (json.dumps(draft),))
        self.assertNotIn("Prefers square", str(self.effective()))
        self.assertNotIn("Prefers square", str(self.history()))
        self.assertFalse(self.history()["entries"][0]["can_rollback"])

    async def test_ephemeral_only_update_keeps_long_term_portrait(self):
        self.profile["user_portrait"] = {"content": "Prefers square tags."}
        self.replies = [dict(self.portrait, recent_context="Checking labels.")]
        await self.process("portrait")
        block = self.effective()["user_portrait"]
        self.assertEqual(block["content"], "Prefers square tags.")
        self.assertEqual(block["recent_context"]["content"], "Checking labels.")
        self.assertGreater(block["recent_context"]["updated_at"], 0)
