"""Exercise the single-chat endpoint with a real task store and fake models."""
from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from src.agent.runtime import AgentRuntime
from src.api import chat
from src.memory.conversation_store import ConversationStore


CHAT = {"base_url": "https://chat.fixture/v1", "model": "chat-model"}
TOOL = {"base_url": "https://tool.fixture/v1", "model": "tool-model"}
HANDOFF = '<shikigami-task>{"goal":"Write a file"}</shikigami-task>'


class ChatTaskModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.history = ConversationStore(self.temp.name)
        self.addCleanup(self.history.close)
        self.session = SimpleNamespace(id="fixture", profile_id="fixture", display_name="Fixture",
                                       conversation_store=self.history, storage_root=self.temp.name, save_runtime_state=Mock())
        self.app = SimpleNamespace(state=SimpleNamespace(
            config=SimpleNamespace(agent={"enabled": True, "model_preset": "cheap"},
                                   llm_presets={"cheap": TOOL}, get_active_llm_preset=lambda: CHAT),
            session_manager=SimpleNamespace(get_by_id=lambda _: self.session)))
        self.runtime = AgentRuntime(self.app, root=self.temp.name, profile_loader=lambda _: {})
        self.addAsyncCleanup(self.runtime.close)
        self.app.state.agent_runtime = self.runtime
        self.request = SimpleNamespace(app=self.app)
        self.calls = []
        self.recovery_calls = []
        self.worker_state = "completed"
        self.chat_replies = [["A normal ", "chat reply"]]
        guards = self.enterContext(ExitStack())
        for name in ("_fire_memory_tasks", "_fire_portrait_burst_check", "_fire_persona_evolution_check",
                     "log_chat_request", "log_llm_call", "log_llm_response", "log_debug", "log_error"):
            guards.enter_context(patch.object(chat, name))
        guards.enter_context(patch("src.api.agent.same_origin"))
        guards.enter_context(patch("src.api.memory.get_or_create_manager"))
        guards.enter_context(patch("src.core.broadcast.broadcast.push", AsyncMock()))
        guards.enter_context(patch.object(chat, "get_effective_max_history_turns", return_value=10))
        guards.enter_context(patch.object(chat, "build_messages", side_effect=lambda *a, **k: [
            {"role": "system", "content": "Character context"}, {"role": "user", "content": a[1]}]))
        guards.enter_context(patch.object(chat, "get_provider", side_effect=self.provider))
        guards.enter_context(patch.object(self.runtime, "_drive", side_effect=self.drive))

    def provider(self, preset):
        async def stream(messages):
            self.calls.append((preset["model"], json.dumps(messages, ensure_ascii=False)))
            for chunk in self.chat_replies.pop(0):
                yield chunk
        async def complete(messages):
            self.recovery_calls.append(preset["model"])
            self.calls.append((preset["model"], json.dumps(messages, ensure_ascii=False)))
            return "".join(self.chat_replies.pop(0))
        return SimpleNamespace(stream_chat=stream, chat=complete)

    async def drive(self, run):
        for step in range(3):
            self.calls.append((run.gateway.route["model"], step))
            await self.runtime._publish(run, {"type": "tool_call", "tool_name": "fixture",
                                               "call_id": str(step), "arguments": "{}"})
        await self.runtime._publish(run, {"type": "tool_result", "tool_name": "fixture",
            "call_id": "2", "content": [{"type": "text", "text": "Verified file receipt"}]})
        await self.runtime._publish(run, {"type": "reply_delta", "text": "PRIVATE_TOOL_NARRATION"})
        await self.runtime._publish(run, {"type": self.worker_state})
        await run.queue.put(None)

    async def send(self, **kwargs):
        response = await chat.chat_endpoint(self.request, chat.ChatRequest(
            message=kwargs.pop("message", "Fixture input"), session_id="fixture", **kwargs))
        return [json.loads(frame.removeprefix("data: ")) async for frame in response.body_iterator]

    async def test_direct_help_is_not_a_character_turn(self):
        with patch.object(chat.broadcast, "push", new_callable=AsyncMock) as push:
            frames = await self.send(message="/help")
        self.assertIn("/recall", frames[-1]["command_result"])
        self.assertFalse(any(row.get("token") for row in frames))
        self.assertFalse(any(c.args[1].get("role") == "assistant" for c in push.await_args_list))
        self.assertEqual([m["role"] for m in self.history.get_recent()], ["user"])
        self.assertFalse(self.calls)

    async def test_system_trigger_failure_has_no_message_or_broadcast(self):
        for pieces in ([], ["[LLM Error: offline]"], [HANDOFF]):
            self.chat_replies = [pieces]
            with patch.object(chat.broadcast, "push", new_callable=AsyncMock) as push:
                response = await chat.system_trigger_endpoint(
                    "fixture", chat.SystemTriggerRequest(message="Test signal"), self.request)
                frames = [json.loads(row.removeprefix("data: ")) async for row in response.body_iterator]
            self.assertTrue(frames[-1].get("error"))
            self.assertFalse(any(row.get("token") or row.get("message_id") for row in frames))
            self.assertFalse(self.history.get_recent())
            push.assert_not_awaited()

    async def test_ordinary_chat_uses_chat_model_once_with_tools_enabled(self):
        frames = await self.send()
        self.assertEqual([model for model, _ in self.calls], ["chat-model"])
        self.assertEqual("".join(frame.get("token", "") for frame in frames), "A normal chat reply")
        self.assertEqual(self.history.get_recent()[-1]["content"], "A normal chat reply")

    async def test_workspace_routing_is_private_to_first_chat_request(self):
        def build(session, text, *args, out_extras, **kwargs):
            out_extras.update(workspace_handoff=True, reply_system="role")
            return [{"role": "system", "content": "role"}, {"role": "user", "content": text}]
        self.chat_replies = [[HANDOFF], ["The color swatches are ready."]]
        with patch.object(chat, "build_messages", side_effect=build):
            frames = await self.send(message="Use the cooler colors.")
        start, finish = [json.loads(value) for model, value in self.calls if model == "chat-model"]
        self.assertTrue(start[0]["content"].startswith("[Workspace decisions"))
        self.assertNotIn("[Workspace decisions", finish[0]["content"])
        self.assertEqual(start[-1], finish[-1])
        self.assertEqual("".join(f.get("token", "") for f in frames), "The color swatches are ready.")
        self.assertEqual(self.history.get_recent()[-2]["content"], "Use the cooler colors.")

    async def test_native_markup_uses_character_recovery_without_dispatch(self):
        self.chat_replies = [["<｜｜DS", "ML｜｜ calls>internal"], ["Here is what I remember."]]
        frames = await self.send()
        self.assertEqual(self.recovery_calls, ["chat-model"])
        self.assertEqual("".join(f.get("token", "") for f in frames), "Here is what I remember.")
        self.assertEqual(self.history.get_recent()[-1]["content"], "Here is what I remember.")
        self.assertFalse(self.runtime._runs)

    async def test_reflection_caption_follows_real_segment_only_in_character_calls(self):
        import time
        from src.core.screen_observation import ScreenObserver
        from src.prompt import pipeline
        from src.prompt.segment_config import SegmentConfig
        from src.prompt.segments.reflection_state import ReflectionStateSegment
        from src.prompt.segments.tool_capability import ToolCapabilitySegment

        config = self.app.state.config
        config.get_reflection_config = lambda: {"enabled": True}
        config.get_vlm_config = lambda: {"enabled": True, "for_reflection": True}
        vision = dict(CHAT, api_key='fixture')
        config.get_vlm_model_preset = lambda: vision
        self.app.state.session_manager.get_current = lambda: self.session
        self.session.get_segment_last_fired = lambda _: 0
        self.session.set_segment_last_fired = Mock()
        from src.core.recent_thoughts import remember, scope
        now = time.time()
        previous = None
        for i, text in enumerate(["Distant", "Curious", "Hopeful", "Calm"]):
            state = self.session.reflection_state = {"thought": text, "updated_at": now - 60 * (3 - i)}
            remember(self.session, previous, scope(self.app, self.session))
            previous = state
        view = self.app.state.screen_observer = ScreenObserver(self.app)
        view.owner = view._identity(self.session)
        view.last = "A model train diagram {{char}}"
        view.seen = view.clock()
        view.reflected = (state, view.seen, {"status": "confirmed", "description": view.last})
        self.assertIn(view.last, view.reflection_context(self.session, state["updated_at"]))
        view.observe = AsyncMock(side_effect=AssertionError("chat must not capture"))
        worker_inputs = []
        async def drive(run):
            worker_inputs.append(str(run.envelope))
            await self.drive(run)
        self.runtime._drive.side_effect = drive
        self.chat_replies = [[HANDOFF], [], ["Completed."], ["Ordinary reply."], ["All right."]]
        with (patch.object(pipeline, "get_registered", return_value=[ReflectionStateSegment, ToolCapabilitySegment]),
              patch.object(pipeline, "_segment_instances", {}),
              patch.object(pipeline._profile_loader, "load", return_value={}),
              patch.object(pipeline, "load_segment_config", return_value=SegmentConfig()),
              patch("src.config.effective_config._load_profile_card", return_value={})):
            chat.build_messages.side_effect = lambda *a, **k: pipeline.build_messages(*a, **k, extra_system="Role")
            frames = await self.send(message="Prepare an outline")
            self.assertTrue(self.recovery_calls)
            self.assertEqual(len(worker_inputs), 1)
            self.assertNotIn(view.last, worker_inputs[0])
            for thought in ("Curious", "Hopeful"):
                self.assertNotIn(thought, worker_inputs[0])
                self.assertNotIn(thought, str(frames))
                self.assertNotIn(thought, str(self.history.get_recent()))
            for model, payload in self.calls:
                if model != "chat-model":
                    continue
                messages = json.loads(payload)
                for thought in ("Calm", "Hopeful", "Curious"):
                    self.assertEqual(messages[0]["content"].count(thought), 1)
                    self.assertNotIn(thought, str(messages[1:]))
                self.assertNotIn("Distant", payload)
                self.assertEqual(messages[0]["content"].count(view.last), 1, messages[0]["content"][:230])
                self.assertNotIn(view.last, str(messages[1:]))
            self.assertNotIn(view.last, str(frames))
            self.assertNotIn(view.last, str(self.history.get_recent()))
            view.observe.assert_not_awaited()
            self.app.state.screen_observer = None
            await self.send(message="Good morning")
            system = json.loads(self.calls[-1][1])[0]["content"]
            self.assertLess(system.index("Curious"), system.index("Hopeful"))
            self.assertNotIn(view.last, system)
            self.session.reflection_state = {"thought": "", "updated_at": time.time()}
            await self.send(message="Hello")
            self.assertNotIn("Hopeful", self.calls[-1][1])
            self.assertNotIn(view.last, self.calls[-1][1])

    async def test_pinned_reference_in_chat_and_reply_not_user_or_worker(self):
        from src.prompt import pipeline
        from src.prompt.segment_config import SegmentConfig
        from src.prompt.segments.workspace_catalog import WorkspaceCatalogSegment
        self.session.get_segment_last_fired = lambda _: 0
        self.session.set_segment_last_fired = Mock()
        self.app.state.config.agent.update(workspace_enabled=True)
        path = self.runtime.workspaces.directory("fixture") / "guide.md"
        path.write_text("Diagram caption {{char}}", encoding="utf8")
        self.runtime.catalog.describe("fixture", path.name, pinned=True)
        self.chat_replies = [[HANDOFF], ["The caption is ready."]]
        with (patch.object(pipeline, "get_registered", return_value=[WorkspaceCatalogSegment]),
              patch.object(pipeline, "_segment_instances", {}),
              patch.object(pipeline._profile_loader, "load", return_value={}),
              patch.object(pipeline, "load_segment_config", return_value=SegmentConfig()),
              patch("src.agent.pinned_recall._semantic", return_value={})):
            chat.build_messages.side_effect = lambda *a, **k: pipeline.build_messages(*a, **k, extra_system="Role")
            await self.send(message="Diagram caption")
        start, finish = [json.loads(value) for model, value in self.calls if model == "chat-model"]
        for messages in (start, finish):
            self.assertIn("Diagram caption {{char}}", messages[0]["content"])
            self.assertNotIn("{{char}}", messages[-1]["content"])

    async def test_empty_initial_chat_reply_still_gets_a_character_reply(self):
        self.chat_replies = [[], ["继续说，我们聊聊。"]]
        frames = await self.send()
        self.assertEqual(self.recovery_calls, ["chat-model"])
        self.assertEqual("".join(frame.get("token", "") for frame in frames), "继续说，我们聊聊。")
        self.assertEqual(self.history.get_recent()[-1]["content"], "继续说，我们聊聊。")

    async def test_read_only_todo_then_empty_speech_recovers_without_rerunning_tools(self):
        from src.tools.todo.store import TodoStore
        todo = TodoStore(self.temp.name).add("准备演示")
        self.app.state.config.agent["todo_enabled"] = True
        self.chat_replies = [[HANDOFF], [], ["好，先去取海报。回来我们把演示跑一遍。"]]
        calls = []

        async def drive(run):
            calls.append("todo_list")
            result = await self.runtime.execute_tool(
                run.id, "todo_list", {"limit": 20, "owner": "user"}, "1",
            )
            await self.runtime._publish(run, {"type": "tool_result", "tool_name": "todo_list",
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]})
            await self.runtime._publish(run, {"type": "completed"})
            await run.queue.put(None)

        with patch.object(self.runtime, "_drive", side_effect=drive):
            frames = await self.send(message="明天要布置展厅，傍晚试灯。先去取海报，回来继续修演示。")
        self.assertEqual(calls, ["todo_list"])
        self.assertEqual(self.recovery_calls, ["chat-model"])
        output = "".join(frame.get("token", "") for frame in frames)
        self.assertEqual(output, "好，先去取海报。回来我们把演示跑一遍。")
        self.assertEqual(self.history.get_recent()[-1]["content"], output)
        self.assertEqual(frames[-1]["generation_status"], "completed")
        self.assertFalse(TodoStore(self.temp.name).get_by_id(todo.id).done)

    def progress_store(self):
        from src.tools.todo.store import TodoStore
        self.app.state.config.agent["todo_enabled"] = True
        return TodoStore(self.temp.name)

    @staticmethod
    def progress_header(*rows):
        return "<todo-progress>" + json.dumps(rows, ensure_ascii=False) + "</todo-progress>\n"

    async def test_chat_reports_multiple_items_outside_review_and_cooldown(self):
        from src.tools.todo.reminders import sync_todo_reminder
        store = self.progress_store()
        now = datetime.now()
        later = now + timedelta(days=1)
        posters = store.add("海报", due_date=(now + timedelta(minutes=20)).timestamp())
        sync_todo_reminder(self.runtime, self.session, posters)
        labels = store.add("标签")
        catalog = store.add("整理图录")
        combo = store.add("布展和试灯")
        proof = store.add("校样")
        frames_task = store.add("装框")
        ai = store.add("模型自己的安排", owner="ai")
        header = self.progress_header([posters.id, "done", "海报ok"], [labels.id, "done", "标签ok"],
                                      [catalog.id, "done", "图录ok"], [combo.id, "partial", "试灯ok"],
                                      [proof.id, later.date().isoformat(), "明天校样"])
        self.chat_replies = [list(header + "剩下的慢慢来。")]
        msg = "海报ok,标签ok,试灯ok,图录ok,点名后再布展,装框还没做,明天校样"
        frames = await self.send(message=msg)
        self.assertEqual([x[0] for x in self.calls], ["chat-model"])
        prompt = json.loads(self.calls[0][1])[0]["content"]
        self.assertIn(labels.id, prompt)
        self.assertNotIn(ai.content, prompt)
        self.assertEqual("".join(f.get("token", "") for f in frames), "剩下的慢慢来。")
        self.assertEqual([r["content"] for r in self.history.get_recent()], [msg, "剩下的慢慢来。"])
        self.assertTrue(all(store.get_by_id(x.id).done for x in (posters, labels, catalog)))
        self.assertFalse(any(store.get_by_id(x.id).done for x in (combo, frames_task, proof, ai)))
        self.assertEqual(store.get_by_id(combo.id).progress, "试灯ok")
        self.assertEqual(store.get_by_id(proof.id).planned_for, later.date().isoformat())
        self.assertIsNone(store.get_by_id(proof.id).due_date)
        self.assertFalse(any(r["status"] == "scheduled" for r in self.runtime.reminders.list_for("fixture")))

    async def test_progress_can_select_items_without_repeating_user_text(self):
        store = self.progress_store()
        keys, copies = store.add("Return key"), store.add("Distribute forms")
        header = self.progress_header([keys.id, "done"], [copies.id, "partial", "Two remain"])
        self.chat_replies = [list(header + "Sounds good.")]
        frames = await self.send(message="They have the key and I have a couple more forms left.")
        self.assertTrue(store.get_by_id(keys.id).done)
        self.assertEqual(store.get_by_id(copies.id).progress, "Two remain")
        self.assertEqual("".join(f.get("token", "") for f in frames), "Sounds good.")

    async def test_chat_todo_unchanged_by_ambiguous_turn_and_still_streams(self):
        store = self.progress_store()
        item = store.add("贴标签")
        frames = await self.send(message="标签还没想好")
        self.assertEqual([r["token"] for r in frames if r.get("token")], ["A normal ", "chat reply"])
        self.assertFalse(store.get_by_id(item.id).done)

    async def test_bad_progress_batch_never_writes_or_exposes_header(self):
        store = self.progress_store()
        item = store.add("标签")
        other = store.add("取票", owner="ai")
        for bad in ([other.id, "done", "取票ok"], ["bad", "done", "取票ok"],
                    [item.id, "done", "标签ok"], [item.id, "delete", "标签ok"]):
            self.chat_replies = [[self.progress_header([item.id, "done", "标签ok"], bad), "好。"]]
            frames = await self.send(message="标签ok 取票ok")
            self.assertNotIn("<todo-progress", str(frames))
            self.assertFalse(store.get_by_id(item.id).done)
            self.assertFalse(store.get_by_id(other.id).done)

    async def test_unquoted_or_failed_response_cannot_finish_todos(self):
        store = self.progress_store()
        item = store.add("标签")
        for quote, reply in (("贴完了", "好。"), ("标签ok", "[LLM Error: disconnected]")):
            self.chat_replies = [[self.progress_header([item.id, "done", quote]), reply]]
            frames = await self.send(message="标签ok")
            self.assertFalse(store.get_by_id(item.id).done)
            self.assertNotIn("<todo-progress", str(frames))

    async def test_newer_edit_invalidates_whole_chat_batch(self):
        store = self.progress_store()
        a, b = store.add("贴标签"), store.add("取票")

        async def stream(messages):
            yield self.progress_header([a.id, "done", "贴了"], [b.id, "done", "取了"])
            store.update(b.id, content="替换的新计划")
            yield "好。"

        with patch.object(chat, "get_provider", return_value=SimpleNamespace(stream_chat=stream)):
            frames = await self.send(message="贴了也取了")
        self.assertFalse(store.get_by_id(a.id).done or store.get_by_id(b.id).done)
        self.assertNotIn("<todo-progress", str(frames))

    async def test_completion_can_accompany_a_separate_delegation(self):
        store = self.progress_store()
        todo = store.add("提交报告")
        self.chat_replies = [[self.progress_header([todo.id, "done", "提交好了"]), HANDOFF], ["写好了。"]]
        frames = await self.send(message="报告提交好了，帮我写个文件")
        self.assertTrue(store.get_by_id(todo.id).done)
        self.assertEqual(sum(model == "chat-model" for model, _ in self.calls), 2)
        self.assertNotIn("todo-progress", self.calls[-1][1])
        self.assertEqual(self.history.get_recent()[-1]["content"], "写好了。")

    async def test_postponement_moves_existing_reminder_without_changing_hour(self):
        from src.tools.todo.reminders import sync_todo_reminder
        from src.core.topics.sources.user_todo_review import UserTodoReviewTopicSource
        from src.core.topics.base import TopicSourceContext
        store = self.progress_store()
        due = (datetime.now() + timedelta(days=1)).replace(hour=10, minute=30, second=0, microsecond=0)
        day = (due + timedelta(days=1)).date().isoformat()
        old = store.add("校样", due_date=due.timestamp())
        sync_todo_reminder(self.runtime, self.session, old)
        self.chat_replies = [[self.progress_header([old.id, day, "校样挪到后天"]), "那就先歇会儿。"]]
        await self.send(message="校样挪到后天")
        updated = store.get_by_id(old.id)
        self.assertEqual(datetime.fromtimestamp(updated.due_date), due + timedelta(days=1))
        active = [r for r in self.runtime.reminders.list_for("fixture")
                  if r["todo_id"] == old.id and r["status"] == "scheduled"]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["end_timestamp"], updated.due_date)
        ctx = TopicSourceContext(profile_id="fixture", storage_root=self.temp.name,
                                 app=self.app, config={"sources": {"user_todo_review": {"min_age_seconds": 0}}})
        self.assertIsNone(UserTodoReviewTopicSource().resolve(old.id, ctx))

    async def test_no_progress_snapshot_for_disabled_segment_or_no_tools(self):
        from src.prompt.segment_config import SegmentConfig, SegmentMeta
        store = self.progress_store()
        item = store.add("private pending entry")
        disabled = SegmentConfig(overrides={"todos": SegmentMeta(segment_id="todos", enabled=False)})
        self.chat_replies = [["好。"]] * 3
        with patch("src.tools.todo.chat_progress.load_segment_config", return_value=disabled):
            await self.send()
        await self.send(conversation_only=True)
        self.app.state.config.agent["todo_enabled"] = False
        await self.send()
        for _, prompt in self.calls:
            self.assertNotIn(item.content, prompt)
            self.assertNotIn("todo-progress", prompt)

    async def test_revoked_or_superseded_turn_cannot_mark_done(self):
        store = self.progress_store()
        item = store.add("交稿")

        async def stream(messages):
            yield self.progress_header([item.id, "done", "交稿了"])
            change()
            yield "休息吧。"

        def revoke():
            self.app.state.config.agent["todo_enabled"] = False

        with patch.object(chat, "get_provider", return_value=SimpleNamespace(stream_chat=stream)):
            for change in (lambda: self.history.append("user", "等等"), revoke):
                await self.send(message="交稿了")
                self.assertFalse(store.get_by_id(item.id).done)

    async def test_truncated_duplicate_and_misplaced_progress_do_not_leak_or_write(self):
        store = self.progress_store()
        item = store.add("交稿")
        header = self.progress_header([item.id, "done", "已交"])
        for output in (header + header + "好。", "好。" + header, "好。" + header[:-6]):
            self.chat_replies = [list(output)]
            frames = await self.send(message="已交")
            self.assertEqual("".join(f.get("token", "") for f in frames).strip(), "好。")
            self.assertEqual(self.history.get_recent()[-1]["content"], "好。")
            self.assertFalse(store.get_by_id(item.id).done)

    async def test_stop_during_stream_does_not_apply_progress(self):
        store = self.progress_store()
        item = store.add("交稿")
        self.chat_replies = [[self.progress_header([item.id, "done", "已交"]), "收到", "。"]]
        response = await chat.chat_endpoint(self.request, chat.ChatRequest(message="已交", session_id="fixture"))
        async for frame in response.body_iterator:
            if "token" in frame:
                break
        await response.body_iterator.aclose()
        self.assertFalse(store.get_by_id(item.id).done)

    async def test_review_and_explicit_other_report_in_same_turn(self):
        store, todo, other, _ = self.reviewed_todo()
        self.chat_replies = [["<todo-review>complete</todo-review>\n",
                              self.progress_header([other.id, "done", "另一本也编好了"]), "可以去看展览了。"]]
        frames = await self.send(message="编好了，另一本也编好了。")
        self.assertTrue(store.get_by_id(todo.id).done and store.get_by_id(other.id).done)
        self.assertEqual("".join(f.get("token", "") for f in frames), "可以去看展览了。")

    def reviewed_todo(self):
        from src.core.ase import _save_ase_state
        from src.tools.todo.store import TodoStore
        from src.tools.todo.reminders import sync_todo_reminder
        import time

        self.app.state.config.agent["todo_enabled"] = True
        store = TodoStore(self.temp.name)
        todo = store.add("为第一本新书编目", due_date=time.time() + 86400)
        other = store.add("为第二本新书编目")
        message_id = self.history.append("assistant", "第一本新书编好目录了吗？")
        entry = {"message_id": message_id, "source": "user_todo_review", "item_id": todo.id}
        _save_ase_state(self.temp.name, {"proactive_log": [entry]})
        sync_todo_reminder(self.runtime, self.session, todo)
        return store, todo, other, message_id

    async def test_acknowledged_review_completes_exact_todo_and_continues_chat(self):
        from src.core.topics.sources.user_todo_review import UserTodoReviewTopicSource
        from src.core.topics.base import TopicSourceContext

        store, todo, other, _ = self.reviewed_todo()
        self.chat_replies = [["<todo-", "review>complete</todo-review>\n", "那就看看蓝色那版。"]]
        frames = await self.send(message="书已经上架了，换个话题，看看海报吧")
        self.assertTrue(store.get_by_id(todo.id).done)
        self.assertFalse(store.get_by_id(other.id).done)
        self.assertEqual([model for model, _ in self.calls], ["chat-model"])
        system = json.loads(self.calls[0][1])[0]["content"]
        self.assertIn(todo.content, system)
        self.assertIn("<todo-review>", system)
        output = "".join(x.get("token", "") for x in frames)
        self.assertEqual(output, "那就看看蓝色那版。")
        self.assertNotIn("<todo-review>", output)
        self.assertEqual(self.history.get_recent()[-1]["content"], output)
        self.assertFalse(any(row["todo_id"] == todo.id and row["status"] == "scheduled"
                             for row in self.runtime.reminders.list_for("fixture")))

        ctx = TopicSourceContext(profile_id="fixture", storage_root=self.temp.name,
                                 app=self.app, config={"sources": {"user_todo_review": {"min_age_seconds": 0}}})
        self.assertIsNone(UserTodoReviewTopicSource().resolve(todo.id, ctx))
        self.assertIsNotNone(UserTodoReviewTopicSource().resolve(other.id, ctx))

    async def test_unanswered_and_unclear_reviews_preserve_both_tasks(self):
        store, todo, other, _ = self.reviewed_todo()
        self.chat_replies = [["<todo-review>unclear</todo-review>\n好，晚点聊。"]]
        frames = await self.send(message="晚点再说")
        self.assertFalse(store.get_by_id(todo.id).done)
        self.assertFalse(store.get_by_id(other.id).done)
        self.assertEqual("".join(x.get("token", "") for x in frames), "好，晚点聊。")

    async def test_missing_review_decision_cannot_claim_completion(self):
        store, todo, _, _ = self.reviewed_todo()
        self.chat_replies = [["这笔待办我已经标为完成。"]]
        frames = await self.send(message="编好目录了")
        self.assertFalse(store.get_by_id(todo.id).done)
        self.assert_unwritten_todo_chat_error(frames)

    async def test_failed_write_reports_failure_and_preserves_task(self):
        from src.tools.todo.store import TodoStore
        store, todo, _, _ = self.reviewed_todo()
        self.chat_replies = [["<todo-review>complete</todo-review>\n那就看看蓝色那版。"]]
        with patch.object(TodoStore, "_save", side_effect=OSError("fixture write failure")):
            frames = await self.send(message="编好目录了")
        self.assertFalse(store.get_by_id(todo.id).done)
        self.assert_unwritten_todo_chat_error(frames)

    def assert_unwritten_todo_chat_error(self, frames):
        self.assertTrue(frames[-1]["done"])
        self.assertIn("未更新待办", frames[-1]["error"])
        self.assertFalse(any(frame.get("token") for frame in frames))
        self.assertEqual(self.history.get_recent()[-1]["role"], "user")

    async def test_deleted_question_does_not_route_next_message_to_review(self):
        store, todo, _, message_id = self.reviewed_todo()
        self.history.delete_by_id(message_id)
        frames = await self.send(message="编好目录了")
        self.assertFalse(store.get_by_id(todo.id).done)
        self.assertNotIn("<todo-review>", self.calls[0][1])
        self.assertEqual("".join(x.get("token", "") for x in frames), "A normal chat reply")

    async def test_edited_todo_is_not_closed_on_an_old_confirmation(self):
        store, todo, _, _ = self.reviewed_todo()

        async def stream(messages):
            yield "<todo-review>complete</todo-review>\n"
            store.update(todo.id, content="后来改成了另一个不同的事项")
            yield "那就看看蓝色那版。"

        with patch.object(chat, "get_provider", return_value=SimpleNamespace(stream_chat=stream)):
            frames = await self.send(message="已经编好目录了")
        self.assertFalse(store.get_by_id(todo.id).done)
        self.assert_unwritten_todo_chat_error(frames)

    async def test_truncated_generation_never_closes_the_reviewed_todo(self):
        store, todo, _, _ = self.reviewed_todo()
        self.chat_replies = [["<todo-review>complete</todo-review>\n好", "[LLM Error: fixture disconnect]"]]
        frames = await self.send(message="编好目录了")
        self.assertFalse(store.get_by_id(todo.id).done)
        self.assert_unwritten_todo_chat_error(frames)

    async def test_unrelated_turn_does_not_reuse_an_earlier_review(self):
        store, todo, _, _ = self.reviewed_todo()
        self.history.append("user", "先不说这个")
        self.history.append("assistant", "那换个话题吧。")
        frames = await self.send(message="已经编好目录了")
        self.assertFalse(store.get_by_id(todo.id).done)
        self.assertNotIn("<todo-review>", self.calls[0][1])
        self.assertEqual("".join(x.get("token", "") for x in frames), "A normal chat reply")

    async def test_dated_reminder_routing_and_worker_share_host_local_anchor(self):
        local_now = datetime(2026, 11, 7, 14, 0, tzinfo=timezone(timedelta(hours=8)))
        reminder_request = "\u4e0b\u5468\u4e8c\u665a\u4e0a\u4e03\u70b9\u63d0\u9192\u6211\u5e26\u6750\u6599"
        handoff = '<shikigami-task>{"goal":"Schedule the requested reminder"}</shikigami-task>'
        self.chat_replies = [[handoff], ["Reminder scheduled."]]
        original_drive = self.drive

        async def drive(run):
            self.assertIn(local_now.isoformat(), run.envelope["messages"][0]["content"])
            self.assertIn("timer_schedule", run.envelope["messages"][0]["content"])
            self.assertEqual(run.envelope["messages"][-1]["content"], reminder_request)
            await original_drive(run)

        # Timer instructions + host-local anchor are emitted by the
        # tool_capability pipeline segment (formerly chat.py's injection).
        # The fixture mocks build_messages away, so route the mock through the
        # real segment to keep covering anchor sharing end to end.
        from src.prompt.segments import tool_capability

        def build_with_capability(*a, **k):
            ctx = SimpleNamespace(
                extras={"include_tool_capability": True, "agent_origin": "user",
                        "conversation_only": False, "continue_run_id": False,
                        "app": self.app},
                session=self.session, user_msg=a[1])
            result = tool_capability.ToolCapabilitySegment().build(ctx)
            capability = result.messages[0]["content"] if result.messages else ""
            return [{"role": "system", "content": "Character context\n\n" + capability},
                    {"role": "user", "content": a[1]}]

        with patch("src.prompt.segments.tool_capability.datetime") as clock, \
                patch.object(self.runtime, "_drive", side_effect=drive):
            clock.now.return_value.astimezone.return_value = local_now
            chat.build_messages.side_effect = build_with_capability
            frames = await self.send(message=reminder_request)

        self.assertTrue(frames[-1]["done"])
        prompt = json.loads(self.calls[0][1])[0]["content"]
        self.assertIn(local_now.isoformat(), prompt)
        self.assertIn("timer_schedule", prompt)
        self.assertIn("Resolve relative dates", prompt)

    async def test_future_rehearsal_statement_delegates_and_persists_user_todo(self):
        from src.prompt.segments import tool_capability
        from src.tools.todo.store import TodoStore

        original_message = "我今晚还得去小剧场参加彩排"
        handoff = '<shikigami-task>{"goal":"Record tonight\'s theatre rehearsal as a user todo"}</shikigami-task>'
        self.app.state.config.agent["todo_enabled"] = True
        self.chat_replies = [[handoff], ["记下了，祝彩排顺利。"]]

        def build_with_capability(*a, **k):
            ctx = SimpleNamespace(
                extras={"include_tool_capability": True, "agent_origin": "user",
                        "conversation_only": False, "continue_run_id": False,
                        "app": self.app},
                session=self.session, user_msg=a[1])
            result = tool_capability.ToolCapabilitySegment().build(ctx)
            capability = result.messages[0]["content"] if result.messages else ""
            return [{"role": "system", "content": "Character context\n\n" + capability},
                    {"role": "user", "content": a[1]}]

        async def drive(run):
            await self.runtime._publish(run, {"type": "tool_call", "tool_name": "todo_add",
                                               "call_id": "1", "arguments": "{}"})
            result = await self.runtime.execute_tool(
                run.id, "todo_add", {"owner": "user", "content": "今晚参加剧场彩排"}, "1")
            await self.runtime._publish(run, {"type": "tool_result", "tool_name": "todo_add",
                "call_id": "1", "content": [{"type": "text", "text": json.dumps(result)}]})
            await self.runtime._publish(run, {"type": "completed"})
            await run.queue.put(None)

        chat.build_messages.side_effect = build_with_capability
        with patch.object(self.runtime, "_drive", side_effect=drive):
            frames = await self.send(message=original_message)

        prompt = json.loads(self.calls[0][1])[0]["content"]
        self.assertIn("owner=user", prompt)
        self.assertIn("todo_list", prompt)
        self.assertIn("A future event alone does not require a todo", prompt)
        self.assertIn("When a real tool operation is needed, delegate first", prompt)
        items = TodoStore(self.temp.name).get_all()
        self.assertEqual([(item.owner, item.content, item.done) for item in items],
                         [("user", "今晚参加剧场彩排", False)])
        final_messages = json.loads(self.calls[-1][1])
        self.assertIn('"state": "completed"', final_messages[0]["content"])
        self.assertIn('"status": "done"', final_messages[0]["content"])
        self.assertEqual(final_messages[-1]["content"], original_message)
        self.assertEqual("".join(frame.get("token", "") for frame in frames), "记下了，祝彩排顺利。")
        self.assertTrue(frames[-1]["done"])

    async def test_task_uses_tool_model_only_between_chat_calls(self):
        self.chat_replies = [[HANDOFF[:6], HANDOFF[6:]], ["Here is the result."]]
        frames = await self.send()
        self.assertEqual([model for model, _ in self.calls],
                         ["chat-model", "tool-model", "tool-model", "tool-model", "chat-model"])
        self.assertIn("Verified file receipt", self.calls[-1][1])
        self.assertIn("worker_conclusion", self.calls[-1][1])
        self.assertEqual("".join(frame.get("token", "") for frame in frames), "Here is the result.")
        self.assertNotIn("PRIVATE_TOOL_NARRATION", json.dumps(frames))
        history = self.history.get_recent()
        self.assertEqual(history[-1]["content"], "Here is the result.")
        self.assertIsNotNone(history[-1]["agent_run_id"])
        self.assertEqual(history[0]["agent_run_id"], history[-1]["agent_run_id"])

    async def test_memory_lookup_passes_structured_results_to_chat_model(self):
        from src.memory.long_term_store import LongTermStore

        self.app.state.config.agent["memory_enabled"] = True
        facts = LongTermStore(self.temp.name)
        facts.add("Agreed wording " + "a" * 1000 + " first ending")
        facts.add("Agreed wording " + "b" * 1000 + " second ending")
        self.app.state.memory_managers = {
            "fixture": SimpleNamespace(facts=facts, _cfg={"enabled": True}, vectors=None),
        }
        self.chat_replies = [[HANDOFF], ["I found both agreements."]]

        async def drive(run):
            await self.runtime._publish(run, {"type": "tool_call", "tool_name": "memory_search"})
            result = await self.runtime.execute_tool(run.id, "memory_search", {"query": "wording"}, "1")
            await self.runtime._publish(run, {"type": "tool_result", "tool_name": "memory_search",
                "content": [{"type": "text", "text": json.dumps(result)}]})
            await self.runtime._publish(run, {"type": "completed"})
            await run.queue.put(None)

        with patch.object(self.runtime, "_drive", side_effect=drive):
            frames = await self.send()
        self.assertEqual("".join(frame.get("token", "") for frame in frames), "I found both agreements.")
        self.assertIn("first ending", self.calls[-1][1])
        self.assertIn("second ending", self.calls[-1][1])

    async def test_empty_final_reply_keeps_history_sources_and_tool_conclusion(self):
        self.app.state.config.agent["history_enabled"] = True
        original = "旅行是周四下午坐火车，周日晚上到家。"
        conclusion = "四天三晚，按出发和返回的日期计算。"
        source_id = self.history.append("user", original)
        self.history.append("assistant", "旅行三天。" + "x" * 1200)
        self.chat_replies = [[HANDOFF], [], ["你之前说的是周四下午出发，周日晚上到家，所以是四天三晚。"]]

        async def drive(run):
            result = await self.runtime.execute_tool(run.id, "history_search", {"query": "旅行"}, "1")
            await self.runtime._publish(run, {"type": "tool_result", "tool_name": "history_search",
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]})
            await self.runtime._publish(run, {"type": "reply_delta", "text": conclusion})
            await self.runtime._publish(run, {"type": "completed"})
            await run.queue.put(None)

        with patch.object(self.runtime, "_drive", side_effect=drive):
            frames = await self.send()

        prompt = json.loads(self.calls[-1][1])[0]["content"]
        self.assertIn(original, prompt)
        self.assertIn(conclusion, prompt)
        self.assertIn(f'"id": {source_id}', prompt)
        recovered = self.history.get_recent()[-1]
        self.assertIn("四天三晚", recovered["content"])
        self.assertEqual(recovered["generation_status"], "completed")
        self.assertEqual(frames[-1]["message_id"], recovered["id"])
        self.assertEqual(self.runtime.store.get_run(recovered["agent_run_id"])["state"], "completed")
        reopened = ConversationStore(self.temp.name)
        try:
            self.assertEqual(reopened.get_recent()[-1], recovered)
        finally:
            reopened.close()

    async def test_no_action_then_native_call_only_recovers_as_speech(self):
        # Real prompt assembly and Gemini SDK. Only the network and worker are fake.
        import httpx
        try:
            from google import genai
        except ImportError:
            self.skipTest("Optional google-genai SDK is not installed")
        from src.llm.gemini_native import GeminiNativeProvider
        from src.prompt import pipeline
        from src.prompt.segment_config import SegmentConfig
        from src.prompt.segments.history import HistorySegment
        from src.prompt.segments.tool_capability import ToolCapabilitySegment
        from src.prompt.segments.workspace_catalog import WorkspaceCatalogSegment

        self.session.get_segment_last_fired = lambda _: 0
        self.session.set_segment_last_fired = Mock()
        self.history.append("user", "Earlier question")
        self.history.append("assistant", "Earlier answer")
        self.app.state.config.agent.update(todo_enabled=True, workspace_enabled=True)
        sent = []
        speech = "I like the blue cover."
        def respond(request):
            body = json.loads(request.content)
            sent.append(body)
            cfg = body.get("generationConfig", {})
            if len(sent) == 1:
                part = {"text": HANDOFF}
            elif cfg.get("responseMimeType") == "application/json" and cfg.get("responseSchema"):
                part = {"text": json.dumps({"reply": speech})}
            else:
                part = {"functionCall": {"name": "fixture", "args": {}}}
            data = {"candidates": [{"content": {"role": "model", "parts": [part]},
                                    "finishReason": "STOP"}]}
            if ":streamGenerateContent" in request.url.path:
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      content="data: " + json.dumps(data) + "\n\n")
            return httpx.Response(200, json=data)

        async def no_action(run):
            await self.runtime._publish(run, {"type": "completed"})
            await run.queue.put(None)

        provider = GeminiNativeProvider(api_key="synthetic-key", model="gemini-2.5-flash")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            provider._client = genai.Client(api_key="synthetic-key", vertexai=False,
                http_options=genai.types.HttpOptions(httpx_async_client=client))
            try:
                with ExitStack() as stack:
                    stack.enter_context(patch.object(pipeline, "get_registered", return_value=[
                        ToolCapabilitySegment, WorkspaceCatalogSegment, HistorySegment]))
                    stack.enter_context(patch.object(pipeline, "_segment_instances", {}))
                    stack.enter_context(patch.object(pipeline._profile_loader, "load", return_value={}))
                    stack.enter_context(patch.object(pipeline, "load_segment_config", return_value=SegmentConfig()))
                    stack.enter_context(patch.object(self.runtime, "workspace_context", return_value="Catalog fixture"))
                    drive = stack.enter_context(patch.object(self.runtime, "_drive", side_effect=no_action))
                    chat.build_messages.side_effect = lambda *a, **k: pipeline.build_messages(
                        *a, **k, extra_system="Character {{char}}")
                    chat.get_provider.side_effect = lambda _: provider
                    frames = await self.send(message="What about the book cover?")
            finally:
                await provider._client.aio.aclose()
                provider._client.close()

        self.assertEqual("".join(frame.get("token", "") for frame in frames), speech, frames)
        self.assertEqual(self.history.get_recent()[-1]["content"], speech)
        drive.assert_awaited_once()
        self.assertEqual(len(sent), 3)
        prompts = [body["systemInstruction"]["parts"][0]["text"] for body in sent]
        self.assertIn("Use todo tools", prompts[0])
        self.assertIn("Catalog fixture", prompts[0])
        for prompt in prompts[1:]:
            self.assertIn("Character Fixture", prompt)
            self.assertNotIn("历史消息时间索引", prompt)
            self.assertIn("方括号", prompt)
            self.assertIn("[Task result.", prompt)
            self.assertNotIn("Use todo tools", prompt)
            self.assertNotIn("Catalog fixture", prompt)
            self.assertNotIn("<shikigami-task>", prompt)
        self.assertEqual(sent[0]["contents"], sent[-1]["contents"])
        self.assertNotIn("tools", sent[-1])
        self.assertEqual(sent[-1]["generationConfig"]["responseSchema"]["required"], ["reply"])

    async def test_repeated_handoff_recovers_without_rerunning_task(self):
        self.chat_replies = [[HANDOFF], [HANDOFF], ["Recovered reply."]]
        frames = await self.send()
        self.assertEqual("".join(frame.get("token", "") for frame in frames), "Recovered reply.")
        self.assertEqual(sum(model == "tool-model" for model, _ in self.calls), 3)
        self.assertEqual(frames[-1]["generation_status"], "completed")

    async def test_failed_recovery_keeps_the_task_without_inventing_a_chat_message(self):
        self.chat_replies = [[HANDOFF], ["Partial draft.", "[LLM Error: provider detail]"], []]
        frames = await self.send()
        user = self.history.get_recent()[-1]
        self.assertEqual(user["role"], "user")
        self.assertFalse(any(frame.get("token") for frame in frames))
        self.assertNotIn("provider detail", json.dumps(frames))
        self.assertTrue(frames[-1]["error"])
        self.assertEqual(self.runtime.store.get_run(user["agent_run_id"])["state"], "completed")

    async def test_failed_task_explanation_is_written_by_chat_model(self):
        self.worker_state = "failed"
        self.chat_replies = [[HANDOFF], ["I could only finish part of the work."]]
        frames = await self.send()
        self.assertEqual([model for model, _ in self.calls],
                         ["chat-model", "tool-model", "tool-model", "tool-model", "chat-model"])
        self.assertIn('"state": "failed"', json.loads(self.calls[-1][1])[0]["content"])
        self.assertEqual("".join(frame.get("token", "") for frame in frames),
                         "I could only finish part of the work.")
        self.assertNotIn("PRIVATE_TOOL_NARRATION", json.dumps(frames))
        self.assertEqual(self.history.get_recent()[-1]["generation_status"], "failed")

    async def test_continue_uses_tool_model_before_chat_reply(self):
        self.chat_replies = [[HANDOFF], ["First reply."]]
        first = await self.send()
        prior = first[-1]["agent_run_id"]
        self.calls.clear()
        self.chat_replies = [["Continued."]]
        frames = await self.send(continue_run_id=prior)
        self.assertEqual([model for model, _ in self.calls],
                         ["tool-model", "tool-model", "tool-model", "chat-model"])
        self.assertEqual("".join(frame.get("token", "") for frame in frames), "Continued.")
        self.assertEqual(self.runtime.store.get_run(frames[-1]["agent_run_id"])["parent_run_id"], prior)

    async def test_unavailable_tool_preset_does_not_block_clarification(self):
        self.app.state.config.llm_presets.clear()
        self.chat_replies = [["Which file should I use?"]]
        frames = await self.send()
        self.assertEqual([model for model, _ in self.calls], ["chat-model"])
        self.assertEqual("".join(frame.get("token", "") for frame in frames), "Which file should I use?")

    async def test_redecide_control_only_outputs_without_passing_untrusted_parameters(self):
        self.chat_replies = [["<｜｜DSML｜｜ calls>discard-this</｜｜DSML｜｜ calls>"],
                             ['{"goal":"Inspect sample"}'], ["Checked."]]
        frames = await self.send()
        self.assertEqual("".join(f.get("token", "") for f in frames), "Checked.")
        self.assertNotIn("discard-this", str(self.recovery_calls))
        self.assertEqual(len(self.runtime.store.list_runs("fixture")), 1)

    async def test_trailing_dialogue_reclassifies_without_leaking_or_running_twice(self):
        self.chat_replies = [[HANDOFF + "unexpected commentary"], ['{"delegate":true}'], ["Done."]]
        frames = await self.send(message="Prepare the register")
        self.assertEqual("".join(f.get("token", "") for f in frames), "Done.")
        self.assertEqual(len(self.runtime.store.list_runs("fixture")), 1)
        self.assertNotIn("unexpected commentary", str(self.calls))

    async def test_broken_complete_frame_retries_routing_once(self):
        self.chat_replies = [['<shikigami-task>{"goal":"bad"</shikigami-task>'], ['{}']]
        frames = await self.send()
        self.assertFalse(self.runtime.store.list_runs("fixture"))
        self.assertTrue(frames[-1].get("error"))
        self.assertEqual(len(self.recovery_calls), 1)

    async def test_malformed_handoff_does_not_start_task_or_reach_chat(self):
        self.chat_replies = [['<shikigami-task>{"goal":"Incomplete"']]
        frames = await self.send()
        self.assertEqual([model for model, _ in self.calls], ["chat-model"])
        self.assertNotIn("shikigami-task", json.dumps(frames))
        self.assertEqual([row["role"] for row in self.history.get_recent()], ["user"])

    async def test_duplicate_task_request_does_not_write_or_bill_again(self):
        self.chat_replies = [[HANDOFF], ["Finished."]]
        await self.send(request_id="same-request")
        calls = self.calls.copy()
        history = self.history.get_recent()
        duplicate = await self.send(request_id="same-request")
        self.assertIn("already exists", duplicate[-1]["error"])
        self.assertEqual(self.calls, calls)
        self.assertEqual(self.history.get_recent(), history)

    async def test_stop_during_worker_finish_prevents_chat_synthesis(self):
        self.chat_replies = [[HANDOFF]]
        real_publish = self.runtime._publish

        async def publish(run, event):
            if event["type"] == "completed":
                run.cancel_requested = True
            await real_publish(run, event)

        with patch.object(self.runtime, "_publish", side_effect=publish):
            frames = await self.send()
        self.assertTrue(frames[-1]["cancelled"])
        self.assertEqual([model for model, _ in self.calls],
                         ["chat-model", "tool-model", "tool-model", "tool-model"])
        self.assertEqual([row["role"] for row in self.history.get_recent()], ["user"])

    async def test_fenced_handoff_never_exposes_the_command(self):
        self.chat_replies = [[chr(96) * 3, '\n<shik', 'igami-task>{"goal":"SECRET"}</shikigami-task>']]
        frames = await self.send()
        self.assertEqual([model for model, _ in self.calls], ["chat-model"])
        self.assertNotIn("SECRET", json.dumps(frames))
        self.assertNotIn("shikigami-task", json.dumps(frames))
        self.assertEqual([row["role"] for row in self.history.get_recent()], ["user"])

    async def test_provider_error_after_prefix_is_not_written_as_speech(self):
        self.chat_replies = [["Visible prefix", "[LLM Error: private provider detail]"]]
        frames = await self.send()
        self.assertIn("error", frames[-1])
        self.assertNotIn("private provider detail", json.dumps(frames))
        self.assertEqual([row["role"] for row in self.history.get_recent()], ["user"])


class ChatProviderCompatibilityTests(unittest.TestCase):
    def test_native_google_base_uses_chat_completions_compatibility_endpoint(self):
        from src.llm.openai_compat import _normalize_base_url

        self.assertEqual(_normalize_base_url("https://generativelanguage.googleapis.com/v1beta/"),
                         "https://generativelanguage.googleapis.com/v1beta/openai")
        self.assertEqual(_normalize_base_url("https://openrouter.ai/api/v1/chat/completions"),
                         "https://openrouter.ai/api/v1")
