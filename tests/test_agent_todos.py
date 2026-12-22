"""Synthetic profile-bound todo tools; no model, real notes or private data."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.agent.runtime import AgentRuntime
from src.tools.todo.store import TodoStore


class AgentTodoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.sessions = {p: SimpleNamespace(id=p, profile_id=p, storage_root=str(root/p)) for p in ('a', 'b')}
        self.current = self.sessions['a']
        self.profile = {'tool_configs': {'agent': {'autonomy_enabled': True}}}
        self.preset = {'base_url': 'http://localhost:9/v1', 'model': 'fake'}
        self.config = SimpleNamespace(agent={'enabled': True, 'workspace_enabled': True,
            'todo_enabled': True, 'autonomy_enabled': True}, get_active_llm_preset=lambda: self.preset)
        app = SimpleNamespace(state=SimpleNamespace(config=self.config,
            session_manager=SimpleNamespace(get_current=lambda: self.current)))
        self.runtime = AgentRuntime(app, root=root, profile_loader=lambda _: self.profile)
        self.messages = [{'role': 'system', 'content': 'Synthetic'}, {'role': 'user', 'content': 'Synthetic request'}]
        self.run = self.runtime.prepare(self.current, self.messages, self.preset)

    async def asyncTearDown(self):
        await self.runtime.close()

    async def tool(self, name, args, request='1'):
        return await self.runtime.execute_tool(self.run.id, name, args, request)

    async def test_add_deduplicates_and_preserves_notebook(self):
        note = self.runtime.workspaces.directory('a')/'sample_notes.md'
        note.write_text('Synthetic notebook; never rewrite this.', encoding='utf-8')
        before = note.read_bytes()
        args = {'content': 'Sketch a lighthouse', 'owner': 'ai', 'source_path': 'sample_notes.md'}
        first = await self.tool('todo_add', args)
        self.assertEqual(await self.tool('todo_add', args), first)
        items = TodoStore(self.current.storage_root).get_all()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].owner, 'ai')
        self.assertEqual(items[0].last_run_id, self.run.id)
        self.assertEqual(TodoStore(self.sessions['b'].storage_root).get_all(), [])
        self.assertEqual(note.read_bytes(), before)
        with self.assertRaises(ValueError):
            await self.tool('todo_add', {**args, 'content': 'different'}, '1')

    async def test_credential_like_note_name_does_not_break_receipt_after_write(self):
        name = 'sk-research-notebook.md'
        note = self.runtime.workspaces.directory('a') / name
        note.write_text('Synthetic note')
        result = await self.tool('todo_add', {'content': 'Plan', 'owner': 'ai', 'source_path': name})
        self.assertTrue(result['ok'])
        self.assertEqual(TodoStore(self.current.storage_root).get_by_id(result['todo_id']).source_path, name)
        self.assertEqual(await self.tool('todo_add', {'content': 'Plan', 'owner': 'ai', 'source_path': name}), result)

    async def test_real_id_complete_with_result_link(self):
        result = await self.tool('todo_add', {'content': 'Sketch a lighthouse', 'owner': 'ai'})
        path = self.runtime.workspaces.directory('a')/'drawing.txt'
        path.write_text('Synthetic finished drawing')
        await self.tool('todo_update', {'todo_id': result['todo_id'], 'done': True, 'evidence_path': 'drawing.txt'}, '2')
        item = TodoStore(self.current.storage_root).get_by_id(result['todo_id'])
        self.assertTrue(item.done)
        self.assertEqual(item.evidence_path, 'drawing.txt')
        with self.assertRaises(ValueError):
            await self.tool('todo_update', {'todo_id': result['todo_id'], 'evidence_path': '../outside'}, '3')

    async def test_autonomous_tools_cannot_modify_user_todos(self):
        user = TodoStore(self.current.storage_root).add('User responsibility')
        await self.runtime.cancel(self.run.id, 'a')
        self.run = self.runtime.prepare(self.current, self.messages, self.preset, origin='reflection')
        for name, args in [('todo_update', {'todo_id': user.id, 'done': True}),
                           ('todo_delete', {'todo_id': user.id}), ('todo_add', {'content': 'new', 'owner': 'user'})]:
            with self.assertRaises(ValueError):
                await self.tool(name, args, name)
        self.assertFalse(TodoStore(self.current.storage_root).get_by_id(user.id).done)
        result = await self.tool('todo_add', {'content': 'Own project'}, 'own')
        self.assertEqual(TodoStore(self.current.storage_root).get_by_id(result['todo_id']).owner, 'ai')

    async def test_disabled_tool_and_strict_arguments(self):
        for args in ({'content': 'x', 'profile_id': 'b'}, {'content': ''}, {'content': 'x', 'priority': True}):
            with self.assertRaises(ValueError):
                await self.tool('todo_add', args)
        self.config.agent['todo_enabled'] = False
        with self.assertRaises(ValueError):
            await self.tool('todo_add', {'content': 'blocked'})

    async def test_user_todo_due_date_tracks_one_reminder_through_its_lifecycle(self):
        import time
        due = time.time() + 3600
        created = await self.tool('todo_add', {'content': 'Interview', 'owner': 'user', 'due_date': due})
        linked = [row for row in self.runtime.reminders.list_for('a') if row['status'] == 'scheduled']
        self.assertEqual([(row['todo_id'], row['label']) for row in linked], [(created['todo_id'], 'Interview')])

        await self.tool('todo_update', {'todo_id': created['todo_id'], 'content': 'Online interview',
                                       'due_date': due + 60}, '2')
        linked = [row for row in self.runtime.reminders.list_for('a') if row['status'] == 'scheduled']
        self.assertEqual([(row['todo_id'], row['label']) for row in linked], [(created['todo_id'], 'Online interview')])

        await self.tool('todo_update', {'todo_id': created['todo_id'], 'done': True}, '3')
        self.assertEqual([row for row in self.runtime.reminders.list_for('a') if row['status'] == 'scheduled'], [])
        await self.tool('todo_update', {'todo_id': created['todo_id'], 'done': False}, '4')
        self.assertEqual(len([row for row in self.runtime.reminders.list_for('a') if row['status'] == 'scheduled']), 1)
        await self.tool('todo_delete', {'todo_id': created['todo_id']}, '5')
        self.assertEqual([row for row in self.runtime.reminders.list_for('a') if row['status'] == 'scheduled'], [])

        plan = await self.tool('todo_add', {'content': 'Own plan', 'owner': 'ai', 'due_date': due}, '6')
        self.assertEqual([row for row in self.runtime.reminders.list_for('a') if row.get('todo_id') == plan['todo_id']], [])

    async def test_reflection_gets_only_own_pending_plans_without_reading_notebook(self):
        from src.agent.todo_tools import reflection_plan_context
        store = TodoStore(self.current.storage_root)
        store.add('Private user responsibility')
        plan = store.add('Own unfinished drawing', owner='ai')
        done = store.add('Finished idea', owner='ai')
        store.update(done.id, done=True)
        context = reflection_plan_context(self.runtime, self.current)
        self.assertIn('Own unfinished drawing', context)
        self.assertIn(plan.id, context)
        self.assertNotIn('Private user responsibility', context)
        self.assertNotIn('Finished idea', context)
        self.assertNotIn('Own unfinished drawing', reflection_plan_context(self.runtime, self.sessions['b']))
        self.config.agent['enabled'] = False
        self.assertEqual(reflection_plan_context(self.runtime, self.current), '')
        self.config.agent['enabled'] = True
        self.config.agent['todo_enabled'] = False
        self.assertEqual(reflection_plan_context(self.runtime, self.current), '')

    async def test_cancel_resume_and_reflect_after_revocation(self):
        from src.agent.todo_tools import reflection_plan_context
        await self.stage_file()
        parent = self.run.id
        await self.runtime._publish(self.run, {"type": "cancelled"})
        self.run = self.runtime.prepare(self.current, self.messages, self.preset, continue_run_id=parent)
        await self.stage_file()
        await self.runtime._publish(self.run, {"type": "completed"})
        self.config.agent.update(enabled=False, autonomy_independent=True)
        self.assertIn("kite.md", reflection_plan_context(self.runtime, self.current))
        self.config.agent.update(workspace_enabled=False)
        context = reflection_plan_context(self.runtime, self.current)
        self.assertIn("Fold", context)
        self.assertNotIn("kite.md", context)
        self.assertEqual(len(TodoStore(self.current.storage_root).get_all()), 1)

    async def test_redacted_live_error_and_replay(self):
        from src.api.agent import _public_run
        await self.runtime._publish(self.run, dict(type="tool_call", tool_name="observe_screen", call_id="s"))
        await self.runtime._publish(self.run, dict(type="tool_result", call_id="s", is_error=True,
                                                  content=[{"type": "text", "text": "private pixels"}]))
        self.run.queue.get_nowait()
        live = self.run.queue.get_nowait()["agent_event"]
        saved = _public_run(self.runtime, self.runtime.store.get_run(self.run.id))["events"][-1]
        for row in (live, saved):
            self.assertTrue(row["is_error"])
            self.assertNotIn("private pixels", str(row))
        self.assertEqual(live["content"], saved["content"])

    async def test_worker_conclusion_requires_completed_evidence(self):
        from src.agent.projection import reply_evidence
        self.run.task_reply = "x" * 5000
        result = dict(events=[dict(type="tool_result", result={"is_error": True})], actions=[])
        def evidence(state):
            return reply_evidence(self.run, {"state": state}, result, screen_allowed=False)
        self.assertNotIn("worker_conclusion", evidence("completed"))
        result["events"][0]["result"]["is_error"] = False
        self.assertNotIn("worker_conclusion", evidence("failed"))
        self.assertEqual(len(evidence("completed")["worker_conclusion"]), 4000)

    async def test_calendar_rollover_and_no_invented_deadline(self):
        from datetime import datetime
        with patch("src.agent.calendar_tool.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2028, 2, 28, 23, 54)
            date = await self.tool("calendar_resolve", {"days": 1})
            self.assertEqual(date["date"], "2028-02-29")
            self.assertNotIn("due_date", date)
            row = await self.tool("calendar_resolve", {"date": "2029-01-01", "days": -1, "at": "13:15"})
            self.assertEqual(datetime.fromtimestamp(row["due_date"]), datetime(2028, 12, 31, 13, 15))
            with self.assertRaises(ValueError):
                await self.tool("calendar_resolve", {"date": "2029-02-29"})
        self.assertFalse(TodoStore(self.current.storage_root).get_all())

    async def test_page_after_filters(self):
        store = TodoStore(self.current.storage_root)
        for i in range(23):
            store.add(f"Piece {i}", owner="ai")
        first = await self.tool("todo_list", {"owner": "ai", "limit": 20})
        last = await self.tool("todo_list", {"owner": "ai", "offset": first["next_offset"]})
        self.assertIsNone(last["next_offset"])
        self.assertEqual(len({r["id"] for r in first["todos"] + last["todos"]}), 23)

    async def test_autonomy_only_plan_and_catalog(self):
        from src.agent.todo_tools import reflection_plan_context
        self.config.agent.update(enabled=False, autonomy_independent=True)
        TodoStore(self.current.storage_root).add("Design a kite", owner="ai")
        (self.runtime.workspaces.directory("a") / "kite.md").write_text("paper")
        self.assertIn("Design a kite", reflection_plan_context(self.runtime, self.current))
        self.assertEqual(self.runtime.workspace_context("a"), "")
        self.assertIn("kite.md", self.runtime.workspace_context("a", origin="reflection"))

    async def test_replay_filters_each_source_even_with_file_access(self):
        store = self.runtime.store
        await self.runtime._publish(self.run, {"type": "completed"})
        store.begin_run("earlier", "a", "earlier")
        for key in ("read", "history_search", "timer_create", "memory_search", "web_search", "task_context"):
            store.append_event("earlier", dict(type="tool_call", tool_name=key, call_id=key))
            store.append_event("earlier", dict(type="tool_result", call_id=key, summary=key))
        store.finish_run("earlier", "completed")
        self.profile["tool_configs"]["timer"] = {"enabled": False}
        self.run = self.runtime.prepare(self.current, self.messages, self.preset, continue_run_id="earlier")
        result = await self.tool("task_context", {"run_id": "earlier"})
        self.assertEqual([row["call_id"] for row in result["events"]], ["read", "read"])
        self.assertTrue(result["events_truncated"])
        child = self.run
        self.assertNotIn("history_search", str(child.envelope))
        self.assertNotIn("timer_create", str(child.envelope))

    async def stage_file(self):
        from src.agent.worker_mount import WorkerMount
        mount = self.run.worker_mount = WorkerMount(self.runtime.workspaces, "a", self.run.id)
        (mount.path / "kite.md").write_text("model")
        pending = await self.tool("todo_add", {"content": "Fold", "source_path": "kite.md", "owner": "ai"})
        self.assertTrue(pending["pending_publication"])
        await self.tool("workspace_describe", {"path": "kite.md", "description": "Flier"}, "2")
        self.assertFalse(TodoStore(self.current.storage_root).get_all())
        return mount

    async def test_pending_plan_read_update_and_cancel(self):
        await self.stage_file()
        plan, = (await self.tool("todo_list", {"owner": "ai"}))["todos"]
        self.assertTrue(plan["pending_publication"])
        result = await self.tool("todo_update", {"todo_id": plan["id"], "done": True}, "4")
        self.assertTrue(result["done"])
        self.assertFalse((await self.tool("todo_list", {}))["todos"])
        await self.runtime._publish(self.run, {"type": "cancelled"})
        self.assertFalse(TodoStore(self.current.storage_root).get_all())

    async def test_virtual_workspace_prefix_and_traversal(self):
        await self.stage_file()
        plan, = (await self.tool("todo_list", {}))["todos"]
        for index, path in enumerate(("/workspace/kite.md", "./kite.md")):
            await self.tool("todo_update", {"todo_id": plan["id"], "source_path": path}, str(20 + index))
        for path in ("/workspace/../private", "/workspace/", "./../private", "/other/kite.md"):
            with self.assertRaises(ValueError):
                await self.tool("todo_update", {"todo_id": plan["id"], "source_path": path}, "30")
        await self.runtime._publish(self.run, {"type": "completed"})
        self.assertEqual(TodoStore(self.current.storage_root).get_by_id(plan["id"]).source_path, "kite.md")

    async def test_concurrent_edit_preserved(self):
        from src.agent.worker_mount import WorkerMount
        store = TodoStore(self.current.storage_root)
        item = store.add("Inspect valves", owner="ai")
        self.run.worker_mount = WorkerMount(self.runtime.workspaces, "a", self.run.id)
        await self.tool("todo_update", {"todo_id": item.id, "done": True})
        store.update(item.id, content="Inspect filter")
        await self.runtime._publish(self.run, {"type": "completed"})
        self.assertFalse(store.get_by_id(item.id).done)
        self.assertEqual(store.get_by_id(item.id).content, "Inspect filter")

    async def test_new_file_links_commit_only_after_publish(self):
        await self.stage_file()
        self.runtime._mark_stopped(self.run)
        await self.runtime._publish(self.run, {"type": "completed"})
        self.assertIn("Flier", self.runtime.workspace_context("a"))
        self.assertEqual(TodoStore(self.current.storage_root).get_all()[0].source_path, "kite.md")

    async def test_cancel_discards_new_file_links(self):
        await self.stage_file()
        await self.runtime._publish(self.run, {"type": "cancelled"})
        self.assertFalse(TodoStore(self.current.storage_root).get_all())
        self.assertNotIn("Flier", self.runtime.workspace_context("a"))

    async def test_failed_publish_discards_new_file_links(self):
        mount = await self.stage_file()
        with patch.object(mount, "publish", side_effect=ValueError("conflict")):
            await self.runtime._publish(self.run, {"type": "completed"})
        self.assertFalse(TodoStore(self.current.storage_root).get_all())
        self.assertNotIn("Flier", self.runtime.workspace_context("a"))

    async def test_permission_revocation_and_switch_keep_original_owner(self):
        self.current = self.sessions['b']
        created = await self.tool('todo_add', {'content': 'Belongs to a'})
        self.assertIsNotNone(TodoStore(self.sessions['a'].storage_root).get_by_id(created['todo_id']))
        self.assertEqual(TodoStore(self.sessions['b'].storage_root).get_all(), [])
        self.profile['tool_configs']['todo'] = {'enabled': False}
        with self.assertRaises(ValueError):
            await self.tool('todo_delete', {'todo_id': created['todo_id']}, '2')


class TodoMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_catalog_and_write_annotations(self):
        from unittest.mock import AsyncMock
        if __package__:
            from .test_agent_business_tools import business_client
        else:
            from test_agent_business_tools import business_client
        from src.agent.todo_tools import TODO_TOOLS
        callback = AsyncMock(return_value={'ok': True})
        async with business_client(callback, TODO_TOOLS) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            for name in TODO_TOOLS:
                self.assertFalse(tools[name].inputSchema['additionalProperties'])
                self.assertEqual(tools[name].annotations.readOnlyHint, name == 'todo_list')
            self.assertTrue(tools['todo_delete'].annotations.destructiveHint)
            self.assertFalse((await client.call_tool('todo_add', {'content': 'Synthetic plan', 'owner': 'ai'})).isError)
            self.assertEqual(callback.await_args.args[0], 'todo_add')
            self.assertEqual(callback.await_args.args[1]['owner'], 'ai')
            await client.call_tool("todo_update", {"todo_id": "abc", "content": "Reword"})
            self.assertEqual(callback.await_args.args[0], "todo_update")
            self.assertNotIn("due_date", callback.await_args.args[1])
            await client.call_tool("todo_update", {"todo_id": "abc", "clear_due_date": True})
            self.assertIsNone(callback.await_args.args[1]["due_date"])
            await client.call_tool("todo_list", {"offset": 20})
            self.assertEqual(callback.await_args.args[1]["offset"], 20)
            before = callback.await_count
            self.assertTrue((await client.call_tool('todo_add', {'content': 'x', 'priority': True})).isError)
            self.assertTrue((await client.call_tool('todo_add', {'content': 'x', 'profile_id': 'other'})).isError)
            self.assertEqual(callback.await_count, before)

