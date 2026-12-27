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
        for query, answer in [("Unit, I always prefer square tags.", "I list the color first."),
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

    def test_portrait_introduction_keeps_evidence_out_of_prose(self):
        from src.memory.v3.cognition import _portrait_prose, _candidate
        rows = {"r2":dict(content="The catalog calls it (r2).", role="user"),
                "r3":dict(content="Use the blue ink.", role="user")}
        self.assertEqual(_portrait_prose("Draws maps（r2、r3）. Model (r2) [R3] (blue).", rows),
                         "Draws maps. Model (r2) [R3] (blue).")
        data = dict(self.portrait, overview="A museum volunteer.", content="Likes squares [single:1].")
        draft, _ = _candidate(json.dumps(data), "portrait", {"fields":{}, "refs":[]}, self.profile, self.work["rows"])
        self.assertEqual(draft["fields"]["content"], "A museum volunteer.\n\nLikes squares.")
        self.assertEqual(len(draft["refs"]), 1)

    def test_review_binds_valid_rows_without_guessing_mistyped_quotes(self):
        from src.memory.v3.cognition import _candidate
        data = dict(content="Prefers square tags.", evidence=["single:1"], reason="Preference")
        def candidate(**changes):
            return _candidate(json.dumps(dict(data, **changes)), "portrait",
                              {"fields":{}, "refs":[]}, self.profile, self.work["rows"], review=True)
        draft, _ = candidate()
        self.assertEqual(draft["refs"][0]["id"], 1)
        with self.assertRaises(ValueError):
            candidate(evidence=["single:2"])
        with self.assertRaises(ValueError):
            candidate(evidence=["missing"])
        with self.assertRaises(ValueError):
            candidate(quote="invented words")

    def test_review_citation_restores_width_only_with_exact_id(self):
        from src.memory.v3.revisit import resolve_quotes
        data = dict(evidence=["a", "b"], quote="left,right", quotes={"b":"left,wrong"})
        resolve_quotes(data, {"a":{"content":"left，right"}, "b":{"content":"left，right"}})
        self.assertEqual(data["quote"], "left，right")
        self.assertEqual(data["quotes"]["b"], "left,wrong")

    async def test_reflection_can_support_but_not_replace_conversation(self):
        from src.memory.reflection_history import ReflectionHistory
        from src.memory.v3 import revisit
        self.m.reflections = ReflectionHistory(self.m._storage_root)
        self.m._cfg["reflection_history_enabled"] = True
        self.m.reflections.append("I keep noticing the color.", 1234567890)
        self.replies = [{"core_anchor": "Describe exhibits."},
                        dict(base_prompt=self.evolution["base_prompt"], reason="Order",
                             evidence=["r2","r4","r5"], anchor_preserved=True, style_preserved=True)]
        result = await revisit.review(self.app, self.session, self.m, "evolution",
                                      self.history("evolution")["revision"], ledger=self.ledger,
                                      transport=httpx.MockTransport(self.capture))
        self.assertEqual(result["results"].get("evolution"), "applied")
        entry = self.history("evolution")["entries"][0]
        self.assertEqual(entry["sources"][-1]["source"], "reflection")
        self.m._cfg["reflection_history_enabled"] = False
        self.assertEqual(self.history("evolution")["entries"][0]["status"], "withdrawn")

    async def test_feedback_and_own_reply_from_separate_turns(self):
        from src.memory.v3 import revisit
        self.replies = [{"core_anchor":"Describe exhibits."},
                        dict(base_prompt=self.evolution["base_prompt"], reason="Feedback",
                             evidence=["r1","r4"], anchor_preserved=True, style_preserved=True)]
        result = await revisit.review(self.app, self.session, self.m, "evolution",
                                      self.history("evolution")["revision"], ledger=self.ledger,
                                      transport=httpx.MockTransport(self.capture))
        self.assertEqual(result["results"]["evolution"], "applied")
        refs = self.history("evolution")["entries"][0]["sources"]
        self.assertEqual([r["speaker_role"] for r in refs], ["user", "assistant"])

    def test_small_page_keeps_complete_exchanges_across_time(self):
        from src.memory.v3.revisit import _sample_turns
        pool = [(dict(turn_id=t),0,role) for t in range(100) for role in ("a","b")]
        sample = _sample_turns(pool, 7)
        self.assertEqual([r["turn_id"] for r, _, _ in sample], [0,0,99,99,50,50])

    def test_review_capacity_is_in_text_not_number_of_messages(self):
        from src.memory.v3.revisit import _sample_turns
        pool = [(dict(turn_id=i), 0, role) for i in range(135) for role in ("a", "b")]
        self.assertCountEqual(_sample_turns(pool, 1000), pool)
        # Even the first exchange may be longer than a page. Keep its qualification.
        self.assertEqual(_sample_turns(pool[:2], 1), pool[:2])

    def test_a_standalone_reply_cannot_hide_the_user_from_portrait_review(self):
        from src.memory.v3.revisit import _sample_turns
        last = (dict(id=2, speaker_role="user"), 0, "Photo paper")
        pool = [(dict(id=1, speaker_role="assistant"), 0, "intro " * 200), last]
        self.assertEqual(_sample_turns(pool, 40, portrait=True), [last])

    async def test_no_sent_portrait_request_when_budget_exhausted(self):
        from src.memory.v3 import revisit
        ledger = BudgetLedger(self.m._storage_root / "no-budget.db", Limits(global_calls=0), strict=False)
        response = await revisit.review(self.app, self.session, self.m, "portrait",
                                        self.history()["revision"], ledger=ledger,
                                        transport=httpx.MockTransport(self.capture))
        self.assertEqual(response["status"], "paused_budget")
        self.assertEqual(response["requests"], 0)
        self.assertFalse(self.sent)

    async def test_manual_portrait_can_open_unseen_exchanges_without_replacing_previous_ids(self):
        from src.memory.v3 import revisit
        self.m._cfg.update(v3_page_chars=20, v3_max_requests=2)
        self.replies = [{"look": ["more"]}, {"unchanged": True}]
        result = await revisit.review(self.app, self.session, self.m, "portrait",
                                      self.history()["revision"], ledger=self.ledger,
                                      transport=httpx.MockTransport(self.capture))
        self.assertEqual(result["status"], "completed", result)
        first, second = [json.loads(req["messages"][-1]["content"])["input"] for req in self.sent]
        self.assertEqual(len(first["rows"]), 2)
        self.assertEqual(len(second["rows"]), 4)
        self.assertEqual(second["rows"]["r1"], first["rows"]["r1"])
        self.assertNotIn("unread_months", second)
        self.assertEqual(result["requests"], 2)
        self.assertFalse(self.history()["entries"])

    async def test_detailed_portrait_reason_is_not_a_reason_to_drop_the_update(self):
        reason = "The recurring preference concerns the printed layout. " * 12
        self.replies = [dict(self.portrait, reason=reason)]
        result = await self.process("portrait")
        self.assertEqual(result["results"]["portrait"], "applied")
        self.assertEqual(self.history()["entries"][0]["reason"], reason.strip())

    async def test_detailed_anchor_is_preserved_whole(self):
        from src.memory.v3 import revisit
        anchor = "Follow the original catalog order. " * 70 + "Except for seasonal exhibits."
        self.replies = [dict(core_anchor=anchor)]
        result = await revisit.review(self.app, self.session, self.m, "evolution",
                                      self.history("evolution")["revision"], anchor_only=True,
                                      ledger=self.ledger, transport=httpx.MockTransport(self.capture))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.effective()["persona_evolved"]["core_anchor"], anchor)

    def test_feedback_cannot_manufacture_character_change(self):
        from src.memory.v3.cognition import _evolution_evidence
        user = dict(source="single", turn_id="a", role="user")
        own = dict(user, role="assistant")
        self.assertFalse(_evolution_evidence([user, own, dict(own, source="reflection",turn_id="b")]))
        self.assertFalse(_evolution_evidence([user, dict(user, turn_id="b")]))
        self.assertTrue(_evolution_evidence([own, dict(user, turn_id="b")]))

    async def test_revisit_anchors_complete_turns_and_keeps_style(self):
        from src.memory.v3 import revisit
        self.replies = [{"core_anchor": "Describe exhibits."},
                        dict(base_prompt=self.evolution["base_prompt"], reason="Order",
                             evidence=["r2","r4"], anchor_preserved=True, style_preserved=True)]
        result = await revisit.review(self.app, self.session, self.m, "evolution",
                                      self.history("evolution")["revision"], ledger=self.ledger,
                                      transport=httpx.MockTransport(self.capture))
        self.assertEqual(result["results"].get("evolution"), "applied")
        active = self.effective()["persona_evolved"]
        self.assertEqual(active["style_constraint"], self.profile["style_constraint"])
        self.assertEqual(active["base_prompt"], self.evolution["base_prompt"])

    async def test_anchor_and_scheduled_check_do_not_force_changes(self):
        from src.memory.v3 import revisit
        self.profile["persona_evolved"] = {"min_interval_turns": 3}
        self.replies = [{"core_anchor": "Describe exhibits."}, {"unchanged":True}]
        options = dict(ledger=self.ledger, transport=httpx.MockTransport(self.capture))
        result = {"requests":0}
        await revisit.periodic(self.app,self.session,self.m,result,**options)
        state = self.history("evolution")
        self.assertEqual(state["current"]["core_anchor"], "Describe exhibits.")
        self.assertFalse(state["current"].get("base_prompt"))
        self.assertEqual(state["progress"]["turns"], 2)
        self.profile["persona_evolved"]["min_interval_turns"] = 2
        await revisit.periodic(self.app,self.session,self.m,result,**options)
        self.assertEqual(self.history("evolution")["progress"]["turns"], 0)
        await revisit.periodic(self.app,self.session,self.m,result,**options)
        self.assertEqual(len(self.sent), 2)
        audit = self.history("evolution")["progress"]["history"]
        self.assertEqual([row["outcome"] for row in audit], ["unchanged"])
        self.assertEqual(len(self.history("evolution")["entries"]), 1)

    async def test_filtered_draft_keeps_previous_revision(self):
        from src.memory.v3.transport import SendError
        with patch("src.memory.v3.specialist.generate", side_effect=SendError("content_filter")) as send:
            result = await self.process("portrait")
        self.assertEqual(result["reason"], "content_filter")
        send.assert_awaited_once()
        self.assertEqual(self.history()["entries"], [])

    async def test_review_survives_completion_of_a_different_turn(self):
        from src.memory.v3 import revisit
        turns = TurnLedger(self.chat)
        pending = turns.accept("single", [turns.instance], None, {"message":"What is on the shelf?"})
        self.chat.append("user", "What is on the shelf?", turn=pending)
        self.during_send = lambda: self.chat.append("assistant", "Two labels.", turn=pending,
                                                     speaker="unit", final_status="completed")
        self.replies = [dict(self.portrait, evidence=["r1"])]
        result = await revisit.review(self.app, self.session, self.m, "portrait",
                                      self.history()["revision"], ledger=self.ledger,
                                      transport=httpx.MockTransport(self.capture))
        self.assertNotIn("What is on the shelf?", str(self.sent[0]))
        self.assertEqual(result["results"], {"portrait":"applied"}, result)

    async def test_evolution_counts_a_concurrent_turn_in_the_next_interval(self):
        from src.memory.v3 import revisit
        self.profile["persona_evolved"] = {"core_anchor": "Describe exhibits."}
        turns = TurnLedger(self.chat)
        pending = turns.accept("single", [turns.instance], None, {"message":"Show the next tray."})
        self.chat.append("user", "Show the next tray.", turn=pending)
        self.during_send = lambda: self.chat.append("assistant", "Four tags.", turn=pending,
                                                     speaker="unit", final_status="completed")
        self.replies = [{"unchanged": True}]
        result = await revisit.review(self.app, self.session, self.m, "evolution",
                                      self.history("evolution")["revision"], ledger=self.ledger,
                                      transport=httpx.MockTransport(self.capture))
        self.assertEqual(result["results"], {"evolution":"unchanged"})
        self.assertEqual(self.history("evolution")["progress"]["turns"], 1)

    async def test_review_rejects_withdrawal_of_a_supplied_message(self):
        from src.memory.v3 import revisit
        self.during_send = lambda: self.policy.restrict("single", 1, "no_record")
        self.replies = [dict(self.portrait, evidence=["r1"])]
        result = await revisit.review(self.app, self.session, self.m, "portrait",
                                      self.history()["revision"], ledger=self.ledger,
                                      transport=httpx.MockTransport(self.capture))
        self.assertEqual(result["status"], "conflict")
        self.assertFalse(self.history()["entries"])

    async def test_revisit_uses_only_authorized_words_and_keeps_the_cursor(self):
        from src.memory.v3 import revisit
        self.replies = [dict(self.portrait, evidence=["r1"])]
        with self.m.facts.transaction() as db:
            before = list(db.execute("SELECT * FROM v3_frontiers"))
        result = await revisit.review(self.app, self.session, self.m, "portrait",
                                      self.history()["revision"], ledger=self.ledger,
                                      transport=httpx.MockTransport(self.capture))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.history()["current"]["content"], self.portrait["content"])
        self.assertIn("Again I list", str(self.sent[0]))
        with self.m.facts.transaction() as db:
            self.assertEqual(before, list(db.execute("SELECT * FROM v3_frontiers")))

    async def test_original_templates_single_contract_and_projection(self):
        self.profile["user_portrait"] = {"recent_context": {"content": "Expired", "updated_at": 1},
                                        "contextual_details": [{"summary": "Glossy tags", "keywords": ["tags"]}]}
        self.replies = [{"core_anchor": self.evolution["core_anchor"]}, self.evolution, self.portrait]
        result = await self.process("evolution", "portrait")
        self.assertEqual(result["status"], "completed")
        anchor, evolution, portrait = [str(c["messages"]) for c in self.sent]
        for sent, call, key in zip(self.sent, (anchor, evolution, portrait),
                             ("persona_evolution.anchor_extract", "memory_cognition.evolution", "memory_cognition.portrait")):
            self.assertIn(get_prompt(key, locale="en").split("$")[0].strip(), sent["messages"][0]["content"])
            self.assertNotIn("$", call)
        self.assertNotIn("I design labels", anchor)
        self.assertNotIn("anchor_preserved: false", evolution)
        self.assertNotIn("change_summary", evolution)
        self.assertIn("Look for counterexamples", evolution)
        self.assertIn("The host keeps the anchor", evolution)
        self.assertNotIn("Echo core_anchor exactly", evolution)
        self.assertNotIn("Glossy tags", portrait)
        self.assertNotIn("Expired", portrait)
        self.assertNotIn("contextual_details", self.sent[-1]["messages"][0]["content"])

    async def test_chinese_and_address_evidence_share_one_call(self):
        self.work["locale"] = "zh"
        self.replies = [dict(self.portrait, quote="Unit, I always prefer square tags",
                             address_forms=[{"form": "Unit", "count": 99}, {"form": "Uncited"}])]
        self.assertEqual((await self.process("portrait"))["requests"], 1)
        self.assertIn("以角色自己的视角", str(self.sent))
        self.assertNotIn("只输出 JSON 数组", str(self.sent))
        from src.core.user_portrait import list_address_form_names
        portrait = self.effective()["user_portrait"]
        self.assertEqual(list_address_form_names(portrait), ["Unit"])
        self.assertEqual(portrait["address_forms"]["forms"][0]["count"], 1)
        self.policy.restrict("single", 1, "no_record")
        self.assertNotIn("address_forms", self.effective()["user_portrait"])

    async def test_no_call_without_any_own_reply(self):
        self.work["rows"]["single:2"]["foreign_speaker"] = True
        self.work["rows"]["single:4"]["foreign_speaker"] = True
        result = await self.process("evolution")
        self.assertEqual(result["results"], {"evolution": "unchanged"})
        self.assertFalse(self.sent)

    def test_directional_corrections_keep_the_other_direction(self):
        from src.core.user_portrait import format_mutual_address_facts, list_address_form_names
        from src.memory.extraction_batches import message_hash
        from src.memory.v3 import cognition
        prior = {"fields": {}, "refs": []}
        key = "single:1"
        for quote, directions, active in [
            ("Kite, call me Kite too during races.", ["user_to_character", "character_to_user"], True),
            ("Don't call me Kite anymore.", ["character_to_user"], False),
        ]:
            row = dict(self.work["rows"][key], content=quote, content_hash=message_hash(quote),
                       start_char=0, end_char=len(quote))
            forms = [dict(form="Kite", direction=d, evidence=[key], context="races", active=active)
                     for d in directions]
            forms.append(dict(form="Kite", direction="character_to_user", evidence=["missing"], context="bad"))
            reply = dict(self.portrait, quote=quote, address_forms=forms)
            prior, _ = cognition._candidate(json.dumps(reply), "portrait", prior, self.profile, {key: row})
            text = format_mutual_address_facts(portrait_block=prior["fields"], locale="en")
            self.assertEqual(list_address_form_names(prior["fields"]), ["Kite"])
            self.assertIn('They addressed you as "Kite" (races)', text)
            self.assertEqual('You addressed them as "Kite"' in text, active)
            self.assertNotIn("bad", text)

    def test_conflicting_address_evidence_uses_verified_dates_not_response_order(self):
        from src.memory.extraction_batches import message_hash
        from src.memory.v3 import cognition
        rows, forms = {}, []
        for key, stamp, quote, active in [
            ("single:1", 1700000000, "Stop calling me Mint.", False),
            ("single:3", 1700086400, "You can call me Mint again.", True),
        ]:
            rows[key] = dict(self.work["rows"][key], timestamp=stamp, content=quote,
                             content_hash=message_hash(quote), start_char=0, end_char=len(quote))
            forms.append(dict(form="Mint", direction="character_to_user", active=active,
                              evidence=[key], observed_at=9999999999 if not active else 1))
        for order in (forms, forms[::-1]):
            reply = dict(self.portrait, evidence=list(rows), quote=rows["single:1"]["content"],
                         quotes={"single:3": rows["single:3"]["content"]}, address_forms=order)
            draft, _ = cognition._candidate(json.dumps(reply), "portrait", {"fields": {}, "refs": []},
                                            self.profile, rows)
            block = draft["fields"]["address_forms"]
            self.assertEqual(block["forms"][0]["observed_at"], 1700086400)
            self.assertFalse(block.get("stopped"))

    def test_address_counts_direct_citations_not_name_occurrences(self):
        from src.memory.extraction_batches import message_hash
        from src.memory.v3 import cognition
        first = "铃豆，展柜里的印章也叫铃豆。"
        for second, cited, expected in [
            ("换一张标签。", None, 1),
            ("印章标着铃豆。", ["single:1"], 1),
            ("铃豆，请换标签。", ["single:1", "single:3", "single:3"], 2),
        ]:
            with self.subTest(second=second):
                rows = {key: dict(self.work["rows"][key], content=text, content_hash=message_hash(text),
                                  start_char=0, end_char=len(text))
                        for key, text in [("single:1", first), ("single:3", second)]}
                form = {"form": "铃豆", "count": 99}
                if cited is not None:
                    form["evidence"] = cited
                reply = dict(self.portrait, evidence=list(rows), quote=first, quotes={"single:3": second},
                             address_forms=[form])
                draft, _ = cognition._candidate(json.dumps(reply), "portrait", {"fields": {}, "refs": []},
                                                self.profile, rows)
                self.assertEqual(draft["fields"]["address_forms"]["forms"][0]["count"], expected)

    async def test_ignore_obsolete_address_switch(self):
        self.profile["user_portrait_config"] = {"address_forms_enabled": False}
        self.replies = [dict(self.portrait, quote="Unit, I always prefer square tags", address_forms=[{"form": "Unit"}])]
        await self.process("portrait")
        self.assertIn("address_forms", self.effective()["user_portrait"])
        self.assertIn('"address_forms"', self.sent[0]["messages"][0]["content"])

    async def test_zh_baseline_and_legacy_override(self):
        self.work["locale"] = "zh"
        self.profile["persona_evolved"] = {"evolution_count": 2}
        self.profile["memory_config"] = {"v3_prompts": {"anchor": "Custom {{char}}"}}
        self.replies = [{"core_anchor": self.evolution["core_anchor"]}, {"unchanged": True}]
        self.assertEqual((await self.process("evolution"))["status"], "completed")
        self.assertIn("Custom Unit", str(self.sent[0]))
        rules = self.sent[1]["messages"][0]["content"]
        self.assertNotIn("本轮模式：基线复核", rules)
        self.assertIn("原稿只作对照", rules)
        self.assertNotIn("anchor_preserved: false", rules)
        self.assertNotIn("change_summary", rules)
        self.assertNotIn("$", rules)

    async def test_empty_layers_do_not_fabricate_revision(self):
        self.profile["user_portrait"] = {"content": self.portrait["content"]}
        self.replies = [dict(self.portrait, contextual_details=[], recent_context="", address_forms=[])]
        result = await self.process("portrait")
        self.assertEqual(result["results"]["portrait"], "unchanged")
        self.assertFalse(self.history()["entries"])

    async def test_evolution_excludes_portrait_only_address(self):
        self.profile["user_portrait"] = {"address_forms": {"forms": [{"form": "LabelBee", "count": 2}]}}
        self.profile["persona_evolved"] = {"core_anchor": self.evolution["core_anchor"]}
        self.replies = [self.evolution]
        self.assertEqual((await self.process("evolution"))["status"], "completed")
        self.assertNotIn("LabelBee", str(self.sent))

    async def test_revision_is_not_rejected_by_size_ratio(self):
        self.profile["persona_evolved"] = {"core_anchor": self.evolution["core_anchor"]}
        text = "I keep field notes. " * 100
        self.replies = [dict(self.evolution, base_prompt=text)]
        self.assertEqual((await self.process("evolution"))["status"], "completed")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.history("evolution")["current"]["base_prompt"], text.strip())

    def test_localized_specialist_override_inherits_per_language(self):
        from src.memory.v3 import cognition
        self.profile["memory_config"] = {"v3_prompts": {"evolution": {"en": "Local evolution"}}}
        self.m._global_memory_cfg = {"v3_prompts": {"evolution": {"zh": "全局演化"}}}
        for lang, marker in [("en", "Local evolution"), ("zh", "全局演化")]:
            self.assertIn(marker, cognition._rules(self.m, self.profile, "evolution", lang))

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

    async def test_independent_portrait_lines_and_manual_text_survive_withdrawal(self):
        self.replies = [dict(self.portrait, content="Square labels.\n\nOther exhibit.",
                             evidence=["single:1", "single:3"],
                             line_evidence=[["single:1"], ["single:3"]],
                             quotes={"single:3": self.work["rows"]["single:3"]["content"]})]
        await self.process("portrait")
        current = self.history()
        self.assertIn("Square labels.", current["current"]["content"])
        self.edit(current["current"]["content"] + "\nOwner note.", current["revision"])
        self.policy.restrict("single", 1, "no_record")
        visible = self.effective()["user_portrait"]["content"]
        self.assertNotIn("Square labels", visible)
        self.assertIn("Other exhibit.", visible)
        self.assertIn("Owner note.", visible)
        entry = self.history()["entries"][0]
        self.assertEqual(entry["status"], "partial")
        self.assertEqual(entry["content_after"], visible)
        self.assertFalse(entry["can_rollback"])
        self.assertEqual([r["id"] for r in entry["sources"]], [3])
        self.assertNotIn("Square labels.", str(entry))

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
        # The separately authored edit remains readable, not the withdrawn original.
        self.assertIn("Reworded", str(redacted))
        self.assertNotIn("Reworded", str(self.effective()))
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

    async def test_reflection_request_can_indirectly_trigger_evolution(self):
        self.m._cfg.update(v3_evolution_enabled=True, v3_evolution_interval=150)
        self.replies = [dict(operations=[], cognition=["evolution"]),
                        {"core_anchor": self.evolution["core_anchor"]}, self.evolution]
        result = await host.process(self.app, self.session, reason="reflection",
                                    ledger=self.ledger, transport=httpx.MockTransport(self.capture))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.effective()["persona_evolved"]["base_prompt"], self.evolution["base_prompt"])
        self.assertNotIn("persona_review", result)

    async def test_chat_wakeup_can_extract_anchor_without_maintenance(self):
        self.m._cfg.update(v3_evolution_enabled=True, v3_auto_enabled=True)
        self.replies = [dict(operations=[]), {"core_anchor": "Describe exhibits."}]
        result = await host.process(self.app, self.session, work=self.work, reason="auto",
                                    maintenance=False, ledger=self.ledger, transport=httpx.MockTransport(self.capture))
        self.assertEqual(result.get("persona_review"), "completed", result)
        self.assertEqual(result["requests"], 2)
        self.assertEqual(self.history("evolution")["current"]["core_anchor"], "Describe exhibits.")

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
        self.replies = [dict(self.portrait, content=["bad"])]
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
        self.assertNotIn("recent_context", block)
        self.assertFalse(self.history()["entries"])

    def test_character_repetition_does_not_reenable_a_stopped_name(self):
        from src.core.user_portrait import _stop_address
        from src.memory.v3.cognition import _apply_address_evidence
        fields = {"address_forms": {"forms": [{"form": "Quill", "direction": "character_to_user"}]}}
        _stop_address(fields["address_forms"], "character_to_user", "Quill", 1)
        response = dict(evidence=["r1"], quote="Morning.", address_forms=[
            dict(form="Quill", direction="character_to_user", evidence=["r2"])])
        refs = []
        _apply_address_evidence(response, {"r2":dict(role="assistant", timestamp=100, source="single",
                                                    content="Morning, Quill.")}, fields, refs)
        self.assertEqual(fields["address_forms"]["forms"], [])
        self.assertFalse(refs)

    async def test_separate_usage_evidence_is_not_a_user_biographical_claim(self):
        self.replies = [dict(self.portrait, address_forms=[
            dict(form="color", direction="character_to_user", evidence=["single:4"]),
            dict(form="color", direction="user_to_character", evidence=["single:4"])])]
        await self.process("portrait")
        items = self.history()["current"]["address_forms"]["forms"]
        self.assertEqual([(i["form"], i["direction"]) for i in items], [("color", "character_to_user")])
        self.assertIn(4, [r["id"] for r in self.history()["entries"][0]["sources"]])


class AddressRecall(unittest.IsolatedAsyncioTestCase):
    from tests.test_v3_recall import Recall as _fixture
    setUp = _fixture.setUp
    fact = _fixture.fact
    prompt = _fixture.prompt
    reflect = _fixture.reflect

    def test_stop_blocks_old_address_in_pins_reflection_and_review(self):
        from src.memory.v3 import cognition, revisit
        name = "Limefin"
        self.card["user_portrait"] = {"address_forms": {"forms": [
            {"form": name, "direction": "character_to_user"}]}}
        old = self.fact("Previously called Limefin", kind="address", weight=.95, pinned=True)
        other = self.fact("Keep folding paper", weight=.9, pinned=True)
        self.assertIn(old.content, self.prompt(name)[0])
        self.assertIn(old.content, revisit._background(self.m, self.card)["memory_facts"])
        state = cognition.history(self.m, self.card, "portrait")
        change = {"remove_address": {"form": name, "direction": "character_to_user"}}
        result = cognition.manual_edit(self.m, self.card, "portrait", change, expected_revision=state["revision"])
        self.assertEqual(result["status"], "applied")
        text, _ = self.prompt(name)
        self.assertNotIn(old.content, text)
        self.assertIn(other.content, text)
        self.assertNotIn(old.content, self.reflect(name))
        with patch.object(self, "card", cognition.effective(self.m, self.card)):
            self.assertNotIn(old.content, self.reflect(name))
        self.assertNotIn(old.content, revisit._background(self.m, self.card)["memory_facts"])
        self.assertIn(old.id, [f.id for f in self.m.get_address_facts()])
