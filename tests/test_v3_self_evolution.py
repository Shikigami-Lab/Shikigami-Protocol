"""A character looks back and changes itself, with synthetic chats and an offline model."""
import asyncio
from copy import deepcopy
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx

from src.memory.source_guard import revoke
from src.memory.v3 import cognition, decision, evolve, revisit
from src.utils.persona_context import get_persona_context_for_secondary_llm, persona_prompt_parts
from tests import test_v3_identity as fixture

ANCHOR, NOW = "A museum guide who never lies.", "I list colors first because I like showing off. I use short sentences."
LATER = "I still notice colors first. I ask what they want to see before I speak."

RECOLLECTION = "I notice a pause when people study the edge of a print."
TALE = "They kept asking for shapes, so I will ask first."


class SelfEvolution(IsolatedAsyncioTestCase):
    history = fixture.Identity.history
    effective = fixture.Identity.effective
    capture = fixture.Identity.capture

    def setUp(self):
        fixture.Identity.setUp(self)
        self.m._cfg["v3_self_evolution_enabled"] = True
        self.session.last_user_message_time = 0
        # Modules imported during this test must not retain a mocked get_locale.
        prefs = self.m._storage_root / "ui_prefs.json"
        prefs.write_text('{"locale":"en"}', encoding="utf-8")
        self.enterContext(patch("src.config.prompt_loader._PREFS_FILE", prefs))
        self.write = dict(draft=TALE, evidence=["r1", "r2"], reason="They wanted shapes.")

    def state(self):
        return evolve.state(self.app, self.m, self.profile)

    def confirm(self, /, **changes):
        return evolve.edit(self.m, self.profile, {"anchor": ANCHOR, "self": "Guide. " + NOW, **changes},
                           expected_revision=self.state()["revision"])

    async def look(self, *replies, about="Do I always list colors first?"):
        self.replies = list(replies)
        if "draft" in replies[-1]:
            old = replies[-1].get("target", self.state()["current"]["self"].removeprefix("Guide. "))
            self.replies.append({"reason":replies[-1].get("reason"),
                                 "edits":[{"op":"replace","before":old,"after":replies[-1].get("becomes", LATER)}],
                                 "let_go": replies[-1].get("let_go", [])})
        for i, reply in enumerate(self.replies):
            if "draft" in reply:
                self.replies.insert(i, dict(account=RECOLLECTION, evidence=reply.get("evidence", [])))
                break
        return await self.review(about)

    async def review(self, about="Exhibit preferences"):
        return await evolve.run(self.app, self.session, self.m, about,
                                ledger=self.ledger, transport=httpx.MockTransport(self.capture))

    def persona(self):
        return "\n".join(persona_prompt_parts(self.effective()))

    def test_original_persona_until_the_user_confirms(self):
        before = persona_prompt_parts(self.profile)
        self.assertEqual(persona_prompt_parts(self.effective()), before)
        self.assertFalse(self.state()["active"])
        self.assertFalse(evolve.available(self.app, self.session))
        self.assertEqual(self.confirm()["status"], "applied")
        text = self.persona()
        self.assertTrue(text.startswith("[What never changes]\n" + ANCHOR + "\n\n[Persona and voice]"))
        self.assertTrue(text.endswith("\nGuide. " + NOW))
        self.assertEqual(text.count(ANCHOR), 1)
        self.assertIn(NOW, get_persona_context_for_secondary_llm(self.effective()))
        self.assertNotIn("persona_self", self.profile)

    async def test_chat_rules_stay_in_anchor_when_voice_changes(self):
        anchor = ANCHOR + " Keep casual replies under 50 words. Tutorials are exempt."
        self.confirm(anchor=anchor)
        outcome = await self.look(self.write)
        self.assertEqual(outcome["status"], "changed")
        self.assertEqual(self.state()["current"]["anchor"], anchor)
        text = self.persona()
        self.assertEqual(text.count(anchor), 1)
        self.assertIn(LATER, text)
        self.assertNotIn(NOW, text)
        self.assertNotIn(self.profile["style_constraint"], text)

    def test_switching_off_restores_the_earlier_behavior_exactly(self):
        self.m._cfg["v3_self_evolution_enabled"] = False
        baseline = deepcopy(self.effective())
        self.m._cfg["v3_self_evolution_enabled"] = True
        self.confirm()
        self.m._cfg["v3_self_evolution_enabled"] = False
        self.assertEqual(self.effective(), baseline)
        self.assertFalse(evolve.active(self.m, self.profile))

    async def test_character_reads_its_past_and_rewrites_itself(self):
        self.confirm()
        result = await self.look(self.write)
        self.assertEqual(result["status"], "changed", result)
        self.assertEqual([c["model"] for c in self.sent], ["chat", "chat", "chat"])
        system, user = [m["content"] for m in self.sent[0]["messages"]]
        self.assertIn(ANCHOR, system)
        self.assertNotIn(NOW, system+user)
        self.assertNotIn(self.profile["base_prompt"], system+user)
        self.assertNotIn("original",json.loads(user)["input"])
        self.assertNotIn("current",json.loads(user)["input"])
        self.assertIn("Do I always list colors first?", system)
        rows = json.loads(user)["input"]["rows"]
        writing = json.loads(self.sent[1]["messages"][1]["content"])["input"]
        self.assertEqual(writing["account"], RECOLLECTION)
        self.assertEqual(writing["original"]["base_prompt"], self.profile["base_prompt"])
        self.assertEqual(writing["original"]["style_constraint"], self.profile["style_constraint"])
        self.assertNotIn("current", writing)
        self.assertNotIn(NOW, str(writing))
        self.assertNotIn(RECOLLECTION, self.persona())
        self.assertEqual({r["who"] for r in rows.values()}, {"me", "them"})
        text = self.persona()
        self.assertIn(LATER, text)
        self.assertNotIn(NOW, text)
        entry = self.state()["entries"][0]
        self.assertEqual((entry["triggered_by"], entry["reason"]), ("self", "They wanted shapes."))
        self.assertEqual((entry["self_before"], entry["self_after"]), ("Guide. "+NOW, "Guide. "+LATER))
        self.assertEqual(len(entry["sources"]), 2)
        self.assertNotIn("content", entry["sources"][0])

    async def test_monologue_is_kept_apart_from_the_persona(self):
        self.confirm()
        await self.look(self.write)
        self.assertNotIn(TALE, self.persona())
        self.assertEqual(self.state()["entries"][0]["independent"], TALE)
        self.assertEqual(self.state()["entries"][0]["account"], RECOLLECTION)
        system, user = [m["content"] for m in self.sent[-1]["messages"]]
        data = json.loads(user)["input"]
        self.assertEqual(data["current"], {"1":"Guide. "+NOW})
        self.assertEqual(data["draft"], TALE)
        self.assertEqual(data["original"]["base_prompt"], self.profile["base_prompt"])
        self.assertEqual(set(data["rows"]), {"r1", "r2"})
        self.assertIn(ANCHOR, system)
        self.confirm(self="I wait.")
        self.assertEqual(self.state()["entries"][0]["account"], "")

    async def test_character_may_keep_things_as_they_are(self):
        self.confirm()
        result = await self.look(self.write, {"op":"unchanged","reason":"I like it this way."})
        self.assertEqual(result, dict(status="unchanged", reason="I like it this way."))
        self.assertEqual(len(self.state()["entries"]), 1)

    async def test_agent_can_read_again_within_existing_request_budget(self):
        self.confirm()
        self.m._cfg["v3_max_requests"] = 5
        result = await self.look({"look":["library"]}, {"look":["library"]}, self.write)
        self.assertEqual(result["status"], "changed", result)
        self.assertIn('"look"', self.sent[0]["messages"][0]["content"])
        self.assertNotIn('"look"', self.sent[2]["messages"][0]["content"])
        self.m._cfg["v3_max_requests"] = 2
        self.assertEqual((await self.look({"look":["library"]}))["status"], "failed")

    async def test_fact_without_dialogue_and_followup_library_read(self):
        self.confirm()
        self.m.facts.add("Use a diagram for exhibit notes.")
        with patch.object(evolve, "_corpus", return_value=[]):
            result = await self.look(dict(self.write, evidence=["m1"]))
        self.assertEqual(result["status"], "changed", result)
        first = json.loads(self.sent[0]["messages"][1]["content"])["input"]
        self.assertEqual(first["without_quotes"], ["m1"])
        self.assertFalse(first["rows"])
        self.m.facts.add("Label the turntable on both sides.")
        result = await self.look({"look":["library"]}, dict(self.write, evidence=["m2"]),
                                 {"op":"unchanged", "reason":"Enough."})
        self.assertEqual(result["status"], "unchanged",result)
        start, extra = [json.loads(call["messages"][1]["content"])["input"]
                        for call in self.sent[-4:-2]]
        self.assertEqual(list(start["memories"]), ["m2"])
        self.assertEqual(set(extra["memories"]), {"m1","m2"})
        self.assertEqual(start["review"]["added_or_updated"], ["m2"])

    async def test_new_question_uses_existing_local_recall(self):
        self.confirm()
        from src.memory.v3 import recall
        self.m.facts.add("Draw sectional maps of the gallery.")
        with patch.object(recall, "select", wraps=recall.select) as select:
            result = await self.look({"look":["sectional maps"]}, self.write)
        self.assertEqual(result["status"], "changed", result)
        self.assertFalse(select.call_args.kwargs.get("allow_remote", False))
        extra = json.loads(self.sent[-3]["messages"][1]["content"])["input"]
        self.assertEqual(extra["last_read"]["matches"], ["m1"])

    async def test_only_completed_reviews_advance_the_reading_checkpoint(self):
        self.confirm()
        await self.look(self.write, {"op":"unchanged","reason":"Stable."})
        self.chat.append("user", "Check the west gallery.")
        self.chat.append("assistant", "I moved the labels.")
        self.assertEqual((await self.look({"draft":"x","evidence":["r404"]}))["status"], "failed")
        await self.look(self.write)
        for call in (self.sent[-4],self.sent[-3]):
            data = json.loads(call["messages"][1]["content"])["input"]
            self.assertFalse(data["review"]["first"])
            self.assertEqual(data["review"]["new_messages"], 2)
            self.assertEqual(len(data["rows"]), 2)
            self.assertNotIn("square tags", str(data["rows"]))

    async def test_unsupported_or_malformed_drafts_change_nothing(self):
        self.confirm()
        for bad in (dict(self.write, evidence=["r99"]), dict(self.write, evidence=[]),
                    dict(self.write, draft=""), dict(self.write, draft=123), dict(self.write, reason=None)):
            result = await self.look(bad)
            self.assertEqual(result, dict(status="failed", reason="invalid_reply"))
        self.assertIn(NOW, self.persona())

    async def test_long_current_body_can_survive_a_local_change(self):
        body = "".join(f"【展区{i}】开门时先检查模型底座。\n" for i in range(450))
        self.confirm(self=body + "先说颜色。")
        later = body + "先问想看哪个模型。"
        with patch.object(evolve, "get_locale", return_value="zh"):
            result = await self.look(dict(self.write, target="先说颜色。", becomes="先问想看哪个模型。"))
        self.assertEqual(result["status"], "changed", result)
        self.assertEqual(self.state()["current"], {"anchor": ANCHOR, "self": later})
        self.assertNotIn("不超过 3000 字", self.sent[-1]["messages"][0]["content"])

    async def test_shorter_draft_without_let_go_is_applied_and_reversible(self):
        body = "细节" + "原文" * 1586
        self.confirm(self=body)
        short = dict(self.write, target=body[2:], becomes="片段" * 720)
        self.assertEqual((await self.look(short))["status"], "changed")
        view = self.state()
        entry = view["entries"][0]
        self.assertEqual(entry["self_before"], body)
        self.assertEqual(entry["self_after"], "细节"+short["becomes"])
        self.assertTrue(entry["can_rollback"])
        evolve.rollback(self.m, self.profile, entry["version"], expected_revision=view["revision"])
        self.assertIn(body, self.persona())

    async def test_explicit_let_go_is_preserved(self):
        self.confirm()
        change = dict(self.write, let_go=["展厅沿革"])
        self.assertEqual((await self.look(change))["status"], "changed")
        self.assertEqual(self.state()["entries"][0]["let_go"], change["let_go"])
        self.assertIn(ANCHOR, self.persona())

    async def test_local_changes_preserve_unedited_sections_and_anchor(self):
        self.confirm(self="Quiet.\nCurious.\nIndependent.")
        for old, new in [("Quiet.", "Loud."), ("Independent.", "Direct.")]:
            result = await self.look(self.write, {"reason":"They wanted shapes.", "edits":[{"op":"replace","before":old,"after":new}]})
            self.assertEqual(result["status"], "changed", result)
            self.assertIn("Curious.", self.persona())
            self.assertIn(ANCHOR, self.persona())
        self.assertEqual(self.state()["current"]["self"], "Loud.\nCurious.\nDirect.")
        self.assertEqual(self.profile["base_prompt"], "Describe the exhibits.")

    async def test_ambiguous_or_old_protocol_never_overwrites_the_body(self):
        self.confirm(self="aaaa")
        for bad in ({"growth":"Something"}, {"self":"Replacement."},
                    {"reason":"They wanted shapes.", "edits":[{"op":"replace","before":"aaa","after":"Gone"}]}):
            result = await self.look(self.write, bad)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(self.state()["current"]["self"], "aaaa")

    async def test_layered_history_migrates_only_after_a_successful_edit(self):
        self.confirm()
        with self.m.facts.transaction() as db:
            row = db.execute("SELECT draft FROM v3_cognition WHERE kind='self'").fetchone()
            old = json.loads(row[0])
            old["layered"] = True
            db.execute("UPDATE v3_cognition SET draft=? WHERE kind='self'", (json.dumps(old),))
        before = self.state()["current"]["self"]
        self.assertIn(NOW, before)
        base = self.profile["base_prompt"]
        self.assertEqual(before.count(base), 1)
        await self.look(self.write, {"reason":"They wanted shapes.", "edits":[{"op":"replace","before":base, "after":"New opening."}]})
        self.assertTrue(self.state()["current"]["self"].startswith("New opening."))
        self.assertIn(NOW, self.persona())
        self.assertEqual(self.profile["base_prompt"], base)
        self.assertEqual(self.state()["entries"][0]["self_before"],before)

    async def test_initial_anchor_needs_no_turn_and_is_not_generated_twice(self):
        self.replies = [{"core_anchor": ANCHOR}]
        for _ in range(2):
            await revisit.initialize_anchor(self.app,self.session,self.m,ledger=self.ledger,
                                            transport=httpx.MockTransport(self.capture))
        self.assertEqual(len(self.sent),1)
        self.assertTrue(self.state()["active"])
        self.assertEqual(self.state()["current"]["anchor"], ANCHOR)
        self.assertIn(self.profile["base_prompt"], self.persona())

    async def test_periodic_and_manual_use_same_current_body(self):
        self.confirm()
        self.m._cfg["v3_evolution_interval"] = 1
        with patch.object(evolve, "run", return_value=dict(status="unchanged",reason="Stable")) as run:
            await revisit.periodic(self.app,self.session,self.m,dict(requests=0))
            await asyncio.gather(*evolve._tasks(self.app).values())
            self.assertEqual(run.await_count,1)
            self.assertEqual(revisit.progress(self.m,self.profile)["turns"],0)
            self.assertTrue(evolve.start_review(self.app,self.session,"manual"))
            await asyncio.gather(*evolve._tasks(self.app).values())
            self.assertEqual(run.await_count,2)
        self.assertEqual(self.state()["current"]["self"], "Guide. "+NOW)

    async def test_author_edits_survive_successive_reviews(self):
        self.confirm()
        for n in range(3):
            self.profile["base_prompt"] = f"Guide at gallery {n}."
            note = f"I now visit room {n}."
            result = await self.look(dict(self.write, becomes=note))
            self.assertEqual(result["status"], "changed")
            for call in self.sent[-1:]:
                self.assertEqual(json.loads(call["messages"][1]["content"])["input"]["original"]["base_prompt"],
                                 self.profile["base_prompt"])
            self.assertIn(note, self.persona())
            self.assertEqual(self.persona().count(ANCHOR), 1)

    def test_add_preserves_anchor_text_and_no_wholesale_or_empty_writes(self):
        src = "North. South."
        add = {"op":"add","before":"South.","after":"West."}
        self.assertEqual(evolve._apply_edits(src,[add]), src+"\n\nWest.")
        for bad in ([dict(add,op="delete")], [dict(add,op="replace",after=" ")],
                    [dict(add,op="replace",before=src)], [add,add],
                    [dict(add,op="replace",before=x) for x in ("North.","South.")]):
            with self.assertRaises(evolve._Stop):
                evolve._apply_edits(src,bad)

    async def test_numbered_paragraph_survives_manual_append_and_later_withdrawal(self):
        self.confirm(**{"self": "Guide.\nPause.\nPause."})
        edit = {"reason": "A change of pace.", "edits": [
            {"op":"replace", "paragraph":3, "after":"Walk slowly."}]}
        self.assertEqual((await self.look(self.write, edit))["status"], "changed")
        self.assertEqual(self.state()["current"]["self"], "Guide.\nPause.\nWalk slowly.")
        self.confirm(**{"self":"Guide.\nPause.\nWalk slowly.\nI prefer quiet rooms."})
        self.policy.restrict("single", 1, "deny_model")
        self.assertNotIn("Walk slowly.", self.persona())
        self.assertIn("I prefer quiet rooms.", self.persona())
        entry = self.state()["entries"][0]
        self.assertEqual(entry["status"], "partial")
        self.assertFalse(entry["can_rollback"])
        self.assertEqual(entry["self_after"], self.state()["current"]["self"])
        self.assertNotIn("Walk slowly.", str(entry))
        self.assertNotIn("independent", entry)
        self.assertIn("Pause.", self.persona())

    async def test_reordering_manual_sections_keeps_both_independent_sources(self):
        self.confirm(**{"self":"Guide.\nNorth.\nSouth."})
        for index, word, ref in [(2, "Visit the dam.", "r1"), (3, "Look for seals.", "r4")]:
            result = await self.look(dict(self.write, evidence=[ref]), {
                "reason":"Changed itinerary.", "edits":[dict(op="replace", paragraph=index, after=word)]})
            self.assertEqual(result["status"], "changed")
        self.confirm(**{"self":"Look for seals.\nGuide.\nVisit the dam."})
        self.policy.restrict("single", 4, "no_record")
        self.assertNotIn("Look for seals.", self.persona())
        self.assertIn("Visit the dam.", self.persona())
        self.assertIn("Guide.", self.persona())

    async def test_a_competing_edit_wins(self):
        self.confirm()

        def edit():
            if len(self.sent) == 2:
                self.confirm(self="I wait.")
        self.during_send = edit
        result = await self.look(self.write)
        self.assertEqual(result, dict(status="failed", reason="source_changed"))
        self.assertIn("I wait.", self.persona())

    async def test_withdrawn_source_returns_to_the_previous_self(self):
        self.confirm()
        await self.look(self.write)
        middle = "I ask first, and then I show off anyway."
        # Only this later version rests on the second reply.
        await self.look(dict(self.write, becomes=middle, let_go=["color routine"], evidence=["r4"]))
        self.assertIn(middle, self.persona())
        self.policy.restrict("single", 4, "no_record")
        self.assertIn(LATER, self.persona())
        view = self.state()
        self.assertEqual([e["status"] for e in view["entries"]], ["withdrawn", "applied", "applied"])
        self.assertNotIn("self_after", view["entries"][0])
        self.policy.restrict("single", 1, "no_record")
        self.policy.restrict("single", 2, "no_record")
        self.assertIn(NOW, self.persona())
        self.assertTrue(self.state()["active"])
        self.sent.clear()
        await self.look(dict(self.write, draft="A guide who watches quietly.", evidence=["r1"]), {"op":"unchanged","reason":"No."})
        self.assertNotIn(LATER, str(self.sent))
        self.assertNotIn(middle, str(self.sent))
        self.assertNotIn(TALE, str(self.sent))
        self.assertEqual(json.loads(self.sent[-1]["messages"][1]["content"])["input"]["original"]["base_prompt"], self.profile["base_prompt"])

    async def test_removing_one_source_preserves_other_paragraphs_and_anchor(self):
        self.confirm(**{"self": "Guide.\nDisplay cards."})
        change = dict(reason="New exhibit.", edits=[
            dict(op="add", before="Display cards.", after="Offer a tour.")])
        result = await self.look(self.write, change)
        self.assertEqual(result["status"], "changed", result)
        self.assertIn("Offer a tour.", self.persona())
        self.policy.restrict("single", 1, "deny_model")
        self.assertNotIn("Offer a tour.", self.persona())
        self.assertIn("Display cards.", self.persona())
        self.assertEqual(self.state()["current"]["anchor"], ANCHOR)
        self.assertNotIn(TALE, str(self.state()))

    async def test_retained_persona_can_evolve_without_rereading_deleted_chat(self):
        self.confirm()
        # One independently retained citation. A deleted parent can invalidate
        # the audience proof of a second, surviving reply in the same turn.
        first = dict(self.write, evidence=["r1"])
        self.assertEqual((await self.look(first))["status"], "changed")
        self.assertTrue(self.chat.delete_by_id(1))
        self.assertIn(LATER, self.persona())
        self.sent.clear()
        newer = LATER + " I pause before the next exhibit."
        result = await self.look(dict(self.write, becomes=newer))
        self.assertEqual(result["status"], "changed", result)
        self.assertNotIn("prefer square tags", str(self.sent))
        self.assertIn(newer, self.persona())
        self.policy.restrict("single", 1, "deny_model")
        self.assertIn(NOW, self.persona())
        self.assertNotIn(newer, str(self.state()))

    async def test_retained_persona_can_evolve_after_ordinary_chat_edit(self):
        self.confirm()
        self.assertEqual((await self.look(self.write))["status"], "changed")
        messages = self.chat.get_all()
        messages[0].content = "Please sort labels."
        self.chat.save_all(messages)
        self.assertIn(LATER, self.persona())
        self.sent.clear()
        newer = LATER + " I will arrange a second tray."
        result = await self.look(dict(self.write, becomes=newer))
        self.assertEqual(result["status"], "changed", result)
        self.assertNotIn("prefer square tags", str(self.sent))
        self.assertIn(newer, self.persona())

    async def test_live_evidence_deleted_during_settlement_is_not_retained(self):
        self.confirm()
        def remove():
            if len(self.sent) == 2:
                self.chat.delete_by_id(1)
        self.during_send = remove
        self.assertEqual((await self.look(self.write))["status"], "failed")
        self.assertIn(NOW, self.persona())

    async def test_run_text_is_gated_by_the_actual_result_version(self):
        self.confirm()
        real_run = evolve.run
        async def local(*args, **kwargs):
            return await real_run(*args, **kwargs, ledger=self.ledger, transport=httpx.MockTransport(self.capture))
        self.replies = [dict(account=RECOLLECTION, evidence=["r1","r2"]), self.write, {"reason":"They wanted shapes.", "edits":[{"op":"replace","before":NOW,"after":LATER}], "let_go": []}]
        with patch.object(evolve, "run", local):
            self.assertTrue(evolve.start(self.app, self.session, "Review the blue arch.", "chat"))
            await asyncio.gather(*evolve._tasks(self.app).values())
        before = self.state()["runs"][0]
        self.assertEqual(before["status"], "changed")
        self.assertEqual(before["reason"], self.write["reason"])
        self.policy.restrict("single", 1, "no_record")
        after = self.state()
        self.assertNotIn("blue arch", str(after))
        self.assertNotIn(self.write["reason"], str(after))
        self.assertEqual(after["runs"][0]["status"], "changed")

    async def test_withdrawal_during_settlement_never_saves_a_new_body(self):
        self.confirm()
        def withdraw():
            if len(self.sent) == 3:
                self.policy.restrict("single", 1, "no_record")
        self.during_send = withdraw
        result = await self.look(self.write)
        self.assertEqual(result["status"], "failed")
        self.assertIn(NOW, self.persona())
        self.assertNotIn(TALE, str(self.state()))

    async def test_edited_base_reaches_settlement_without_manual_confirmation(self):
        self.confirm()
        self.profile["base_prompt"] = "A garden guide."
        result = await self.look(self.write)
        self.assertEqual(result["status"], "changed")
        material = json.loads(self.sent[-1]["messages"][1]["content"])["input"]
        self.assertEqual(material["original"]["base_prompt"], "A garden guide.")
        self.assertFalse(self.state()["authored_changed"])

    async def test_editing_the_original_card_keeps_the_present_self(self):
        self.confirm()
        await self.look(self.write)
        self.profile["base_prompt"] = "Describe the garden."
        self.assertIn(LATER, self.persona())
        view = self.state()
        self.assertTrue(view["authored_changed"])
        self.assertIn("Describe the garden.", view["base"])
        evolve.keep(self.m, self.profile, expected_revision=view["revision"])
        self.assertFalse(self.state()["authored_changed"])
        self.assertIn(LATER, self.persona())

    async def test_history_can_be_restored_and_reset(self):
        self.confirm()
        await self.look(self.write)
        view = self.state()
        self.assertEqual(evolve.rollback(self.m, self.profile, 2, expected_revision="stale")["status"], "conflict")
        self.assertEqual(evolve.rollback(self.m, self.profile, 2, expected_revision=view["revision"])["status"], "applied")
        self.assertIn(NOW, self.persona())
        evolve.reset(self.m, self.profile, expected_revision=self.state()["revision"])
        self.assertIn("Describe the exhibits.", self.persona())
        view = self.state()
        self.assertTrue(view["entries"][0]["can_rollback"])
        evolve.rollback(self.m, self.profile, view["entries"][0]["version"], expected_revision=view["revision"])
        self.assertIn(NOW, self.persona())

    async def test_interval_reviews_stop_once_the_character_decides(self):
        self.replies = [{"core_anchor": "Describe the exhibits."}, self.evolution]
        self.confirm()
        with patch.object(evolve, "active", return_value=False):
            self.assertEqual((await fixture.Identity.process(self, "evolution"))["results"]["evolution"], "applied")
        self.work["key"] += "b"
        self.sent.clear()
        self.assertEqual((await fixture.Identity.process(self, "evolution"))["results"], {"evolution": "disabled"})
        result = dict(requests=0)
        await revisit.periodic(self.app, self.session, self.m, result)
        self.assertEqual((result, self.sent), (dict(requests=0), []))
        self.assertIn(NOW, self.persona())

    async def test_memory_page_is_not_offered_the_old_evolution(self):
        self.confirm()
        self.replies = [dict(operations=[])]
        decide = decision.make_decider(self.m, self.profile, self.app, self.ledger,
                                       transport=httpx.MockTransport(self.capture))
        self.work["_admit_send"] = lambda: True
        await decide(self.work, dict(unresolved=[], reads=[]))
        self.assertEqual(json.loads(self.sent[0]["messages"][1]["content"])["cognition_enabled"], ["portrait"])

    async def test_review_stopped_before_dispatch_does_not_spend_a_daily_slot(self):
        from src.memory.v3.budget import BudgetLedger, Limits
        self.confirm()
        self.m._cfg["v3_self_evolution_daily"] = 1
        ledger = BudgetLedger(self.m._storage_root / "blocked.db", Limits(global_calls=0), strict=False)
        self.assertTrue(evolve.start_review(self.app, self.session, "periodic", ledger=ledger,
                                            transport=httpx.MockTransport(self.capture)))
        await asyncio.gather(*evolve._tasks(self.app).values())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.state()["runs"][0]["reason"], "budget")
        self.assertEqual(self.state()["used"], 0)

    async def test_manual_reviews_are_independent_of_automatic_quota(self):
        self.confirm()
        self.m._cfg["v3_self_evolution_daily"] = 1

        async def review(app, session, m, about, *, run_id):
            with m.facts.transaction() as db:
                db.execute("UPDATE v3_self_runs SET requests=2 WHERE id=?", (run_id,))
            return dict(status="unchanged")

        with patch.object(evolve, "run", review):
            for origin, expected in [("manual", 0), ("reflection", 1), ("manual", 1), ("manual", 1)]:
                self.assertTrue(evolve.start_review(self.app, self.session, origin))
                self.assertFalse(evolve.start_review(self.app, self.session, "manual"))
                await asyncio.gather(*evolve._tasks(self.app).values())
                self.assertEqual(self.state()["used"], expected)
            self.assertFalse(evolve.start_review(self.app, self.session, "periodic"))
            self.assertFalse(evolve.available(self.app, self.session))
            self.m._cfg["enabled"] = False
            self.assertFalse(evolve.start_review(self.app, self.session, "manual"))

    async def test_background_run_is_single_limited_and_recorded(self):
        self.confirm()
        self.m._cfg["v3_self_evolution_daily"] = 2
        gate = asyncio.Event()

        async def run(app, session, m, about, *, run_id):
            await gate.wait()
            with m.facts.transaction() as db:
                db.execute("UPDATE v3_self_runs SET requests=2 WHERE id=?", (run_id,))
            return dict(status="unchanged", reason="Fine.")
        with patch.object(evolve, "run", run):
            self.assertFalse(evolve.start(self.app, self.session, "  ", "chat"))
            self.assertTrue(evolve.start(self.app, self.session, "Am I\n loud?" * 40, "chat"))
            self.assertFalse(evolve.start(self.app, self.session, "Again?", "reflection"))
            self.assertTrue(self.state()["running"])
            gate.set()
            await asyncio.gather(*evolve._tasks(self.app).values())
            view = self.state()
            self.assertEqual([r["status"] for r in view["runs"]], ["unchanged"])
            self.assertEqual(set(view["runs"][0]), {"started", "finished", "status"})
            self.assertEqual((view["used"], view["running"]), (1, False))
            self.assertFalse(evolve.worth_another_look(self.m, self.session))
            self.session.last_user_message_time = 9e9
            self.assertTrue(evolve.worth_another_look(self.m, self.session))
            self.assertTrue(evolve.start(self.app, self.session, "Quiet?", "reflection"))
            await asyncio.gather(*evolve._tasks(self.app).values())
            self.assertFalse(evolve.available(self.app, self.session))

    async def test_an_interrupted_run_is_closed(self):
        self.confirm()
        with patch.object(evolve, "run", side_effect=asyncio.CancelledError):
            evolve.start(self.app, self.session, "Am I loud?", "chat")
            await asyncio.gather(*evolve._tasks(self.app).values(), return_exceptions=True)
        self.assertEqual([(r["status"], r["reason"]) for r in self.state()["runs"]], [("failed", "interrupted")])
        self.assertTrue(evolve.available(self.app, self.session))

    async def test_imported_messages_without_turns_can_be_evidence(self):
        self.confirm()
        self.chat.append("user", "Why do you always start with the turquoise one?")
        self.chat.append("assistant", "Turquoise is the first thing I see.")
        result = await self.look(self.write)
        self.assertEqual(result["status"], "changed", result)
        rows = json.loads(self.sent[0]["messages"][1]["content"])["input"]["rows"]
        self.assertTrue(any("turquoise" in r["text"] for r in rows.values()))

    async def test_reflections_stay_out_of_dialogue_and_withdraw_dependent_drafts(self):
        from src.memory.reflection_history import ReflectionHistory
        self.confirm()
        self.m.reflections = ReflectionHistory(self.m._storage_root)
        self.m.reflections.append("Maybe I talk over them.", 1234567890)
        await self.look(self.write, {"op":"unchanged","reason":"No."})
        self.assertNotIn("talk over", str(self.sent[-3]))
        self.m._cfg["reflection_history_enabled"] = True
        await self.look(self.write, {"op":"unchanged","reason":"No."})
        data = json.loads(self.sent[-3]["messages"][1]["content"])["input"]
        self.assertEqual(data["thoughts"], ["Maybe I talk over them."])
        self.assertNotIn("talk over", str(data["rows"]))
        self.assertEqual((await self.look(self.write))["status"], "changed")
        self.assertIn(LATER, self.persona())
        self.m._cfg["reflection_history_enabled"] = False
        self.assertIn(NOW, self.persona())
        self.assertNotIn(TALE, str(self.state()))

    async def test_creative_read_and_editor_read_share_the_library(self):
        self.confirm()
        self.m.facts.add("The second press works at night.")
        self.m._cfg["v3_max_requests"] = 5
        self.replies = [
            dict(account=RECOLLECTION, evidence=["r1"]),
            dict(look=["m1"]), dict(draft=TALE, evidence=["m1"]),
            dict(look=["library"]), dict(reason="A longer memory.", edits=[
                dict(op="add", paragraph=1, after="I like the night shift.")])]
        result = await self.review()
        self.assertEqual(result["status"], "changed", result)
        inputs = [json.loads(c["messages"][1]["content"])["input"] for c in self.sent]
        self.assertIn("m1",inputs[2]["rows"])
        self.assertEqual(set(inputs[3]["rows"]), {"r1", "m1"})
        self.assertEqual(inputs[4]["last_read"]["matches"], ["m1"])
        self.assertEqual(inputs[4]["draft"], TALE)
        self.assertEqual(inputs[4]["account"], RECOLLECTION)
        self.assertEqual(len(inputs), 5)
        self.assertNotIn('"look"', self.sent[-1]["messages"][0]["content"])

    async def test_merge_and_delete_use_snapshot_numbers_and_restore_previous_version(self):
        body = "Start.\n\nBlot.\n\nOld.\n\nInk.\n\nFinish."
        self.confirm(**{"self":body})
        result = await self.look(self.write, dict(reason="A simpler routine.", edits=[
            dict(op="merge", paragraphs=[2,4], after="Blot the ink."),
            dict(op="delete", paragraph=3)]))
        self.assertEqual(result["status"], "changed", result)
        self.assertEqual(self.state()["current"]["self"], "Start.\n\nBlot the ink.\n\nFinish.")
        self.assertEqual(self.state()["current"]["anchor"], ANCHOR)
        result = evolve.rollback(self.m, self.profile, result["version"], expected_revision=self.state()["revision"])
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.state()["current"]["self"], body)

    async def test_editor_can_reopen_a_turn_seen_by_the_first_writer(self):
        self.confirm()
        self.m._cfg["v3_max_requests"] = 4
        self.replies = [
            dict(account=RECOLLECTION, evidence=["r1"]),
            dict(draft=TALE),
            dict(look=["library"]),
            dict(reason="An earlier conversation.", evidence=["r4"],
                 edits=[dict(op="add", paragraph=1, after="Show both sides.")])]
        def request_date():
            if len(self.sent) == 1:
                first = json.loads(self.sent[0]["messages"][1]["content"])["input"]
                self.replies[2] = dict(look=[first["rows"]["r4"]["date"].split()[0]])
        self.during_send = request_date
        outcome = await self.review()
        payloads = [json.loads(call["messages"][1]["content"])["input"] for call in self.sent]
        self.assertNotIn("r4", payloads[2]["rows"])
        self.assertEqual(payloads[3]["rows"]["r4"], payloads[0]["rows"]["r4"])
        self.assertEqual(outcome["status"], "changed")
        self.policy.restrict("single", 4, "no_record")
        self.assertNotIn("Show both sides.", self.persona())

    async def test_do_not_spend_on_half_a_review(self):
        self.confirm()
        self.m._cfg["v3_max_requests"] = 2
        result = await self.look(self.write)
        self.assertEqual(result["reason"], "budget")
        self.assertFalse(self.sent)

    async def test_own_model_uses_the_same_proxy_as_chat(self):
        self.confirm()
        built = []

        def transport(**options):
            built.append(options["proxy"])
            return httpx.MockTransport(self.capture)
        self.replies = [{"changed": False}]
        review = evolve._Review(self.app, self.session, self.m, ledger=self.ledger)
        from src.memory.v3 import transport as wire
        with patch.object(wire, "getproxies", return_value={"https": "http://127.0.0.1:9"}), \
                patch.object(wire, "proxy_bypass", return_value=False), \
                patch.object(wire.httpx, "HTTPTransport", side_effect=transport):
            for own_voice in (True, False):
                self.replies = [{"changed": False}]
                await review.ask("Rules", {}, own_voice=own_voice)
            self.assertEqual(wire.system_proxy("http://localhost:1234/v1"), None)
        self.assertEqual(built, ["http://127.0.0.1:9"] * 2)

    def test_unlisted_thinking_tokens_do_not_discard_a_reply(self):
        from types import SimpleNamespace as NS
        from src.memory.v3.transport import _usage
        data = {"usage": {"prompt_tokens": 6, "completion_tokens": 1, "total_tokens": 122}}
        call = NS(model="gemini-pro", input_bound=100, output_bound=None, rates=None)
        self.assertEqual(_usage(data, False, False, call).reasoning_tokens, 115)
        with self.assertRaises(ValueError):
            _usage(data, False, False, NS(**{**vars(call), "model": "other"}))

    def test_starting_point_is_the_persona_in_use(self):
        self.profile["persona_evolved"] = {"core_anchor": "Curious."}
        self.assertEqual(self.state()["suggested"], dict(
            anchor="Curious.", self="Describe the exhibits.\n\nUse short sentences."))
        self.assertFalse(self.state()["active"])
        with self.assertRaises(ValueError):
            evolve.edit(self.m, self.profile, {"anchor": ANCHOR}, expected_revision=self.state()["revision"])
        self.confirm()
        self.profile["base_prompt"] = "Describe the garden."
        self.assertEqual(self.state()["base"], "Describe the garden.\n\nUse short sentences.")

    def test_stale_source_epoch_never_serves_old_text(self):
        self.confirm()
        card = self.effective()
        revoke(self.m._storage_root)
        self.assertNotIn(NOW, "\n".join(persona_prompt_parts(card)))
        self.assertIn(NOW, self.persona())

    def test_search_spreads_over_months_with_context(self):
        month = 31 * 86400
        corpus = []
        for i in range(6):
            for role, text in (("user", "why so loud"), ("assistant", "quiet now")):
                corpus.append((dict(id=len(corpus) + 1, timestamp=1.7e9 + i * month + len(corpus), speaker_role=role), 0, text))
        from src.memory.v3.persona_reading import exchanges, sample
        seen = set()
        days = exchanges(corpus)
        found = sample(days, seen, 37)
        self.assertEqual([r["id"] for r in found], [1,2,11,12])
        more = sample(days, seen, 1000)
        self.assertEqual(len(more), 8)
        long = "a" * 2000 + "loud" + "b" * 2000
        self.assertEqual(sample(exchanges([(corpus[0][0],0,long)]),set(),100)[0]["content"],long)

    async def test_private_line_never_reaches_the_reader(self):
        async def feed(parts):
            for part in parts:
                yield part

        async def show(text, size):
            call = evolve.SelfCall()
            parts = [text[i:i + size] for i in range(0, len(text), size)]
            return "".join([t async for t in call.visible(feed(parts))]), call.about
        tag = "<evolve-self>Am I loud?</evolve-self>"
        for size in (1, 3, 7, 400):
            self.assertEqual(await show("Good night.\n\n" + tag, size), ("Good night.", "Am I loud?"))
            self.assertEqual(await show(tag + "\nGood night.", size), ("\nGood night.", "Am I loud?"))
            self.assertEqual(await show("a < b, 1 <e\n\n2", size), ("a < b, 1 <e\n\n2", ""))
            self.assertEqual(await show("Hi <evolve-self>unfinished", size), ("Hi", ""))
            self.assertEqual((await show(tag + tag, size))[1], "")

    async def test_reflection_reply_keeps_the_request(self):
        from src.core.reflection import _parse_reflection_response
        data = await _parse_reflection_response(json.dumps(dict(thought="Hm.", evolve_self=" Am I loud? ")))
        self.assertEqual(data["evolve_self"], "Am I loud?")
        self.assertEqual((await _parse_reflection_response('{"thought":"Hm.","evolve_self":null}'))["evolve_self"], "")


class ChatRequest(IsolatedAsyncioTestCase):
    """The real chat endpoint with a scripted model."""
    async def asyncSetUp(self):
        from tests import test_v3_host_delivery as delivery
        await delivery.HostDelivery.asyncSetUp(self)
        self.m._cfg.update(enabled=True, v3_self_evolution_enabled=True)
        self.started = []
        self.enterContext(patch.object(evolve, "start", side_effect=lambda *a: self.started.append(a[2:]) or True))

    async def send(self, text, reply, key, **body):
        from types import SimpleNamespace as NS
        from src.api import chat
        sent = []

        async def stream(messages):
            sent.append([dict(m) for m in messages])
            for i in range(0, len(reply), 5):
                yield reply[i:i + 5]
        self.app.state.agent_runtime = None
        for attr in ("log_chat_request", "log_llm_call", "log_llm_response", "_fire_memory_tasks",
                     "_fire_portrait_burst_check", "_fire_persona_evolution_check"):
            self.enterContext(patch.object(chat, attr))
        self.enterContext(patch("src.core.broadcast.broadcast.push"))
        self.enterContext(patch.object(chat, "get_provider", return_value=NS(stream_chat=stream)))
        res = await chat.chat_endpoint(NS(app=self.app), chat.ChatRequest(
            session_id="lab", message=text, request_id=key, **body))
        return "".join([str(t) async for t in res.body_iterator]), sent

    async def test_request_is_offered_hidden_and_started_after_the_reply(self):
        reply = "You are right.\n<evolve-self>Do I bargain?</evolve-self>"
        with patch.object(evolve, "available", return_value=True):
            frames, sent = await self.send("You always bargain.", reply, "one")
        self.assertIn("<evolve-self>", str(sent[0]))
        self.assertNotIn("evolve-self", frames)
        self.assertNotIn("bargain?", frames)
        self.assertEqual(self.started, [("Do I bargain?", "chat")])
        saved = self.s.conversation_store.get_recent(1)[-1]["content"]
        self.assertEqual(saved, "You are right.")

    async def test_nothing_is_added_when_unavailable(self):
        with patch.object(evolve, "available", return_value=False):
            _, sent = await self.send("Hello.", "Hi.", "two")
        self.assertNotIn("evolve-self", str(sent))
        self.assertEqual(self.started, [])

    async def test_a_bare_request_without_speech_is_not_acted_on(self):
        with patch.object(evolve, "available", return_value=True):
            await self.send("Hello.", "<evolve-self>Am I loud?</evolve-self>", "three")
        self.assertEqual([m for m in self.s.conversation_store.get_recent(4) if "evolve-self" in m["content"]], [])
