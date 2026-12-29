"""Offline privacy checks at the boundary between provenance and model inspection."""
import asyncio
from contextvars import copy_context
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from sdk_transport import sdk_http

from src.usage import recorder
from src.usage.context import attributed_stream, diagnostics_excluded, exclude_diagnostics, scope
from src.usage.diagnostics import manage
from tests import test_chat_task_models as chat_fixture


def record(messages):
    with recorder.attempt("fixture-model") as meter:
        meter.request({"messages": messages})
        meter.observe({"choices": [{"message": {"content": "answer"}}],
                       "usage": {"prompt_tokens": 4, "completion_tokens": 1}})


class DiagnosticSources(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sink = Mock()
        self.enterContext(patch.object(recorder, "sink", self.sink))
        import tempfile
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("src.utils.debug_logger._LOG_DIR",directory))

    def inspected(self):
        return manage("fixture", "status")["calls"]

    async def test_stream_yields_thread_nested_calls_and_siblings(self):
        async def source():
            exclude_diagnostics()
            yield 1
            with scope("fixture", "emotion"):
                await asyncio.to_thread(record, [{"content": "excluded"}])
            yield 2
        async for _ in attributed_stream(source(), "fixture", "chat"):
            self.assertFalse(diagnostics_excluded())
            with scope("fixture", "chat"):
                record([{"content": "group: a literal label"}])
        self.assertEqual([c["feature"] for c in self.inspected()], ["chat", "chat"])
        self.assertEqual(self.sink.record.call_count, 3)

    async def test_group_background_tasks_and_unrelated_single_chat(self):
        from src.api.groups import _fire_task
        async def analyze():
            with scope("fixture", "affinity"):
                await asyncio.sleep(0)
                record([{"content": "same text"}])
        await asyncio.gather(_fire_task(analyze, retries=0), analyze())
        self.assertEqual(len(self.inspected()), 1)
        self.assertEqual(self.sink.record.call_count, 2)

    async def test_source_tags_are_not_inferred_from_user_text(self):
        with scope("fixture", "chat"):
            for text in ('{"group_id":"sample"}', 'group:sample', '【群「sample」】'):
                record([{"role": "user", "content": text}])
        with scope("fixture", "memory_v3"):
            record([{"role": "user", "content": '{"rows":{"x":{"source":"group:sample"}}}'}])
        self.assertEqual([c["feature"] for c in self.inspected()], ["chat"] * 3)
        self.assertEqual(self.sink.record.call_count, 4)

    async def test_automatic_vision_excluded_manual_upload_metered_and_visible(self):
        from src.api.vlm import _call_vlm
        from src.llm.openai_compat import _HttpClient
        sent = []
        def reply(request):
            sent.append(request)
            return sdk_http.Response(200, json=dict(id="one", created=1, model="fixture-model",
                object="chat.completion", usage=dict(prompt_tokens=4, completion_tokens=1),
                choices=[dict(index=0, finish_reason="stop",
                              message=dict(role="assistant", content="a caption"))]))
        def client(**kwargs):
            obj = _HttpClient(transport=sdk_http.MockTransport(reply), trust_env=False, **kwargs)
            self.addAsyncCleanup(obj.aclose)
            return obj
        preset = dict(model="fixture-model", api_key="fixture", base_url="https://example.invalid/v1")
        with (patch("src.llm.openai_compat._HttpClient", side_effect=client),
              patch("src.api.vlm.get_prompt", return_value="Describe"),
              patch("src.api.vlm.log_secondary_llm_call"), patch("src.api.vlm.log_secondary_llm_response")):
            for automatic in (True, False):
                result = await _call_vlm(preset, "YQ==", session_id="fixture", automatic=automatic,
                                         image_type="screenshot" if automatic else "upload")
                self.assertEqual(result, "a caption")
                self.assertEqual(len(self.inspected()), int(not automatic))
        self.assertEqual(len(sent), 2)
        self.assertEqual([c.args[0][8:10] for c in self.sink.record.call_args_list], [(4, 1), (4, 1)])

    async def test_screen_tool_exclusion_crosses_sibling_model_bridges(self):
        from src.agent.runtime import AgentRuntime
        from src.agent.screen_tool import execute_bound
        async def relay(*args):
            record([{"content": "foreground data"}])
        runtime = NS(app=NS(), _authorize=Mock())
        service = NS(observe=AsyncMock(return_value={"description": "synthetic caption"}))
        for origin in ("user", "reflection"):
            run = NS(origin=origin, envelope={"origin": origin}, session=NS(), gateway=NS(relay=relay))
            with scope("fixture", "tools_" + origin), patch("src.core.screen_observation.observer", return_value=service):
                await asyncio.create_task(execute_bound(runtime, run, "observe_screen", {}, "test"))
                await asyncio.create_task(AgentRuntime._relay_model(runtime, run, {}, None))
        self.assertFalse(self.inspected())
        self.assertEqual(self.sink.record.call_count, 2)

    # Reuse the isolated chat endpoint and worker from the routing suite.
    drive = chat_fixture.ChatTaskModelTests.drive
    send = chat_fixture.ChatTaskModelTests.send

    def provider(self, preset):
        async def stream(messages):
            record(messages)
            yield "Reply"
        return NS(stream_chat=stream)

    async def test_chat_excludes_merged_rows_and_cached_screen_but_not_group_membership(self):
        from src.api import chat
        from src.prompt.segments import history
        await chat_fixture.ChatTaskModelTests.asyncSetUp(self)
        self.app.state.group_manager = NS()
        self.session.reflection_state = {"updated_at": 1}
        view = self.app.state.screen_observer = NS(reflection_context=Mock(return_value=""))
        row = dict(source="single", role="user", content="same text", generation_status="complete")
        def build(session, text, store, *, out_extras, **kwargs):
            out_extras["reflection_stamp"] = 1
            ctx = NS(session=session, store=store, extras=out_extras, profile={}, n_history_turns=4,
                     user_msg=text, request_time=None)
            # Match the separate context used by threaded prompt assembly. Only
            # the returned extras can carry the exclusion back to chat.
            part = copy_context().run(history.HistorySegment()._build_history, ctx)
            return part.messages + [dict(role="user", content=text)]
        with (patch.object(chat, "build_messages", side_effect=build),
              patch.object(history, "get_merged_recent_messages", return_value=[row]),
              patch("src.core.recent_thoughts.recent", return_value="")):
            for source, caption, count in [("group", "", 0), ("single", "cached observation", 0),
                                           ("single", "", 1)]:
                row["source"] = source
                view.reflection_context.return_value = caption
                frames = await self.send(message="same input")
                self.assertEqual("".join(f.get("token", "") for f in frames), "Reply")
                self.assertEqual(len(self.inspected()), count)
        self.assertEqual(self.sink.record.call_count, 3)

    async def test_worker_keeps_provenance_after_preparing_scope_ends(self):
        await chat_fixture.ChatTaskModelTests.asyncSetUp(self)
        with scope("fixture", "chat"):
            exclude_diagnostics()
            run = self.runtime.prepare(self.session, [{"role": "system", "content": "context"},
                {"role": "user", "content": "task"}], chat_fixture.TOOL)
        async def relay(message, respond):
            record(run.envelope["messages"])
        with scope("fixture", "tools_user"), patch.object(run.gateway, "relay", relay):
            await self.runtime._relay_model(run, {}, None)
        self.assertFalse(self.inspected())
        self.assertEqual(self.sink.record.call_count, 1)
