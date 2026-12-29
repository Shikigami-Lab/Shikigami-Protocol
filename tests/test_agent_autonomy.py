"""Synthetic, model-free reflection action acceptance and isolation."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.agent.autonomy import AutonomyRunner
from src.agent.runtime import AgentRuntime
from src.agent.settings import normalize_settings
from src.core.reflection import _parse_reflection_response


class AutonomyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sessions = {p: SimpleNamespace(id=p, profile_id=p) for p in ('a', 'b', 'c')}
        self.current = self.sessions['a']
        self.profiles = {p: {'tool_configs': {'agent': {'autonomy_enabled': True}}} for p in self.sessions}
        self.config = SimpleNamespace(agent={'enabled': True, 'workspace_enabled': True,
            'autonomy_enabled': True, 'autonomy_interval_seconds': 60,
            'autonomy_max_requests_per_hour': 12},
            get_active_llm_preset=lambda: {'base_url': 'http://localhost:9999/v1', 'model': 'fake'})
        self.app = SimpleNamespace(state=SimpleNamespace(config=self.config,
            session_manager=SimpleNamespace(get_current=lambda: self.current)))
        self.runtime = AgentRuntime(self.app, root=self.tmp.name, profile_loader=self.profiles.get)
        self.runner = AutonomyRunner(self.runtime)
        self.runtime.autonomy = self.runner
        self.started = []
        self.messages = [{'role': 'system', 'content': 'Synthetic character'}, {'role': 'user', 'content': 'Synthetic action'}]
        self.builder = patch.object(self.runner, '_build_messages', side_effect=lambda s, g, p: self.messages)
        self.builder.start()
        self.addCleanup(self.builder.stop)

        async def drive(run):
            self.started.append(run)
            directory = self.runtime.workspaces.directory(run.profile_id)
            (directory / 'note.txt').write_text(run.profile_id, encoding='utf-8')
            await self.runtime._publish(run, {'type': 'tool_call', 'tool_name': 'write', 'arguments': '{}'})
            await self.runtime._publish(run, {'type': 'completed'})
            await run.queue.put(None)
        self.drive = patch.object(self.runtime, '_drive', side_effect=drive)
        self.drive.start()
        self.addCleanup(self.drive.stop)

    async def asyncTearDown(self):
        await self.runner.close()
        await self.runtime.close()

    async def settle(self):
        await asyncio.gather(*list(self.runner.tasks))

    async def test_autonomous_diary_to_fact_stays_bound_after_switch(self):
        from src.core.session import Session
        from src.memory.memory_manager import MemoryManager
        from src.memory.long_term_store import LongTermStore
        from test_agent_business_tools import business_client

        self.config.agent.update(memory_enabled=True, workspace_enabled=False)
        self.profiles['a']['tool_configs']['agent']['memory_write_enabled'] = True
        self.app.state.memory_managers = {}
        for key in ('a', 'b'):
            role = Session(key, key, key, str(Path(self.tmp.name) / key))
            self.sessions[key] = role
            self.addCleanup(role.shutdown)
            mgr = MemoryManager(key, role.storage_root, app_memory_cfg={"enabled": True})
            self.app.state.memory_managers[key] = mgr
            mgr.day_store.add_summary("2025-05-11", "Choir " + key)
        self.current = self.sessions['a']
        saved = []

        async def drive(run):
            async def invoke(name, args, rid):
                return await self.runtime.execute_tool(run.id, name, args, rid)
            try:
                self.current = self.sessions['b']
                async with business_client(invoke, tuple(self.runtime._business_tools(run))) as client:
                    page = await client.call_tool("summary_read", {"entry_id": "2025-05-11"})
                    self.assertEqual(page.structuredContent["text"], "Choir a")
                    added = await client.call_tool("memory_add", dict(note="I enjoyed the choir", subject="self"))
                    saved.append(added.structuredContent["id"])
                await self.runtime._publish(run, {"type": "completed"})
            finally:
                await run.queue.put(None)

        with patch.object(self.runtime, "_drive", side_effect=drive):
            self.assertTrue(await self.runner.start(self.current, "Review the choir diary", "diary"))
            await self.settle()
        self.assertEqual(len(saved), 1)
        self.assertEqual(LongTermStore(self.sessions['a'].storage_root).get_by_id(saved[0]).subject, "self")
        self.assertEqual(self.app.state.memory_managers['b'].facts.count(), 0)

    def test_reflection_memory_decisions_follow_effective_permissions(self):
        from src.core.reflection import _add_memory_decision
        for locale in ("zh", "en"):
            for enabled in (False, True):
                for writing in (False, True):
                    messages = [{"role": "system", "content": "role"}, {"role": "user", "content": "reflect"}]
                    access = dict(memory_enabled=enabled, memory_write_enabled=writing)
                    _add_memory_decision(messages, access, locale)
                    self.assertEqual(messages[0]["content"], "role")
                    text = messages[-1]["content"]
                    self.assertEqual("summary_read" in text, enabled)
                    self.assertEqual("memory_add" in text, enabled and writing)
                    self.assertEqual("memory_update" in text, enabled and writing)
                    if not enabled:
                        self.assertEqual(text, "reflect")

    async def test_reflection_identity_marks_only_the_internal_trigger(self):
        self.messages[1:1] = [dict(role="user", content="I like sailing."),
                              dict(role="assistant", content="I prefer hiking.")]
        original = [dict(m) for m in self.messages]
        run = await self.runner._admit(self.current, "Save my view", "own", "reflection")
        turns = run.envelope["messages"]
        await self.runtime.cancel(run.id, run.profile_id)
        self.assertIn("[Execution identity]", turns[0]["content"])
        self.assertIn("character (self)", turns[0]["content"])
        self.assertEqual(turns[1:3], original[1:3])
        self.assertIn("[Internal goal", turns[-1]["content"])
        self.assertEqual(self.messages, original)

    async def test_scheduled_goal_does_not_inherit_self_authorship(self):
        self.app.state.session_manager.list_sessions = lambda: [self.current]
        self.config.agent["web_enabled"] = True
        run = await self.runner._admit(self.current, "My request", "planned", "reflection", scheduled=True)
        self.assertEqual(run.envelope["messages"], self.messages)
        self.assertTrue(run.access["web_enabled"])
        self.assertEqual(run.web_scope, "direct")
        await self.runtime.cancel(run.id, run.profile_id)

    async def test_selected_tool_model_is_used_for_autonomy_prompt_and_gateway(self):
        selected = {'base_url': 'http://localhost:9999/v1', 'model': 'tool-fixture'}
        self.config.llm_presets = {'tools': selected}
        self.config.agent['model_preset'] = 'tools'
        self.assertTrue(await self.runner.start(self.current, 'write a note', 'model-choice'))
        await self.settle()
        self.assertEqual(self.started[0].gateway.route['model'], 'tool-fixture')
        self.assertEqual(self.runner._build_messages.call_args.args[2], selected)
        self.assertEqual(self.config.get_active_llm_preset()['model'], 'fake')

    async def test_exploration_is_quiet_scoped_bounded_and_expires(self):
        import time
        from src.core.topics import get_source, TopicSourceContext
        from src.core.reflection import _add_exploration_option

        self.config.agent.update(web_enabled=True, workspace_enabled=True)
        self.config.get_topic_discovery_config = lambda: {
            "enabled": True, "sources": {"web_research": {"enabled": True}}}
        self.app.state.agent_runtime = self.runtime
        ctx = TopicSourceContext("a", self.tmp.name, session=self.current, app=self.app)
        source = get_source("web_research")
        self.assertEqual(source.get_candidates(ctx), [])
        goal = "explore: public telescope designs"
        self.assertFalse(await self.runner.start(self.current, goal, "outbox", from_tool_results=True))
        self.assertFalse(await self.runner.start(self.current, "explore: /workspace/example.txt", "secret"))
        self.assertTrue(_add_exploration_option([{"content": ""}], self.runner, self.current, "en"))
        async def drive(run):
            self.assertLessEqual(run.gateway.max_requests, self.config.agent["autonomy_max_requests_per_hour"])
            self.assertEqual(run.envelope["origin"], "proactive")
            self.assertNotIn("private.txt", str(run.envelope))
            result = {"ok": True, "results": [{"title": "Optics",
                      "url": "https://example.org/lens", "snippet": "Reflector geometry."}]}
            with patch("src.agent.business_tools.call_business_tool", return_value=result) as search:
                async def ask(q):
                    await self.runtime.execute_tool(run.id, "web_search", {"query":q}, "search")
                run.model_queries.update(("Telescope designs", "Telescope geometry", "Telescope mirrors", "  TELESCOPE  designs "))
                await ask("Telescope designs")
                with self.assertRaises(ValueError):
                    await ask("  TELESCOPE  designs ")
                await ask("Telescope geometry")
                await ask("Telescope mirrors")
                self.assertEqual(search.await_count, 3)
            await self.runtime._publish(run, {"type":"completed"})
            await run.queue.put(None)
        with patch.object(self.runtime, "_drive", side_effect=drive), \
                patch.object(self.runtime, "workspace_context", return_value="private.txt"):
            self.assertTrue(await self.runner.start(self.current, goal, "search-cycle"))
            await self.settle()
        candidate, = source.get_candidates(ctx)
        self.assertIn("Optics", candidate.summary)
        self.assertIsNotNone(source.resolve(candidate.item_id, ctx))
        # A deferred finding can coexist with a different investigation.
        request = [{"role":"system", "content":""}, {"role":"user","content":""}]
        self.assertTrue(_add_exploration_option(request, self.runner, self.current, "zh"))
        self.assertIn(candidate.ref, request[1]["content"])
        self.assertIn("share_note", request[0]["content"])
        self.assertFalse(await self.runner.start(self.current, goal, "duplicate"))
        self.assertFalse(await self.runner.start(self.current, "explore: different", "busy"))
        self.assertIsNone(self.runtime.store.pending_discovery("b"))
        self.assertEqual(self.runtime.reflection_results("a"), [])
        self.runner.group_view = True
        self.assertEqual(source.get_candidates(ctx), [])
        self.runner.group_view = False
        self.config.agent.update(web_enabled=False)
        self.assertIsNone(source.resolve(candidate.item_id, ctx))
        self.config.agent.update(web_enabled=True)
        with patch("src.agent.link_store.time.time", return_value=time.time()+86401):
            self.assertIsNone(self.runtime.store.pending_discovery("a"))
        self.runtime.store.invalidate("a")
        self.assertIsNone(self.runtime.store.pending_discovery("a"))

    async def test_proactive_research_uses_only_public_query_and_web_tools(self):
        self.config.agent.update(web_enabled=True, history_enabled=True, todo_enabled=True)
        self.config.get_topic_discovery_config = lambda: {
            "enabled": True, "sources": {"web_research": {"enabled": True}},
        }

        async def drive(run):
            self.assertEqual(run.envelope["origin"], "proactive")
            self.assertFalse(run.timer_enabled)
            self.assertEqual([k for k,v in run.access.items() if v], ["web_enabled"])
            self.assertEqual(self.runtime._business_tools(run), ["web_search"])
            self.assertEqual(run.envelope["messages"][-1]["content"], "Public aquarium exhibits")
            result = {"ok":True,"results":[{"title":"Aquarium exhibition","url":"https://example.test/exhibit",
                                             "snippet":"A new public exhibition is open."}]}
            with patch("src.agent.business_tools.call_business_tool", return_value=result) as search:
                with self.assertRaisesRegex(ValueError, "public query"):
                    await self.runtime.execute_tool(run.id,"web_search",{"query":"phone +1 234 567 8910"},"private")
                search.assert_not_awaited()
                run.model_queries.add("Public aquarium exhibits")
                await self.runtime.execute_tool(run.id,"web_search",{"query":"Public aquarium exhibits"},"search")
                self.assertEqual(run.research_fetch_urls, {"https://example.test/exhibit"})
            await self.runtime._publish(run, {"type":"reply_delta","text":"A new public exhibition opened."})
            await self.runtime._publish(run, {"type":"completed"})
            await run.queue.put(None)

        with patch.object(self.runtime, "_drive", side_effect=drive):
            result = await self.runner.research(self.current, "Public aquarium exhibits", "cycle")
        self.assertEqual(result["sources"][0]["url"], "https://example.test/exhibit")
        self.assertEqual(self.runtime.store.list_runs("a")[0]["origin"], "proactive")
        self.assertEqual(self.runtime.reflection_results("a"), [])
        self.runner._build_messages.assert_not_called()

    async def test_proactive_budget_exhaustion_keeps_only_successful_web_sources(self):
        self.config.agent["web_enabled"] = True
        self.config.get_topic_discovery_config = lambda: {
            "enabled": True, "sources": {"web_research": {"enabled": True}},
        }
        async def drive(run):
            run.research_sources["https://example.test/exhibit"] = {
                "url":"https://example.test/exhibit","title":"Aquarium exhibition","snippet":"Now open",
            }
            run.autonomy_summary = "Unfinished research summary"
            run.gateway.limit_reached = True
            await self.runtime._publish(run, {"type":"failed","error":"Model request limit reached"})
            await run.queue.put(None)
        with patch.object(self.runtime, "_drive", side_effect=drive):
            result = await self.runner.research(self.current, "Public aquarium exhibits", "partial")
        self.assertEqual(result["summary"], "")
        self.assertEqual(result["sources"][0]["url"], "https://example.test/exhibit")

    async def test_default_off_and_strict_settings(self):
        self.assertFalse(normalize_settings()['autonomy_enabled'])
        for value in ({'autonomy_enabled': 1}, {'autonomy_interval_seconds': 0}, {'autonomy_max_requests_per_hour': True}):
            with self.assertRaises(ValueError):
                normalize_settings(value)
        self.config.agent['autonomy_enabled'] = False
        self.profiles['a']['tool_configs']['agent']['autonomy_enabled'] = None
        self.assertFalse(await self.runner.start(self.current, 'write a note', 'cycle-1'))
        self.config.agent['autonomy_enabled'] = True
        self.profiles['a']['tool_configs']['agent']['autonomy_enabled'] = False
        self.assertFalse(await self.runner.start(self.current, 'write a note', 'cycle-1'))

    async def test_role_tool_master_switch_blocks_auto_and_running_calls(self):
        self.profiles['a']['tool_configs']['agent']['enabled'] = False
        self.assertFalse(await self.runner.start(self.current, 'write', 'cycle-1'))
        self.profiles['a']['tool_configs']['agent']['enabled'] = True
        self.assertTrue(await self.runner.start(self.current, 'write', 'cycle-2'))
        run = next(iter(self.runtime._runs.values()))
        self.profiles['a']['tool_configs']['agent']['enabled'] = False
        with self.assertRaises(ValueError):
            self.runtime._authorize(run)
        await self.runtime.cancel(run.id, 'a')
        await self.settle()

    async def test_three_roles_keep_files_origin_results_and_no_chat_writes(self):
        self.config.agent['autonomy_max_requests_per_hour'] = 18
        for profile in self.sessions:
            self.current = self.sessions[profile]
            self.assertTrue(await self.runner.start(self.current, 'write a note', 'cycle-1'))
            await self.settle()
            row = self.runtime.store.list_runs(profile)[0]
            self.assertEqual(row['origin'], 'reflection')
            self.assertIsNone(row.get('user_message_id'))
            self.assertEqual((self.runtime.workspaces.directory(profile) / 'note.txt').read_text(), profile)
            self.assertTrue(self.runtime.reflection_results(profile))
        self.assertEqual([r.profile_id for r in self.started], ['a', 'b', 'c'])

    async def test_group_inactive_foreground_and_receipts_do_not_launch(self):
        self.runner.group_view = True
        self.assertFalse(await self.runner.start(self.current, 'write', 'view'))
        self.runner.group_view = False
        group = SimpleNamespace(id='group', profile_id='a')
        self.assertFalse(await self.runner.start(group, 'write', 'g'))
        self.assertFalse(await self.runner.start(self.sessions['b'], 'write', 'b'))
        self.app.state.chat_streaming_sessions = {'a'}
        self.assertFalse(await self.runner.start(self.current, 'write', 'chat'))
        self.app.state.chat_streaming_sessions = set()
        self.assertFalse(await self.runner.start(self.current, 'write', 'receipt', from_tool_results=True))
        self.assertEqual(self.runtime.store.list_runs('a'), [])

    async def test_no_tool_outcome_reaches_reflection_without_timer_side_effects(self):
        async def drive(run):
            self.assertFalse(run.timer_enabled)
            with self.assertRaises(ValueError):
                await self.runtime.execute_timer(run.id, 'timer_create', {'seconds': 60, 'label': 'no'}, 'timer')
            with self.assertRaisesRegex(ValueError, 'disabled'):
                await self.runtime.execute_timer(run.id, 'timer_schedule',
                    {'due_at': '2099-01-01T12:00:00+08:00', 'label': 'no'}, 'reminder')
            await self.runtime._publish(run, {'type': 'reply_delta', 'text': 'Synthetic research conclusion'})
            await self.runtime._publish(run, {'type': 'completed'})
            await run.queue.put(None)
        with patch.object(self.runtime, '_drive', side_effect=drive):
            self.assertTrue(await self.runner.start(self.current, 'consider a topic', 'cycle-1'))
            await self.settle()
        result = self.runtime.reflection_results('a')[0]['payload']['result']
        self.assertEqual(result['outcome']['summary'], 'Synthetic research conclusion')
        self.assertEqual(result['outcome']['artifacts'], [])

    async def test_switch_preserves_owner_and_revocation_blocks_further_calls(self):
        self.assertTrue(await self.runner.start(self.current, 'write a note', 'cycle-1'))
        run = next(iter(self.runtime._runs.values()))
        self.current = self.sessions['b']
        self.runtime._authorize(run)
        self.assertEqual(run.envelope['origin'], 'reflection')
        self.assertEqual(run.envelope['profile_id'], 'a')
        self.assertFalse(self.runtime.store.get_run(run.id, 'b'))
        self.profiles['a']['tool_configs']['agent']['autonomy_enabled'] = False
        with self.assertRaises(ValueError):
            self.runtime._authorize(run)
        await self.runtime.cancel(run.id, 'a')
        await self.settle()

    async def test_cooldown_duplicate_and_budget_boundaries(self):
        store = self.runtime.store
        with patch('src.agent.link_store.time.time', return_value=10000):
            self.assertEqual(store.claim_autonomy('one', 'a', 'Write  a NOTE', 60, 12, 6), 6)
            self.assertEqual(store.claim_autonomy('two', 'a', 'different', 60, 12, 6), 0)
        with patch('src.agent.link_store.time.time', return_value=10061):
            self.assertEqual(store.claim_autonomy('three', 'a', 'write a note', 60, 12, 6), 0)
            self.assertEqual(store.claim_autonomy('four', 'b', 'write a note', 60, 12, 6), 6)
            self.assertEqual(store.claim_autonomy('five', 'c', 'other', 60, 12, 6), 0)
        with patch('src.agent.link_store.time.time', return_value=14000):
            self.assertEqual(store.claim_autonomy('six', 'c', 'other', 60, 12, 6), 6)

    async def test_schedule_occurrences_share_budget_but_not_goal_cooldown(self):
        store = self.runtime.store
        def claim(key):
            return store.claim_autonomy(key, "a", "Check the latest draft", 3600, 4, 2, calendar=True)
        with patch("src.agent.link_store.time.time", return_value=10004):
            self.assertEqual(claim("first-day"), 2)
            self.assertFalse(claim("first-day"))
            self.assertEqual(claim("another-task"), 2)
            self.assertEqual(claim("no-budget"), 0)
        with patch("src.agent.link_store.time.time", return_value=10001 + 86400):
            self.assertEqual(claim("next-day"), 2)
            self.assertFalse(claim("first-day"))

    async def test_duplicate_busy_and_global_budget_are_durable(self):
        self.config.agent['autonomy_max_requests_per_hour'] = 2
        self.assertTrue(await self.runner.start(self.current, 'write a note', 'cycle-1'))
        self.assertFalse(await self.runner.start(self.current, 'other', 'cycle-2'))
        await self.settle()
        self.assertEqual(self.started[0].gateway.max_requests, 2)
        self.current = self.sessions['b']
        self.assertFalse(await self.runner.start(self.current, 'other', 'cycle-3'))
        await self.runner.close()
        await self.runtime.close()
        self.runtime = AgentRuntime(self.app, root=self.tmp.name, profile_loader=self.profiles.get)
        self.runner = AutonomyRunner(self.runtime)
        self.runtime.autonomy = self.runner
        self.assertFalse(self.runtime.store.claim_autonomy('new', 'a', 'write a note', 60, 12, 6))

    async def test_optional_action_parser_rejects_objects_and_oversized_goals(self):
        for action, expected in [('write a note', 'write a note'), (None, ''), ({'tool': 'bash'}, ''), ('x' * 1001, '')]:
            result = await _parse_reflection_response(json.dumps({'thought': 'Synthetic', 'action': action}))
            self.assertEqual(result['action'], expected)

