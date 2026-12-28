import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from src.core.ase import AseEngine, could_be_llm_error, could_become_silence_reply, is_silence_reply
from src.prompt.segments.ase.scene_context import AseSceneContextSegment

SILENCE_REPLIES = (
    "静默", "（静默）", "(静默)", "[静默]", "【静默】",
    "silence", "(silence)", "[silence]", "（silence）",
    "SILENCE", "(Silence)", "  （静默）\n", "「（静默）」", "“(silence)”", "\"(silence)\"",
    "'silence'", "（静默）。", "(silence).", "silence...", "静默……",
    "**（静默）**", "*(silence)*", "( silence )", "（静默)",
)

SPOKEN_REPLIES = (
    "", "   ", "……", "早上好",
    "（静默）你还在吗？", "(silence) Are you there?", "（静默）\n嗯，早。",
    "我静默了一会儿", "静默中", "（静默片刻）", "静默静默", "(silence)(silence)",
    "silence is golden", "The silence here is nice.", "silent", "（沉默）",
)


class IsSilenceReplyTests(unittest.TestCase):
    def test_bare_silence_markers_match(self):
        for text in SILENCE_REPLIES:
            with self.subTest(text=text):
                self.assertTrue(is_silence_reply(text))

    def test_replies_with_other_content_do_not_match(self):
        for text in SPOKEN_REPLIES:
            with self.subTest(text=text):
                self.assertFalse(is_silence_reply(text))


class CouldBecomeSilenceReplyTests(unittest.TestCase):
    def test_every_prefix_of_a_silence_reply_is_held_back(self):
        for text in SILENCE_REPLIES:
            for end in range(len(text) + 1):
                with self.subTest(prefix=text[:end]):
                    self.assertTrue(could_become_silence_reply(text[:end]))

    def test_ordinary_replies_are_released_early(self):
        for prefix in ("早", "So", "（揉", "*st", "[LLM Error", "silent", "静默中", "(silence) A"):
            with self.subTest(prefix=prefix):
                self.assertFalse(could_become_silence_reply(prefix))


class CouldBeLlmErrorTests(unittest.TestCase):
    def test_error_string_and_its_prefixes_are_held_back(self):
        text = "[LLM Error: Connection timed out]"
        for end in range(len(text) + 1):
            with self.subTest(prefix=text[:end]):
                self.assertTrue(could_be_llm_error(text[:end]))

    def test_ordinary_replies_are_not_errors(self):
        for prefix in ("早", "Sure", "[smiles]", "[LL M", "(silence)"):
            with self.subTest(prefix=prefix):
                self.assertFalse(could_be_llm_error(prefix))


class ProactiveTopicSceneTests(unittest.TestCase):
    def test_earlier_window_is_not_framed_as_a_current_screen(self):
        ctx = SimpleNamespace(session=SimpleNamespace(), extras={
            "ase_vlm_description": "Earlier frame only", "ase_screen_historical": True})
        for locale in ("zh", "en"):
            with mock.patch("src.prompt.segments.ase.scene_context.get_locale", return_value=locale):
                text = AseSceneContextSegment().build(ctx).messages[0]["content"]
                self.assertIn("Earlier frame only", text)
                self.assertNotIn("You notice on their screen", text)
                self.assertNotIn("你注意到对方的屏幕上", text)

    def test_review_can_be_declined_even_after_reflection_selected_it(self):
        ctx = SimpleNamespace(session=SimpleNamespace(), extras={"ase_chosen_topic": {
            "source_id": "user_todo_review", "material": "Synthetic review",
            "angle": "forced opening", "framing_hint": "mandatory question",
        }})
        for lang, silence in (("zh", "（静默）"), ("en", "(silence)")):
            with mock.patch("src.prompt.segments.ase.scene_context.get_locale", return_value=lang):
                text = AseSceneContextSegment().build(ctx).messages[0]["content"]
                self.assertIn("Synthetic review", text)
                self.assertIn(silence, text)
                self.assertIn("<ase-topic>", text)
                self.assertNotIn("forced opening", text)
                self.assertNotIn("mandatory question", text)

    def test_local_topic_is_optional_in_both_languages(self):
        ctx = SimpleNamespace(session=SimpleNamespace(), extras={"ase_chosen_topic": {
            "source_id": "random_api",
            "material": "给月亮寄一张明信片，你会画什么？",
            "angle": "上一轮自省拟好的开场",
            "framing_hint": "用「突然想问你」开场",
        }})
        for locale, optional, committed, recent, silence in (
            ("zh", "【可选的本地灵感】", "【你想说的事】", "最近的对话", "（静默）"),
            ("en", "[Optional Local Inspiration]", "[What You Want to Say]", "recent conversation", "(silence)"),
        ):
            with self.subTest(locale=locale), mock.patch(
                "src.prompt.segments.ase.scene_context.get_locale", return_value=locale
            ):
                content = AseSceneContextSegment().build(ctx).messages[0]["content"]
                self.assertIn(optional, content)
                self.assertIn("给月亮寄一张明信片，你会画什么？", content)
                self.assertIn(recent, content)
                self.assertIn(silence, content)
                self.assertNotIn(committed, content)
                self.assertNotIn("上一轮自省拟好的开场", content)
                self.assertNotIn("用「突然想问你」开场", content)


class _FakeProvider:
    def __init__(self, tokens):
        self._tokens = tokens

    async def stream_chat(self, messages):
        for token in self._tokens:
            yield token


class SpeakSilenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.storage_root = tmp.name
        self.pushed = []
        self.notices = []
        self.stored = []
        self.stored_ids = []
        self._next_message_id = 41
        config = SimpleNamespace(
            get_ase_config=lambda: {},
            get_vlm_config=lambda: {},
            get_active_llm_preset=lambda: {"api_key": "test", "model": "test-model", "base_url": "http://fixture.invalid"},
        )
        self.engine = AseEngine(SimpleNamespace(state=SimpleNamespace(config=config, last_user_message_time=0.0)))
        self.session = SimpleNamespace(
            id="p1",
            profile_id="p1",
            display_name="A",
            storage_root=self.storage_root,
            last_user_message_time=0.0,
            conversation_store=SimpleNamespace(
                append=self._append_message,
                get_memory_source_message=self._get_message,
            ),
            reflection_state={"urgency": 0.9, "thought": "-"},
            save_runtime_state=lambda: None,
        )

    def _append_message(self, role, content, sender="", **metadata):
        """Like ConversationStore.append, persist a row and return its integer ID."""
        message_id = self._next_message_id
        self._next_message_id += 1
        self.stored.append((role, content))
        self.stored_ids.append(message_id)
        return message_id

    def _get_message(self, message_id):
        if message_id in self.stored_ids:
            role, content = self.stored[self.stored_ids.index(message_id)]
            return {"role": role, "content": content, "generation_status": "completed"}
        return None

    async def _speak(self, tokens=(), *, provider=None, build=None):
        async def push(session_id, data, exclude=None):
            self.pushed.append(data)

        async def push_all(data):
            self.notices.append(data)

        mode_cfg = {"message_config": {"n_history_turns": 4, "extra_behavior": "-"}}
        with mock.patch("src.core.broadcast.broadcast", SimpleNamespace(push=push, push_all=push_all)), \
                mock.patch("src.prompt.pipeline.build_messages", side_effect=build,
                           return_value=[{"role": "system", "content": "Full proactive context"}]), \
                mock.patch("src.llm.registry.get_provider", return_value=provider or _FakeProvider(tokens)), \
                mock.patch("src.api.memory.get_or_create_manager_for_session"), \
                mock.patch("src.core.ase._get_reflection_config_for_profile", return_value={}), \
                mock.patch("src.core.ase._compute_ase_segment_injections", return_value=([], [])), \
                mock.patch.multiple(
                    "src.utils.debug_logger",
                    log_llm_call=mock.DEFAULT, log_llm_response=mock.DEFAULT, log_ase_check=mock.DEFAULT,
                    log_ase_speak=mock.DEFAULT, log_ase_error=mock.DEFAULT,
                ):
            await self.engine._speak(self.session, self.session.reflection_state, "medium", mode_cfg)

    async def test_adaptive_ase_uses_shared_observation_and_never_falls_back_to_full_screen(self):
        state = self.engine._app.state
        state.config.get_vlm_config = lambda: {"enabled": True, "for_ase": False, "for_reflection": True}
        observe = mock.AsyncMock(return_value={"app": "Editor", "description": "Shared scene"})
        state.screen_observer = SimpleNamespace(observe=observe)
        with mock.patch.object(self.engine, "_request_screenshot_and_describe") as legacy:
            for mode in ("never", "random", "always"):
                state.config.get_ase_config = lambda: {"vlm_mode": mode}
                build = mock.Mock(return_value=[{"role": "system", "content": "Synthetic context"}])
                with self.subTest(mode=mode), mock.patch("src.core.ase.random.random", return_value=.99):
                    await self._speak(["Hello."], build=build)
                    self.assertIn("Shared scene", build.call_args.kwargs["extra_context"]["ase_vlm_description"])
            self.assertEqual(observe.await_count, 3)
            observe.return_value = None
            await self._speak(["Hello."], build=build)
            self.assertEqual("", build.call_args.kwargs["extra_context"]["ase_vlm_description"])
            legacy.assert_not_called()

    async def test_legacy_screenshot_policy_only_without_reflection(self):
        state = self.engine._app.state
        state.config.get_vlm_config = lambda: {"enabled": True, "for_reflection": False}
        with mock.patch.object(self.engine, "_request_screenshot_and_describe", return_value="Photo") as old:
            for mode, draw, expected in (("never", 0, False), ("random", .39, True),
                                         ("random", .4, False), ("always", .99, True)):
                state.config.get_ase_config = lambda: {"vlm_mode": mode}
                old.reset_mock()
                with self.subTest(mode=mode, draw=draw), mock.patch("src.core.ase.random.random", return_value=draw):
                    await self._speak(["Hello."])
                    self.assertEqual(old.await_count, int(expected))

    def _review(self):
        self.session.reflection_state.update(
            chosen_topic={"source": "user_todo_review", "item_id": "work"},
            speak_reason="todo_review", topic_anchor="old task")
        self.review_source = mock.Mock()
        return mock.patch.object(self.engine, "_resolve_chosen_topic", return_value={
            "source_id": "user_todo_review", "item_id": "work", "material": "Work",
            "_source": self.review_source, "_tctx": None,
        })

    async def test_topic_veto_keeps_real_reply_but_no_review_link(self):
        with self._review():
            await self._speak(["那就明天再说，晚安。"])
        self.review_source.mark_used.assert_not_called()
        entry = self.engine._state["p1"]["proactive_log"][-1]
        self.assertNotIn("source", entry)
        self.assertNotIn("item_id", entry)
        self.assertEqual(entry["speak_reason"], "none")
        self.assertFalse(entry["topic_anchor"])
        self.assertEqual(self.stored, [("assistant", "那就明天再说，晚安。")])

    async def test_explicit_review_spans_are_not_chat_or_tts(self):
        with self._review():
            await self._speak(list("我也想到了。<ase-topic>报告快到期了，交了吗？</ase-topic>"))
        self.review_source.mark_used.assert_called_once_with("work", None)
        self.assertEqual(self.stored, [("assistant", "我也想到了。报告快到期了，交了吗？")])
        self.assertEqual(self._streamed_text(), self.stored[0][1])
        self.assertNotIn("ase-topic", str(self.pushed))
        entry = self.engine._state["p1"]["proactive_log"][-1]
        self.assertEqual(entry["item_id"], "work")
        self.assertEqual(entry["message_id"], self.stored_ids[0])

    async def test_work_question_and_veto_use_real_store_and_reply_routing(self):
        import time
        from src.tools.todo.store import TodoStore
        from src.tools.todo.review_reply import find_review_reply

        store = TodoStore(self.storage_root)
        item = store.add("报告提交", due_date=time.time() + 900)
        app = self.engine._app
        runtime = SimpleNamespace(tools_allowed=lambda _: True, access_for=lambda _: {"todo_enabled": True})
        app.state.agent_runtime = runtime
        app.state.config.get_topic_discovery_config = lambda: {"sources": {
            "user_todo_review": {"enabled": True, "min_age_seconds": 0}}}
        self.session.conversation_store.get_recent_with_ts = lambda _: [
            dict(self._get_message(self.stored_ids[-1]), id=self.stored_ids[-1])]
        self.session.reflection_state.update(
            chosen_topic={"source": "user_todo_review", "item_id": item.id, "picked_at": time.time()},
            speak_reason="todo_review", topic_anchor="报告提交")

        def prompt(*args, **kwargs):
            topic = kwargs["extra_context"]["ase_chosen_topic"]
            self.assertIn("截止于", topic["material"])
            ctx = SimpleNamespace(session=self.session, extras=kwargs["extra_context"])
            return AseSceneContextSegment().build(ctx).messages

        with mock.patch("src.config.profile_loader.load_profile_card", return_value={}):
            await self._speak(["你先休息吧。"], build=prompt)
            self.assertIsNone(find_review_reply(runtime, self.session))
            self.assertEqual(TodoStore(self.storage_root).get_by_id(item.id).review_prompt_count, 0)
            self.session.reflection_state["urgency"] = 0.9
            await self._speak(["<ase-topic>报告提交了吗？</ase-topic>"], build=prompt)
            self.assertEqual(find_review_reply(runtime, self.session).todo_id, item.id)
            self.assertEqual(TodoStore(self.storage_root).get_by_id(item.id).review_prompt_count, 1)
            self.assertEqual(self.stored[-1], ("assistant", "报告提交了吗？"))

    async def test_silent_veto_is_not_a_review(self):
        with self._review():
            await self._speak(["（静", "默）"])
        self.assertFalse(self.stored)
        self.assertFalse(self.pushed)
        self.review_source.mark_used.assert_not_called()

    async def test_unfinished_marker_does_not_leak_or_claim_review(self):
        with self._review():
            await self._speak(["晚安。<ase-", "topic>"])
        self.assertEqual(self._streamed_text(), "晚安。")
        self.assertEqual(self.stored, [("assistant", "晚安。")])
        self.review_source.mark_used.assert_not_called()

    async def test_marker_requires_one_nonempty_span_and_keeps_normal_punctuation(self):
        from src.core.topics.speech import TopicSpeech
        for raw, expected, used in (
            ("x < y，<ase-topic>交了吗？</ase-topic>", "x < y，交了吗？", True),
            ("<ase-topic> </ase-topic>晚安", " 晚安", False),
            ("晚安<ase-top", "晚安", False),
            ("<ase-topic>甲</ase-topic><ase-topic>乙</ase-topic>", "甲乙", False),
            ("<ase-topic>晚安", "晚安", False),
        ):
            for i in range(1, len(raw)):
                speech = TopicSpeech()
                tokens = _FakeProvider([raw[:i], raw[i:]]).stream_chat([])
                self.assertEqual("".join([s async for s in speech.visible(tokens)]), expected)
                self.assertEqual(speech.used, used)

    async def test_no_candidate_does_not_limit_initiative(self):
        from src.core.reflection import _parse_reflection_response
        result = await _parse_reflection_response(
            '{"thought":"好想分享这一刻","style_hint":"","urgency":0.8,"topic_pick":null}')
        self.assertEqual(result["urgency"], 0.8)
        self.session.reflection_state = result
        await self._speak(["我喜欢这样坐一会儿。"])
        self.assertEqual(self.stored, [("assistant", "我喜欢这样坐一会儿。")])

    async def test_unanswered_delegation_does_not_trigger_an_invented_date(self):
        request = {"role": "user", "id": 38, "agent_run_id": "lookup"}
        fallback = {"role": "assistant", "id": 39, "agent_run_id": "lookup", "generation_status": "failed"}
        self.session.conversation_store.get_recent = mock.Mock(return_value=[request, fallback])
        guessed_date = "It was November 29."

        await self._speak([guessed_date])
        self.assertEqual(self.pushed, [])
        self.assertEqual(self.stored, [])

        self.session.conversation_store.get_recent.return_value.append(
            {"role": "user", "id": 40, "agent_run_id": None})
        await self._speak(["A new topic."])
        self.assertEqual(self.stored, [("assistant", "A new topic.")])

    async def test_share_selects_the_second_source_without_copying_its_url(self):
        from src.core.proactive_research import stream_grounded_reply
        async def stream(messages):
            yield "Look at [this ancient sail](source:"
            yield "2)."
        evidence = dict(run_id="mock", sources=[
            dict(title="Motors", url="https://example.org/motors", snippet="Electric motors"),
            dict(title="Sails", url="https://example.org/sail", snippet="An ancient square sail")])
        reply = [part async for part in stream_grounded_reply(
            SimpleNamespace(stream_chat=stream), [], evidence, lambda: True, [], {})]
        self.assertEqual(reply, ["Look at [this ancient sail](https://example.org/sail)."])

    async def test_saved_discovery_uses_existing_sources_and_consumes_only_after_speech(self):
        evidence = {"run_id":"example-run", "summary":"Shapes",
                    "sources":[{"title":"Glass", "url":"https://example.org/glass", "snippet":"Blue glass."}]}
        runtime = SimpleNamespace(
            autonomy=SimpleNamespace(research_enabled=lambda _: True, research=mock.AsyncMock()),
            store=SimpleNamespace(bind_messages=mock.Mock(), forget_discovery=mock.Mock(),
                                  pending_discovery=mock.Mock(return_value=evidence)))
        self.engine._app.state.agent_runtime = runtime
        material = {"source_id":"web_research","item_id":"example-run","evidence":evidence}
        with mock.patch.object(self.engine, "_resolve_chosen_topic", return_value=material):
            await self._speak(["(silence)"])
            await self._speak(["Unsupported story https://example.org/invented"])
            self.assertFalse(self.stored)
            runtime.store.forget_discovery.assert_not_called()
            spoken = "Blue glass [link](https://example.org/glass)"
            await self._speak([spoken])
            self.assertEqual(self.stored, [("assistant",spoken)])
            runtime.store.forget_discovery.assert_called_once_with("p1", "example-run")
            runtime.autonomy.research.assert_not_awaited()

    async def test_proactive_chat_selects_query_and_writes_only_the_grounded_final_reply(self):
        runtime = SimpleNamespace(
            autonomy=SimpleNamespace(research_enabled=lambda _: True, research=mock.AsyncMock(
                return_value={"run_id":"web-run", "summary":"An exhibit opened.",
                              "sources":[{"title":"Aquarium exhibit","url":"https://example.test/a",
                                          "snippet":"A new aquarium exhibit opened today."}]})),
            store=SimpleNamespace(bind_messages=mock.Mock()),
        )
        self.engine._app.state.agent_runtime = runtime
        calls = []
        spoken = "发现了个新水族展。[展览介绍](https://example.test/a)"

        class Provider:
            async def stream_chat(_self, messages):
                calls.append(messages)
                if len(calls) == 1:
                    yield '<shikigami-task>{"goal":"new public aquarium exhibits"}</shikigami-task>'
                else:
                    yield spoken

        await self._speak(provider=Provider())
        self.assertEqual(len(calls),2)
        self.assertIn("Full proactive context",calls[0][0]["content"])
        self.assertIn("https://example.test/a",calls[1][0]["content"])
        runtime.autonomy.research.assert_awaited_once()
        self.assertEqual(runtime.autonomy.research.call_args.args[1], "new public aquarium exhibits")
        self.assertEqual(self.stored,[("assistant",spoken)])
        self.assertEqual(self._streamed_text(),spoken)
        runtime.store.bind_messages.assert_called_once_with("web-run",assistant_message_id=41)
        self.assertEqual(self.engine._state["p1"]["proactive_log"][-1]["source"],"web_research")

    async def test_new_question_without_results_allows_ordinary_speech(self):
        research = mock.AsyncMock(return_value=None)
        self.engine._app.state.agent_runtime = SimpleNamespace(
            autonomy=SimpleNamespace(research_enabled=lambda _: True, research=research))
        calls = []

        class Provider:
            async def stream_chat(self, messages):
                calls.append(messages)
                if len(calls) == 1:
                    yield '<shikigami-task>{"goal":"候鸟为什么夜间迁徙"}</shikigami-task>'
                else:
                    yield '{"kind":"personal","claims_research":false,"text":"我想安静坐 5 分钟，陪陪你。"}'

        await self._speak(provider=Provider())
        self.assertEqual(len(calls), 2)
        self.assertIn("public question", str(calls[0]))
        self.assertNotIn("候鸟", str(calls[1]))
        self.assertIn("natural reply", str(calls[1]))
        self.assertEqual(self.stored, [("assistant", "我想安静坐 5 分钟，陪陪你。")])
        self.assertEqual(research.await_args.args[1], "候鸟为什么夜间迁徙")

    async def test_no_evidence_accepts_only_declared_personal_chat_or_silence(self):
        import json
        from src.core.proactive_research import stream_reply

        frame = '<shikigami-task>{"goal":"public aquarium exhibits"}</shikigami-task>'

        def personal(text, **extra):
            return json.dumps({"kind":"personal", "claims_research":False, "text":text, **extra})

        claim = "我刚刚查过了，展馆周二闭馆。"
        invalid = [ "[Source](//example.invalid/demo)", "null", '{"kind":"silence"}',
                   personal(claim, claims_research=True), personal(claim, kind="report"),
                   personal("Hello", claims_research=0),
                   personal("[Source](//example.invalid/demo)"), personal("https://example.invalid"),
                   personal(frame), personal("  "), personal(None), '{"kind":"personal","text":"missing"}',
                   '{"kind":"personal","claims_research":true,"claims_research":false,"text":"conflict"}']
        texts = ["我想喝杯茶，听听歌…… ☕", "It\u2019s 9:30 — I\u2019d love 2 more minutes!",
                 "想一起坐坐吗？", "我还在想 6//2 = 3… [A][B] 都挺好！", "One, two... 3!\n" + "今天慢慢来。" * 40]
        cases = [(text, [text]) for text in texts] + [(raw, []) for raw in invalid] + [(personal(text), [text]) for text in texts]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                calls = []

                class Provider:
                    async def stream_chat(self, messages):
                        calls.append(messages)
                        if len(calls) == 1:
                            yield frame
                        else:
                            yield raw[:8]
                            yield raw[8:]

                outcome = {}
                research = mock.AsyncMock(return_value=None)
                tokens = stream_reply(Provider(), [], research, lambda: True, set(), outcome)
                self.assertEqual([token async for token in tokens], expected)
                self.assertEqual(outcome, {})
                self.assertEqual(len(calls), 2)
                self.assertNotIn("public aquarium exhibits", str(calls[1]))
                research.assert_awaited_once()
        for mode in ("silent", "defer"):
            calls.clear()
            deferred = {}
            tokens = stream_reply(Provider(), [], research, lambda: True, set(), {}, fallback=mode, deferred=deferred)
            self.assertEqual([t async for t in tokens], [])
            self.assertEqual(len(calls), 1)
            self.assertEqual(bool(deferred), mode == "defer")

    async def test_offered_id_without_evidence_cannot_publish_an_invented_link(self):
        from src.agent.public_topics import approved_subjects
        catalog = approved_subjects(["Optics"])
        topic = next(iter(catalog))
        research = mock.AsyncMock(return_value=None)
        self.engine._app.state.agent_runtime = SimpleNamespace(
            autonomy=SimpleNamespace(research_enabled=lambda _: True, research=research, public_topics=catalog))
        calls = []

        class Provider:
            async def stream_chat(self, messages):
                calls.append(messages)
                if len(calls) == 1:
                    yield '<shikigami-task>{"goal":"' + topic + '"}</shikigami-task>'
                else:
                    yield "Source: https://example.test/invented"

        await self._speak(provider=Provider())
        self.assertNotIn(topic, str(calls[0]))
        research.assert_awaited_once()
        self.assertEqual(research.call_args.args[1], topic)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.stored, [])
        self.assertEqual(self._streamed_text(), "")

    async def test_no_sources_fallback_cannot_dispatch_or_rearm_the_same_turn(self):
        frame = '<shikigami-task>{"goal":"public aquarium exhibits"}</shikigami-task>'
        for result, fallback in ((None, frame), ({"sources": []}, frame[:-5])):
            with self.subTest(fallback=fallback):
                self.session.reflection_state["urgency"] = 0.9
                calls = []
                research = mock.AsyncMock(return_value=result)
                self.engine._app.state.agent_runtime = SimpleNamespace(
                    autonomy=SimpleNamespace(research_enabled=lambda _: True, research=research))

                class Provider:
                    async def stream_chat(self, messages):
                        calls.append(messages)
                        yield frame if len(calls) == 1 else fallback

                await self._speak(provider=Provider())
                self.assertEqual(len(calls), 2)
                research.assert_awaited_once()
                self.assertEqual(self.session.reflection_state["urgency"], 0)
                self.assertEqual(self.stored, [])
                self.assertEqual(self._streamed_text(), "")

    async def test_revoke_during_selection_or_research_stops_further_calls(self):
        for revoke_in_selector in (True, False):
            with self.subTest(selector=revoke_in_selector):
                calls = []
                enabled = True

                async def revoke(*args):
                    nonlocal enabled
                    enabled = False

                research = mock.AsyncMock(side_effect=revoke)
                self.engine._app.state.agent_runtime = SimpleNamespace(
                    autonomy=SimpleNamespace(research_enabled=lambda _: enabled, research=research))

                class Provider:
                    async def stream_chat(self, messages):
                        calls.append(messages)
                        yield '<shikigami-task>{"goal":"public aquarium exhibits"}</shikigami-task>'
                        if revoke_in_selector:
                            await revoke()

                await self._speak(provider=Provider())
                self.assertEqual(len(calls), 1)
                self.assertEqual(research.await_count, 0 if revoke_in_selector else 1)
                self.assertEqual(self.stored, [])

    async def test_proactive_web_search_failure_does_not_turn_into_a_fabricated_topic(self):
        self.engine._app.state.agent_runtime = SimpleNamespace(
            autonomy=SimpleNamespace(research_enabled=lambda _:True,research=mock.AsyncMock(return_value=None)))
        await self._speak(['<shikigami-task>{"goal":"public aquarium exhibits"}</shikigami-task>'])
        self.assertEqual(self.stored,[])
        self.assertEqual(self._streamed_text(),"")

    async def test_proactive_search_rejects_private_queries_before_harness(self):
        research = mock.AsyncMock()
        self.engine._app.state.agent_runtime = SimpleNamespace(
            autonomy=SimpleNamespace(research_enabled=lambda _:True,research=research))
        for query in ("查一下手机号13812345678", "Morgan Example 42 Oak Lane"):
            await self._speak(['<shikigami-task>{"goal":"' + query + '"}</shikigami-task>'])
        research.assert_not_awaited()
        self.assertEqual(self.stored,[])

    async def test_paraphrased_price_and_two_verified_sources(self):
        self.engine._app.state.agent_runtime = SimpleNamespace(
            autonomy=SimpleNamespace(research_enabled=lambda _:True,research=mock.AsyncMock(
                return_value={"run_id":"fixture","sources":[{"title":"Aquarium","url":"https://example.test/a",
                                                            "snippet":"Admission is thirty yuan."},
                                        {"title":"Hours","url":"https://example.test/b","snippet":"Open on Sundays."}]})))
        class Provider:
            count = 0
            async def stream_chat(inner, messages):
                inner.count += 1
                yield ('<shikigami-task>{"goal":"new public aquarium exhibits"}</shikigami-task>' if inner.count==1
                       else "票价30元。[展览](source:1) [周日开放](source:2)")
        await self._speak(provider=Provider())
        self.engine._app.state.agent_runtime.autonomy.research.assert_awaited_once()
        self.assertEqual(self._streamed_text(), "票价30元。[展览](https://example.test/a) [周日开放](https://example.test/b)")

    async def test_history_revision_change_discards_a_partial_proactive_bubble(self):
        revision = 0
        self.engine._app.state.agent_runtime = SimpleNamespace(store=SimpleNamespace(revision=lambda _:revision))
        class Provider:
            async def stream_chat(inner, messages):
                nonlocal revision
                yield "正在生成的消息"
                revision += 1
                yield "已经过时的尾段"
        await self._speak(provider=Provider())
        self.assertEqual(self.stored,[])
        self.assertTrue(any(p.get("type")=="proactive_stream_discard" for p in self.pushed))

    async def test_history_mutation_barrier_discards_before_revision_is_written(self):
        busy = False
        self.engine._app.state.agent_runtime = SimpleNamespace(
            store=SimpleNamespace(revision=lambda _:0), history_changing=lambda _:busy)
        class Provider:
            async def stream_chat(inner, messages):
                nonlocal busy
                yield "正在生成的消息"
                busy = True
                yield "不要发布"
        await self._speak(provider=Provider())
        self.assertEqual(self.stored,[])
        self.assertTrue(any(p.get("type")=="proactive_stream_discard" for p in self.pushed))

    async def test_web_enabled_does_not_force_an_extra_request_on_normal_proactive_speech(self):
        research = mock.AsyncMock()
        self.engine._app.state.agent_runtime = SimpleNamespace(
            autonomy=SimpleNamespace(research_enabled=lambda _:True,research=research))
        await self._speak(["今天想和你聊聊音乐。"])
        research.assert_not_awaited()
        self.assertEqual(self.stored,[("assistant","今天想和你聊聊音乐。")])

    async def test_old_story_uses_original_user_text_and_is_excluded_after_speaking(self):
        import time
        from src.core.topics.base import TopicSourceContext
        from src.core.topics.sources.conversation_recall import ConversationRecallTopicSource
        from src.memory.conversation_store import ConversationStore

        history = ConversationStore(self.storage_root, max_turns=0)
        self.addCleanup(history.close)
        self.session._store = history
        event = history.append("user","我修好了阳台门。")
        countdown = history.append("user","我订好了新住处，酒店还剩三天。")
        fabricated = history.append("assistant","你终于修好了阳台门。")
        with history._conn:
            history._conn.execute("UPDATE messages SET timestamp=? WHERE id IN (?,?,?)",
                                  (time.time()-10*86400,event,countdown,fabricated))
        source = ConversationRecallTopicSource()
        candidates = source.get_candidates(TopicSourceContext("p1", self.storage_root, session=self.session))
        self.assertEqual(len(candidates), 1)
        self.session.reflection_state["chosen_topic"] = {
            "source":"conversation_recall","item_id":candidates[0].item_id,"picked_at":time.time(),
        }

        def prompt(*_args, **kwargs):
            material = kwargs["extra_context"]["ase_chosen_topic"]["material"]
            self.assertIn("我修好了阳台门。", material)
            self.assertNotIn("酒店还剩三天", material)
            return [{"role":"system","content":material}]

        await self._speak(["<ase-topic>想起你前阵子说修好了阳台门，现在开关顺手吗？</ase-topic>"],build=prompt)
        self.assertEqual(len(self.stored),1)
        self.assertIn(candidates[0].item_id,self.engine._state["p1"]["recall_spoken"])
        self.assertIsNone(self.engine._resolve_chosen_topic(self.session))

    def _streamed_text(self):
        return "".join(p["token"] for p in self.pushed if "token" in p and not p["done"])

    async def test_silence_reply_is_not_sent_stored_or_counted(self):
        await self._speak(["「（静", "默）", "」\n"])

        self.assertEqual([], self.pushed)
        self.assertEqual([], self.stored)
        self.assertEqual([], self.notices)
        self.assertEqual({}, self.engine._state.get("p1", {}))
        self.assertFalse(os.path.exists(os.path.join(self.storage_root, "ase_state.json")))
        self.assertEqual(0.0, self.session.reflection_state["urgency"])

    async def test_empty_reply_is_not_sent_or_stored(self):
        await self._speak([" ", "\n"])

        self.assertEqual([], self.pushed)
        self.assertEqual([], self.stored)

    async def test_ordinary_reply_is_streamed_stored_and_counted(self):
        await self._speak(["S", "ure", ", see you", " later."])

        self.assertEqual("Sure", self.pushed[0]["token"])
        self.assertEqual("Sure, see you later.", self._streamed_text())
        self.assertEqual([("assistant", "Sure, see you later.")], self.stored)
        self.assertEqual(1, len(self.engine._state["p1"]["timestamps_24h"]))
        self.assertEqual(1, self.engine._state["p1"]["consecutive_speaks"])
        self.assertTrue(self.pushed[-1]["done"])

    async def test_actual_reply_is_logged_and_supplied_to_the_next_proactive_prompt(self):
        spoken = "上次说好等天文馆开门就去看星图；新展区还有三张海报要校对。"
        await self._speak([spoken])

        entry = self.engine._state["p1"]["proactive_log"][-1]
        self.assertEqual(entry["message_id"], 41)
        self.assertNotIn("content_excerpt", entry)

        seen = {}
        def prompt(*_args, **kwargs):
            seen.update(kwargs["extra_context"])
            return [{"role": "system", "content": "synthetic proactive context"}]
        await self._speak(["换一个真正的新话题。"], build=prompt)
        self.assertEqual(seen["ase_recent_proactive"], [spoken])

    async def test_deleted_proactive_message_is_not_reintroduced_by_legacy_dedup_cache(self):
        from src.core.ase import _save_ase_state, get_ase_context_for_reflection
        from src.memory.conversation_store import ConversationStore

        store = ConversationStore(self.storage_root)
        self.addCleanup(store.close)
        self.session.conversation_store = store
        await self._speak(["A valid older proactive message."])
        await self._speak(["An exact quote that was deleted."])
        profile_state = self.engine._state["p1"]
        self.assertTrue(store.delete_by_id(profile_state["proactive_log"][-1]["message_id"]))
        # Even a pre-upgrade state file can contain a full copy of a deleted row.
        profile_state["proactive_log"][-1]["content_excerpt"] = "An exact quote that was deleted."
        profile_state["last_speak_content"] = "An exact quote that was deleted."
        _save_ase_state(self.storage_root, profile_state)

        seen = {}

        def prompt(*_args, **kwargs):
            seen.update(kwargs["extra_context"])
            return [{"role": "system", "content": "synthetic proactive context"}]

        await self._speak(["(silence)"], build=prompt)
        self.assertEqual(seen["ase_recent_proactive"], ["A valid older proactive message."])
        self.assertEqual(seen["ase_last_content"], "")
        context = get_ase_context_for_reflection(self.storage_root, store)
        self.assertNotIn("was deleted", str(context))
        self.assertEqual(context["last_speak_content"], "")

    async def test_llm_error_is_not_sent_stored_or_counted(self):
        await self._speak(["[LLM", " Error: 500 Internal Server Error]"])

        self.assertEqual([], self.pushed)
        self.assertEqual([], self.stored)
        self.assertEqual({}, self.engine._state.get("p1", {}))
        self.assertEqual(0.0, self.session.reflection_state["urgency"])

    async def test_error_after_partial_speech_discards_the_stream_without_a_notice(self):
        await self._speak(["Hello", " there.", "[LLM Error: disconnect]"])
        self.assertEqual(self.stored, [])
        self.assertEqual(self.notices, [])
        self.assertEqual(self.pushed[-1], {"type": "proactive_stream_discard"})

    async def test_broadcast_uses_stored_ids_for_streamed_and_held_replies(self):
        await self._speak(["Hello", " there."])
        await self._speak(["(", "sil"])

        messages = [p for p in self.pushed if p.get("type") == "new_message"]
        self.assertEqual(2, len(messages))
        self.assertEqual([41, 42], self.stored_ids)
        self.assertEqual(self.stored_ids, [p.get("message_id") for p in messages])
        self.assertEqual(self.stored, [(p["role"], p["content"]) for p in messages])
        completed = [p for p in self.pushed if "token" in p and p.get("done")]
        self.assertEqual(self.stored_ids, [p.get("message_id") for p in completed])
        self.assertEqual(self.stored_ids, [p["message_id"] for p in self.notices])
        self.assertEqual(self.session.last_proactive_message["message_id"], 42)
        self.assertTrue(all(p["type"] == "proactive_message" and p["session_id"] == "p1"
                            and "content" not in p for p in self.notices))

    async def test_proactive_notice_survives_restart_and_clears_when_the_message_is_deleted(self):
        from src.api.sessions import _prune_proactive_message
        from src.core.session import Session

        session = Session("a", "a", "A", self.storage_root)
        store = session.conversation_store
        self.addCleanup(store.close)
        message_id = store.append("assistant", "A proactive hello")
        session.last_proactive_message = {"message_id": message_id, "timestamp": 123.0}
        self.assertTrue(session.save_runtime_state())
        reopened = Session("a", "a", "A", self.storage_root)
        reopened.load_runtime_state()
        self.assertEqual(reopened.last_proactive_message, session.last_proactive_message)
        with mock.patch("src.api.sessions.broadcast.push_all", new_callable=mock.AsyncMock) as push:
            await _prune_proactive_message(reopened, store)
            push.assert_not_awaited()
            self.assertTrue(store.delete_by_id(message_id))
            await _prune_proactive_message(reopened, store)
            push.assert_awaited_once_with({"type": "proactive_message", "session_id": "a",
                                          "removed": True, "message_id": message_id, "timestamp": 123.0})
        final = Session("a", "a", "A", self.storage_root)
        final.load_runtime_state()
        self.assertIsNone(final.last_proactive_message)

    async def test_reply_held_back_until_the_end_is_still_sent(self):
        await self._speak(["(", "sil"])

        self.assertEqual("(sil", self._streamed_text())
        self.assertEqual([("assistant", "(sil")], self.stored)
        self.assertTrue(self.pushed[-1]["done"])


if __name__ == "__main__":
    unittest.main()
