"""A character looks back and changes itself, with synthetic chats and an offline model."""
import asyncio
from copy import deepcopy
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx

from src.memory.source_guard import revoke
from src.memory.v3 import cognition, decision, evolve, revisit, specialist
from src.utils.persona_context import get_persona_context_for_secondary_llm, persona_prompt_parts
from tests import test_v3_identity as fixture

CORE, NOW = "[Identity]\nA museum guide.", "I list colors first because I like showing off."
LATER, STORY = "I still notice colors first. I ask what they want to see before I speak.", "They kept asking for shapes."


class SelfEvolution(IsolatedAsyncioTestCase):
    history = fixture.Identity.history
    effective = fixture.Identity.effective
    capture = fixture.Identity.capture

    def setUp(self):
        fixture.Identity.setUp(self)
        self.m._cfg["v3_self_evolution_enabled"] = True
        self.session.last_user_message_time = 0
        for target in ("src.memory.v3.evolve.get_locale", "src.config.prompt_loader.get_locale"):
            self.enterContext(patch(target, return_value="en"))
        self.find = {"queries": ["color tags", "tray"]}
        self.write = dict(changed=True, now=LATER, story=STORY, evidence=["r1", "r2"], reason="They wanted shapes.")

    def state(self):
        return evolve.state(self.app, self.m, self.profile)

    def confirm(self, **changes):
        return evolve.edit(self.m, self.profile, {"core": CORE, "now": NOW, **changes},
                           expected_revision=self.state()["revision"])

    async def look(self, *replies, about="Do I always list colors first?"):
        self.replies = list(replies)
        return await evolve.run(self.app, self.session, self.m, about, ledger=self.ledger,
                                transport=httpx.MockTransport(self.capture))

    def persona(self):
        return "\n".join(persona_prompt_parts(self.effective()))

    def test_original_persona_until_the_user_confirms(self):
        before = persona_prompt_parts(self.profile)
        self.assertEqual(persona_prompt_parts(self.effective()), before)
        self.assertFalse(self.state()["active"])
        self.assertFalse(evolve.available(self.app, self.session))
        self.assertEqual(self.confirm()["status"], "applied")
        text = self.persona()
        self.assertIn(CORE, text)
        self.assertIn("[Who I am now]\n" + NOW, text)
        self.assertNotIn("[How I got here]", text)
        self.assertNotIn("Describe the exhibits.", text)
        self.assertIn("Use short sentences.", text)
        self.assertIn(NOW, get_persona_context_for_secondary_llm(self.effective()))
        self.assertNotIn("persona_self", self.profile)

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
        result = await self.look(self.find, self.write)
        self.assertEqual(result["status"], "changed", result)
        self.assertEqual([c["model"] for c in self.sent], ["memory", "chat"])
        system, user = [m["content"] for m in self.sent[1]["messages"]]
        self.assertIn(CORE, system)
        self.assertIn("Do I always list colors first?", system)
        rows = json.loads(user)["input"]["rows"]
        self.assertEqual({r["who"] for r in rows.values()}, {"me", "them"})
        text = self.persona()
        self.assertIn(LATER, text)
        self.assertIn("[How I got here]\n" + STORY, text)
        self.assertNotIn(NOW, text)
        entry = self.state()["entries"][0]
        self.assertEqual((entry["triggered_by"], entry["reason"]), ("self", "They wanted shapes."))
        self.assertEqual((entry["now_before"], entry["now_after"]), (NOW, LATER))
        self.assertEqual(len(entry["sources"]), 2)
        self.assertNotIn("content", entry["sources"][0])

    async def test_character_may_keep_things_as_they_are(self):
        self.confirm()
        result = await self.look(self.find, {"changed": False, "reason": "I like it this way."})
        self.assertEqual(result, dict(status="unchanged", reason="I like it this way."))
        self.assertEqual(len(self.state()["entries"]), 1)

    async def test_one_more_search_before_deciding(self):
        self.confirm()
        result = await self.look(self.find, {"look": ["square"]}, self.write)
        self.assertEqual(result["status"], "changed", result)
        self.assertIn('"look"', self.sent[1]["messages"][0]["content"])
        self.assertNotIn('"look"', self.sent[2]["messages"][0]["content"])
        # The offer is not repeated, so asking again is not a decision.
        self.assertEqual((await self.look(self.find, {"look": ["a"]}, {"look": ["b"]}))["status"], "unchanged")

    async def test_unsupported_or_malformed_drafts_change_nothing(self):
        self.confirm()
        for bad in (dict(self.write, evidence=["r99"]), dict(self.write, evidence=[]),
                    dict(self.write, now=""), dict(self.write, now="x" * 9000), dict(self.write, story=None)):
            result = await self.look(self.find, bad)
            self.assertEqual(result, dict(status="failed", reason="invalid_reply"))
        self.assertIn(NOW, self.persona())

    async def test_a_competing_edit_wins(self):
        self.confirm()

        def edit():
            if len(self.sent) == 2:
                self.confirm(now="I wait.")
        self.during_send = edit
        result = await self.look(self.find, self.write)
        self.assertEqual(result, dict(status="failed", reason="source_changed"))
        self.assertIn("I wait.", self.persona())

    async def test_withdrawn_source_returns_to_the_previous_self(self):
        self.confirm()
        await self.look(self.find, self.write)
        middle = "I ask first, and then I show off anyway."
        # Only this later version rests on the second reply.
        with patch.object(evolve, "_search", return_value={3: 0}):
            await self.look(self.find, dict(self.write, now=middle, evidence=["r1"]))
        self.assertIn(middle, self.persona())
        self.policy.restrict("single", 4, "no_record")
        self.assertIn(LATER, self.persona())
        view = self.state()
        self.assertEqual([e["status"] for e in view["entries"]], ["withdrawn", "applied", "applied"])
        self.assertNotIn("now_after", view["entries"][0])
        self.policy.restrict("single", 1, "no_record")
        self.policy.restrict("single", 2, "no_record")
        self.assertIn(NOW, self.persona())
        self.assertTrue(self.state()["active"])

    async def test_editing_the_original_card_keeps_the_present_self(self):
        self.confirm()
        await self.look(self.find, self.write)
        self.profile["base_prompt"] = "Describe the garden."
        self.assertIn(LATER, self.persona())
        view = self.state()
        self.assertTrue(view["authored_changed"])
        evolve.keep_core(self.m, self.profile, expected_revision=view["revision"])
        self.assertFalse(self.state()["authored_changed"])
        self.assertIn(LATER, self.persona())

    async def test_history_can_be_restored_and_reset(self):
        self.confirm()
        await self.look(self.find, self.write)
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
            self.assertFalse(evolve.start(self.app, self.session, "x" * 400, "chat"))
            self.assertTrue(evolve.start(self.app, self.session, "Am I\n loud?", "chat"))
            self.assertFalse(evolve.start(self.app, self.session, "Again?", "reflection"))
            self.assertTrue(self.state()["running"])
            gate.set()
            await asyncio.gather(*evolve._tasks(self.app).values())
            view = self.state()
            self.assertEqual([(r["about"], r["origin"], r["status"], r["reason"]) for r in view["runs"]],
                             [("Am I loud?", "chat", "unchanged", "Fine.")])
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
        result = await self.look({"queries": ["turquoise"]}, self.write)
        self.assertEqual(result["status"], "changed", result)
        rows = json.loads(self.sent[-1]["messages"][1]["content"])["input"]["rows"]
        self.assertTrue(any("turquoise" in r["text"] for r in rows.values()))

    async def test_kept_reflections_are_read_but_never_cited(self):
        from src.memory.reflection_history import ReflectionHistory
        self.confirm()
        self.m.reflections = ReflectionHistory(self.m._storage_root)
        self.m.reflections.append("Maybe I talk over them.", 1234567890)
        await self.look(self.find, {"changed": False, "reason": "No."})
        self.assertNotIn("talk over", str(self.sent[-1]))
        self.m._cfg["reflection_history_enabled"] = True
        await self.look(self.find, {"changed": False, "reason": "No."})
        data = json.loads(self.sent[-1]["messages"][1]["content"])["input"]
        self.assertEqual(data["thoughts"], ["Maybe I talk over them."])
        self.assertNotIn("talk over", str(data["rows"]))

    async def test_own_model_uses_the_same_proxy_as_chat(self):
        self.confirm()
        built = []

        def transport(**options):
            built.append(options["proxy"])
            return httpx.MockTransport(self.capture)
        self.replies = [{"changed": False}]
        review = evolve._Review(self.app, self.session, self.m, ledger=self.ledger)
        with patch.object(specialist, "getproxies", return_value={"https": "http://127.0.0.1:9"}), \
                patch.object(specialist, "proxy_bypass", return_value=False), \
                patch.object(specialist.httpx, "HTTPTransport", side_effect=transport):
            await review.ask("Rules", {}, own_voice=True)
            self.assertEqual(specialist._proxy("http://localhost:1234/v1"), None)
        self.assertEqual(built, ["http://127.0.0.1:9"])

    def test_unlisted_thinking_tokens_do_not_discard_a_reply(self):
        from types import SimpleNamespace as NS
        from src.memory.v3.transport import _usage
        data = {"usage": {"prompt_tokens": 6, "completion_tokens": 1, "total_tokens": 122}}
        call = NS(model="gemini-pro", input_bound=100, output_bound=None, rates=None)
        self.assertEqual(_usage(data, False, False, call).reasoning_tokens, 115)
        with self.assertRaises(ValueError):
            _usage(data, False, False, NS(**{**vars(call), "model": "other"}))

    async def test_division_is_only_a_proposal(self):
        self.profile["base_prompt"] = ("[Identity]\nA museum guide. Knows every label.\n\n[Closeness]\nShe teases him.\n\n"
                                       "[Rules]\nShe misses him. Never lies about dates.")
        self.replies = [{"moves": [6, "8"], "now": "I tease him, and I miss him."},
                        {"moves": [99], "now": "I tease him."}, {"moves": [], "now": "x"}, {"moves": [6], "now": "I"}]

        async def split():
            return await evolve.split(self.app, self.session, self.m, ledger=self.ledger,
                                      transport=httpx.MockTransport(self.capture))
        pieces = evolve._pieces(self.profile["base_prompt"])
        self.assertEqual("".join(pieces), self.profile["base_prompt"])
        numbers = {p.strip(): i for i, p in enumerate(pieces, 1)}
        self.replies[0]["moves"] = [numbers["She teases him."], str(numbers["She misses him."])]
        self.assertEqual(await split(), dict(
            status="completed", now="I tease him, and I miss him.",
            core="[Identity]\nA museum guide. Knows every label.\n\n[Rules]\n Never lies about dates."))
        self.assertEqual(self.sent[0]["model"], "chat")
        self.assertFalse(self.state()["active"])
        for _ in range(3):
            self.assertEqual(await split(), dict(status="failed", reason="invalid_reply"))
        with self.assertRaises(ValueError):
            evolve.edit(self.m, self.profile, {"core": CORE}, expected_revision=self.state()["revision"])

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
        found = evolve._search(corpus, ["loud"], 6)
        self.assertEqual(sorted(found), [0, 1, 2, 3, 4, 5])
        self.assertEqual(evolve._search(corpus, ["missing"], 6), {})
        long = evolve._row((corpus[0][0], 0, "a" * 2000 + "loud" + "b" * 2000), 2000)
        self.assertIn("loud", long["content"])
        self.assertEqual(long["end_char"] - long["start_char"], len(long["content"]))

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
