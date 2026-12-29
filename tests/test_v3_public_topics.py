"""R04: exercise host admission and outbound adapters with synthetic data only."""
import asyncio
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from src.agent.public_topics import approved_subjects, is_public_query, model_searches, research_body, research_messages
from src.agent.runtime import AgentRuntime
from src.core.reflection import _add_exploration_option


PRIVATE = "琥珀折扇夹着第七枚灰蓝纸环"
SUBJECT = "Mineralogy"
FOCUSED = "How does iridescence form in labradorite"
REFINED = "Exsolution lamellae optical spacing measurements"


class PublicResearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.session = SimpleNamespace(id="synthetic-slot", profile_id="synthetic-slot",
                                       private_title=PRIVATE, history=[PRIVATE])
        self.config = SimpleNamespace(
            agent=dict(enabled=True, autonomy_enabled=True, web_enabled=True, workspace_enabled=True),
            get_active_llm_preset=lambda: dict(base_url="https://model.invalid/v1", model="mock",
                                               extra_body={"user": PRIVATE}),
            get_topic_discovery_config=lambda: dict(enabled=True, sources={"web_research": {"enabled": True}}))
        state = SimpleNamespace(config=self.config, session_manager=SimpleNamespace(get_current=lambda: self.session))
        self.runtime = AgentRuntime(SimpleNamespace(state=state), root=root.name, profile_loader=lambda _: {})
        self.runner = self.runtime.autonomy
        self.runner.public_topics = approved_subjects([SUBJECT, "Glaciology"])
        self.topic = next(iter(self.runner.public_topics))
        self.addAsyncCleanup(self.runtime.close)

    async def test_unmapped_private_interest_never_admitted(self):
        self.assertTrue(is_public_query(PRIVATE))  # Deliberately invisible to the secondary filter.
        with patch.object(self.runtime.store, "claim_autonomy", return_value=0) as claim:
            for value in (PRIVATE, self.topic + PRIVATE, "pub-missing", "Glaciology Mineralogy"):
                with self.subTest(selection=value):
                    self.assertIsNone(await self.runner.research(self.session, value, "unknown"))
                    self.assertFalse(await self.runner.start(self.session, "explore:" + value, "unknown-action"))
            claim.assert_not_called()

    async def test_public_model_and_search_provider_receive_only_public_material(self):
        sent, searches = [], []

        def provider(request):
            sent.append(json.loads(request.content))
            args = json.dumps({"query": [FOCUSED, REFINED, SUBJECT][len(sent) - 1]})
            fragments = [{"name": "mcp__shikigami__web_search", "arguments": args[:15]},
                         {"arguments": args[15:]}]
            frames = [json.dumps({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": fn}]}}]})
                      for fn in fragments]
            return httpx.Response(200, text="".join("data: " + frame + "\n\n" for frame in frames) + "data: [DONE]\n\n")

        async def search(query, max_results, *, raise_on_error):
            searches.append((query, max_results, raise_on_error))
            snippet = "Optical interference from exsolution lamellae" if len(searches) == 1 else "Measured spacing"
            return [{"url": f"https://paper.invalid/{len(searches)}/{i}", "title": "Crystal structures",
                     "snippet": f"{snippet} {i}"} for i in range(5)]

        async def drive(run):
            try:
                self.assertNotIn(self.session.id, str(run.envelope))
                self.assertNotIn(self.topic, str(run.envelope))
                self.assertEqual(run.envelope["messages"][-1]["content"], SUBJECT)

                async def ask(query):
                    return await self.runtime.execute_tool(run.id, "web_search", {"query": query}, "probe")

                with self.assertRaises(ValueError):
                    await ask(FOCUSED)  # No model authority yet.
                name = "mcp__shikigami__web_search"
                request = {"method": "POST", "path": "/v1/chat/completions",
                           "body": {"messages": run.envelope["messages"], "user": self.session.id,
                                    "tools": [{"type": "function", "function": {"name": name, "description": PRIVATE}}],
                                    "metadata": {"path": "/workspace/" + PRIVATE}, "stream": True,
                                    "stream_options": {"include_usage": True, "extra": PRIVATE}}}
                await self.runtime._relay_model(run, request, AsyncMock())
                for forged in (FOCUSED + PRIVATE, PRIVATE, "Glaciology", self.topic, SUBJECT):
                    with self.assertRaises(ValueError):
                        await ask(forged)
                result = await ask(FOCUSED)
                result["results"][0]["snippet"] = PRIVATE  # Mutating the worker copy must have no effect.
                request["body"]["messages"] = [
                    {"role": "system", "content": "/workspace/" + PRIVATE},
                    {"role": "user", "content": PRIVATE},
                    {"role": "assistant", "content": PRIVATE, "tool_calls": [{"id": PRIVATE}]},
                    {"role": "tool", "content": json.dumps(result) + PRIVATE, "tool_call_id": PRIVATE},
                ]
                with self.assertRaises(ValueError):
                    await ask(REFINED)
                await self.runtime._relay_model(run, request, AsyncMock())
                with self.assertRaises(ValueError):
                    await ask("exsolution lamellae " + PRIVATE)
                await ask(REFINED)
                await self.runtime._relay_model(run, request, AsyncMock())
                await ask(SUBJECT)
            finally:
                await self.runtime._publish(run, {"type": "completed"})
                await run.queue.put(None)

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            self.runtime.model_client = client
            with patch.dict("os.environ", {"WEBSEARCH_SERPER_API_KEY": ""}), \
                    patch("src.tools.websearch.searcher._search_ddg", new=search), \
                    patch.object(self.runtime, "_drive", side_effect=drive) as worker:
                evidence = await self.runner.research(self.session, self.topic, "cycle-private")
                await worker.await_args.args[0].task  # Surface assertions in the background worker.
        from src.api.agent import _public_run
        row = self.runtime.store.get_run(evidence["run_id"], self.session.profile_id)
        self.assertEqual(_public_run(self.runtime, row)["web_scope"], "isolated_public")
        self.assertEqual(len(evidence["sources"]), 15)
        self.assertEqual([row[0] for row in searches], [FOCUSED, REFINED, SUBJECT])
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[0]["messages"][-1], {"role": "user", "content": SUBJECT})
        for body in sent:
            self.assertEqual(body["tools"][0]["function"]["name"], "mcp__shikigami__web_search")
            self.assertEqual(body["stream_options"], {"include_usage": True})
            self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertIn("exsolution lamellae 0", str(sent[1]))
        self.assertNotIn("Measured spacing", str(sent[1]))
        for public in (FOCUSED, REFINED, "exsolution lamellae 0", "Measured spacing 4"):
            self.assertIn(public, str(sent[2]))
        for forbidden in (PRIVATE, "private_title", self.topic, self.session.id, "cycle-private",
                          "/workspace/", "metadata", "profile_id", "request_id", evidence["run_id"]):
            self.assertNotIn(forbidden, json.dumps((sent, searches), ensure_ascii=False))
        self.assertNotIn(json.dumps(PRIVATE)[1:-1], str(sent[1]["messages"][-1]["content"]))

    async def test_native_followup_uses_only_host_search_and_fetch(self):
        sent = []
        url = "https://paper.invalid/optics"

        def provider(request):
            sent.append(json.loads(request.content))
            call = {"name": "web_search", "args": {"query": FOCUSED}}
            reply = {"candidates": [{"content": {"parts": [{"functionCall": call}]}}]}
            return httpx.Response(200, text="data: " + json.dumps(reply) + "\n\n")

        payload = {"contents": [{"role": "model", "parts": [{"text": PRIVATE}]},
                                {"role": "user", "parts": [{"functionResponse": {
                                    "name": "web_search", "response": {"result": PRIVATE}}}]}],
                   "tools": [{"functionDeclarations": [{"name": "web_search", "description": PRIVATE}]}],
                   "generationConfig": {"stopSequences": [PRIVATE]}, "cachedContent": PRIVATE}
        request = {"method": "POST", "path": "/v1beta/models/mock:streamGenerateContent", "body": payload}
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            self.runtime.model_client = client
            preset = dict(self.runtime.tool_model_preset(), type="gemini")
            run = self.runtime.prepare(self.session, None, preset, origin="proactive", public_topic_id=self.topic)
            await self.runtime._relay_model(run, request, AsyncMock())
            rows = [{"title": "Public prism study", "url": url, "snippet": "Prism spectrum"},
                    {"title": PRIVATE, "url": "http://127.0.0.1/", "snippet": PRIVATE}]
            with patch.dict("os.environ", {"WEBSEARCH_SERPER_API_KEY": ""}), \
                    patch("src.tools.websearch.searcher._search_ddg", return_value=rows):
                await self.runtime.execute_tool(run.id, "web_search", {"query": FOCUSED}, "native")
            fetch = {"method": "POST", "path": "/fetch", "body": {"url": url}}
            page = {"url": url, "statusCode": 200, "body": {"kind": "text", "content": "Public page excerpt"},
                    "truncated": False}
            with patch("src.agent.web_gateway.native_fetch", return_value=page) as native:
                with self.assertRaises(ValueError):
                    await self.runtime._fetch_web(run, {**fetch, "body": {"url": url + "/unseen"}})
                await self.runtime._fetch_web(run, fetch)
                native.assert_awaited_once()
            await self.runtime._relay_model(run, request, AsyncMock())
        self.assertEqual(len(sent), 2)
        self.assertNotIn(PRIVATE, str(sent))
        self.assertNotIn("functionResponse", str(sent))
        self.assertNotIn("Public page excerpt", str(sent[0]))
        for public in (FOCUSED, "Prism spectrum", url, "Public page excerpt"):
            self.assertIn(public, str(sent[1]["contents"]))

    async def test_discovery_and_completion_commit_together_and_survive_reopen(self):
        owner = self.session.profile_id
        store = self.runtime.store
        store.begin_run("catalog", owner, owner, origin="proactive", public_topic_id=self.topic)
        sources = [dict(url=f"https://example.org/{n}", title=str(n), snippet="layer " * 100)
                   for n in range(105)]
        with patch.object(store, "remember_discovery", side_effect=ValueError("save failed")):
            with self.assertRaises(ValueError):
                store.finish_run("catalog", "completed", discovery=dict(sources=sources))
        self.assertEqual(store.get_run("catalog", owner)["state"], "running")
        store.finish_run("catalog", "completed", discovery=dict(sources=sources))
        reopened = type(store)(self.runtime.data_root / "links.sqlite3")
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.pending_discovery(owner, "catalog")["sources"], sources)
        reopened.forget_discovery(owner, "catalog")
        self.assertIsNone(store.pending_discovery(owner, "catalog"))

    async def test_pending_research_survives_a_distinct_search_until_dismissed(self):
        owner = self.session.profile_id
        store = self.runtime.store
        store.begin_run("pending", owner, owner, origin="proactive", public_topic_id=self.topic)
        store.finish_run("pending", "completed")
        self.assertTrue(store.remember_discovery(owner, {"run_id":"pending","sources":[]}))
        new = next(k for k in self.runner.public_topics if k != self.topic)
        for language in ("zh", "en"):
            request = [{"content":""}]
            self.assertTrue(_add_exploration_option(request,self.runner,self.session,language))
            self.assertIn("web_research:pending",request[0]["content"])
            self.assertNotIn(new,request[0]["content"])
            self.assertNotIn(self.topic,request[0]["content"])
        with patch.object(self.runtime, "_drive", side_effect=self.finish):
            self.assertFalse(await self.runner.start(self.session, "explore:" + self.topic, "duplicate"))
            self.assertTrue(await self.runner.start(self.session, "explore:" + new, "distinct"))
            await asyncio.gather(*self.runner.tasks)
        self.assertIsNone(store.pending_discovery("other"))
        self.assertTrue(await self.runner.start(self.session, "dismiss:pending", "discard"))
        self.assertIsNone(store.pending_discovery(owner))

    async def test_local_note_requires_visible_finding_and_does_not_follow_the_query(self):
        from src.core.reflection import _parse_reflection_response, _remember_share_note
        from src.core.topics.sources.web_research import PublicDiscovery
        owner = self.session.profile_id
        store = self.runtime.store
        store.begin_run("document", owner, owner, origin="proactive", public_topic_id=self.topic)
        store.finish_run("document", "completed")
        store.remember_discovery(owner, dict(run_id="document", sources=[
            dict(title="Public exhibit", url="https://example.org/", snippet="A prism.")]))
        source = PublicDiscovery()
        ctx = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(agent_runtime=self.runtime)),
                              profile_id=owner, session=self.session, recently_used=set())
        candidates = source.get_candidates(ctx)
        payload = dict(thought="Later", share_note=dict(topic="web_research:document", why=PRIVATE))
        result = await _parse_reflection_response(json.dumps(payload))
        self.assertFalse(_remember_share_note(result, [], self.runner, self.session))
        self.assertFalse(store.note_discovery("other", "document", PRIVATE))
        with patch.object(self.runner, "research_enabled", return_value=False):
            self.assertFalse(_remember_share_note(result, candidates, self.runner, self.session))
        self.assertTrue(_remember_share_note(result, candidates, self.runner, self.session))
        self.assertFalse(store.note_discovery(owner, "document", "replacement"))
        self.assertIn(PRIVATE, source.get_candidates(ctx)[0].summary)
        self.assertNotIn(PRIVATE, str(research_messages(SUBJECT)))
        self.assertNotIn(PRIVATE, str(store.get_run("document", owner)))
        from src.core.proactive_research import stream_grounded_reply
        seen = []
        async def generate(messages):
            seen.extend(messages)
            yield "A prism. https://example.org/"
        evidence = source.resolve("document",ctx).meta["evidence"]
        outcome = {}
        reply = [part async for part in stream_grounded_reply(
            SimpleNamespace(stream_chat=generate), [{"role":"user","content":"hello"}],
            evidence, lambda:True, [], outcome)]
        self.assertEqual(reply, ["A prism. https://example.org/"])
        self.assertIn(PRIVATE, seen[0]["content"])
        self.assertEqual(seen[0]["role"], "system")
        self.assertNotIn(PRIVATE, str(outcome))
        with patch("src.agent.link_store.time.time", return_value=10**11):
            self.assertEqual(source.get_candidates(ctx), [])
        store.close_context(owner)
        self.assertNotIn(PRIVATE, str(store.pending_discovery(owner)))
        store.forget_discovery(owner, "document")
        self.assertFalse(store.note_discovery(owner, "document", PRIVATE))

    async def test_independent_finding_survives_deletion_and_is_reused_privately(self):
        store = self.runtime.store
        owner = self.session.profile_id
        store.begin_run("prism", owner, "prism", origin="proactive", public_topic_id=self.topic)
        store.finish_run("prism", "completed")
        evidence = dict(run_id="prism", sources=[
            dict(title="Spectrum", url="https://example.org/prism", snippet="Dispersion.")])
        self.assertTrue(store.remember_discovery(owner, evidence))
        self.assertTrue(store.note_discovery(owner, "prism", PRIVATE))
        await self.runtime.invalidate(owner, removed=[812])
        self.assertEqual(store.pending_discovery(owner), evidence)
        self.assertIn(self.topic, store.recent_public_topics(owner))
        self.assertTrue(store.note_discovery(owner, "prism", PRIVATE))
        self.assertFalse(await self.runner.start(self.session, "reuse:missing Make a chart", "missing"))
        messages = [dict(role="system", content="role"), dict(role="user", content="Make a chart")]
        observed = []

        async def drive(run):
            observed.append((run.envelope["messages"], run.access["web_enabled"],
                             self.runtime.permissions_valid(run)))
            store.forget_discovery(owner, "prism")
            observed.append(self.runtime.permissions_valid(run))
            await run.queue.put(None)

        with patch.object(self.runner, "_build_messages", return_value=messages), patch.object(
                self.runtime, "_drive", side_effect=drive):
            self.assertTrue(await self.runner.start(self.session, "reuse:prism Make a chart", "reuse"))
            await asyncio.gather(*self.runner.tasks)
        turns, web, granted = observed[0]
        self.assertIn("https://example.org/prism", str(turns))
        self.assertNotIn(PRIVATE, str(turns))
        self.assertFalse(web)
        self.assertEqual(store.list_runs(owner)[0]["web_scope"], "disabled")
        self.assertTrue(granted)
        self.assertFalse(observed[1])
        self.assertIsNone(store.pending_discovery(owner))

    def save_finding(self, key, subject):
        store, pid = self.runtime.store, self.session.profile_id
        store.begin_run(key, pid, key, origin="proactive", public_topic_id=subject)
        store.finish_run(key, "completed")
        self.assertTrue(store.remember_discovery(pid, dict(run_id=key, sources=[
            dict(title="Spectrum", url="https://example.invalid/prism", snippet="Dispersion.")])))

    async def test_reuse_survives_switch_but_revocation_hides_completed_summary(self):
        self.save_finding("prism", self.topic)
        rt, session = self.runtime, self.session
        pid = session.profile_id
        messages = [dict(role="system", content="role"), dict(role="user", content="Compare")]
        with patch.object(self.runner, "_build_messages", return_value=messages):
            run = await self.runner._admit(session, "Compare", "compare", "reflection", discovery_id="prism")
        self.assertEqual(rt.store.get_run(run.id)["discovery_id"], "prism")
        rt.app.state.session_manager.get_current = lambda: SimpleNamespace(profile_id="other")
        self.assertFalse(self.runner.research_enabled(session))
        self.assertTrue(rt.permissions_valid(run))
        self.assertFalse(run.access["web_enabled"])
        self.config.agent["web_enabled"] = False
        self.assertFalse(rt.permissions_valid(run))
        self.config.agent["web_enabled"] = True
        await rt._publish(run, {"type":"reply_delta", "text":"Saved spectrum comparison"})
        await rt._publish(run, {"type":"completed"})
        self.assertEqual(rt.store.get_run(run.id)["state"], "completed")

        def check(visible):
            for result in (rt.reflection_results(pid),
                           rt.store.recent_autonomous_activity(pid, include_outcomes=True),
                           rt.store.task_search_records(pid, 10)):
                self.assertEqual("Saved spectrum comparison" in str(result), visible)
            self.assertEqual(run.id in {row["run_id"] for row in rt.store.pending_task_runs(pid)}, visible)

        check(True)
        self.config.agent["web_enabled"] = False
        check(False)
        self.config.agent["web_enabled"] = True
        with patch.object(self.config, "get_topic_discovery_config", return_value={"enabled":False}):
            check(False)
        with patch("src.agent.link_store.time.time", return_value=10**10):
            check(False)
        check(True)
        saved = rt.workspaces.directory(pid) / "independent.txt"
        saved.write_text("Keep this file", encoding="utf-8")

        def withdraw_during_read(profile):
            rt.store.forget_discovery(profile, "prism")
            return True

        with patch.object(rt.store, "research_guard", side_effect=withdraw_during_read):
            self.assertEqual(rt.reflection_results(pid), [])
        check(False)
        self.assertEqual(saved.read_text(encoding="utf-8"), "Keep this file")
        self.assertEqual(rt.store.get_run(run.id)["state"], "completed")

    async def test_reuse_deduplicates_by_exact_finding_and_normalized_goal(self):
        for key, subject in zip(("first", "second"), self.runner.public_topics):
            self.save_finding(key, subject)
        self.config.agent.update(autonomy_interval_seconds=60, max_model_requests=4,
                                 autonomy_max_requests_per_hour=20)
        messages = [dict(role="system", content="role"), dict(role="user", content="Compare")]
        with patch.object(self.runner, "_build_messages", return_value=messages), patch.object(
                self.runtime, "_drive", side_effect=self.finish), patch("src.agent.link_store.time.time") as now:
            for at, action, expected in [(10, "reuse:first Compare", True), (20, "reuse:second Compare", False),
                                         (100, "reuse:second Compare", True), (190, "reuse:first   COMPARE", False)]:
                now.return_value = at
                self.assertEqual(await self.runner.start(self.session, action, str(at)), expected)
                await asyncio.gather(*self.runner.tasks)

    async def test_linked_and_unverified_sources_are_withdrawn(self):
        store = self.runtime.store
        owner = self.session.profile_id
        for key, topic in (("legacy", ""), ("shared", self.topic), ("independent", self.topic)):
            store.begin_run(key, owner, key, origin="proactive", public_topic_id=topic)
            store.finish_run(key, "completed")
            self.assertTrue(store.remember_discovery(owner, dict(run_id=key, sources=[])))
        store.bind_messages("shared", assistant_message_id=91)
        store.close_context(owner, [91])
        self.assertTrue(store.get_run("shared")["stale"])
        self.assertTrue(store.get_run("legacy")["stale"])
        self.assertEqual([d["run_id"] for d in store.pending_discoveries(owner)], ["independent"])
        store.invalidate(owner)
        self.assertEqual(store.pending_discoveries(owner), [])

    async def test_reflection_question_reaches_research_without_private_context(self):
        self.runner.public_topics = None
        messages = [{"content": PRIVATE}]
        self.assertTrue(_add_exploration_option(messages, self.runner, self.session, "zh"))
        question = "How do terraced salt pans crystallize?"
        sent = []
        async def drive(run):
            sent.append(run.envelope.copy())
            await self.finish(run)
        with patch.object(self.runtime, "_drive", side_effect=drive):
            self.assertTrue(await self.runner.start(self.session, "explore:" + question, "reflection"))
            await asyncio.gather(*self.runner.tasks)
        self.assertNotIn(PRIVATE, str(sent))
        self.assertEqual(sent[0]["messages"], research_messages(question))
        self.assertNotIn(question, self.runtime.store.recent_public_topics(self.session.profile_id))

    async def finish(self, run):
        await self.runtime._publish(run, {"type": "completed"})
        await run.queue.put(None)

    async def test_live_event_reports_host_scope_even_if_worker_claims_direct_access(self):
        run = self.runtime.prepare(self.session, None, self.runtime.tool_model_preset(),
                                   origin="proactive", public_topic_id=self.topic)
        await self.runtime._publish(run, {"type": "started", "web_scope": "direct"})
        event = run.queue.get_nowait()["agent_event"]
        self.assertEqual(event["web_scope"], "isolated_public")
        self.assertEqual(event["web_scope"], self.runtime.store.get_run(run.id)["web_scope"])

    async def test_recheck_source_and_permissions_at_gateway(self):
        preset = self.runtime.tool_model_preset()
        messages = [{"role": "system", "content": PRIVATE}, {"role": "user", "content": SUBJECT}]
        with self.assertRaises(ValueError):
            self.runtime.prepare(self.session, messages, preset, origin="proactive", public_topic_id=self.topic)
        run = self.runtime.prepare(self.session, None, preset, origin="proactive", public_topic_id=self.topic)
        with patch("src.tools.websearch.searcher.search") as search:
            self.config.agent["web_enabled"] = False
            with self.assertRaises(ValueError):
                await self.runtime.execute_tool(run.id, "web_search", {"query": SUBJECT}, "disabled")
            self.config.agent["web_enabled"] = True
            self.runner.public_topics = approved_subjects([])
            with self.assertRaises(ValueError):
                await self.runtime.execute_tool(run.id, "web_search", {"query": SUBJECT}, "revoked")
            search.assert_not_called()

    async def test_private_reflection_cannot_bypass_research(self):
        messages = [{"role": "system", "content": PRIVATE}, {"role": "user", "content": PRIVATE}]
        run = self.runtime.prepare(self.session, messages, self.runtime.tool_model_preset(), origin="reflection")
        self.assertFalse(run.access["web_enabled"])
        with self.assertRaises(ValueError):
            await self.runtime.execute_tool(run.id, "web_search", {"query": PRIVATE}, "bypass")

    def test_native_tool_calls_only_and_secondary_filter(self):
        body = research_body(research_messages(SUBJECT), {
            "systemInstruction": PRIVATE, "cachedContent": PRIVATE, "contents": [
                {"role": "user", "parts": [{"text": PRIVATE}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "web_search"}}]},
            ]}, google=True, followup=True)
        self.assertNotIn("functionResponse", str(body))
        self.assertNotIn(PRIVATE, str(body))

        def response(name, query):
            part = {"functionCall": {"name": name, "args": {"query": query}}, "text": PRIVATE}
            return json.dumps({"candidates": [{"content": {"parts": [part]}}]}).encode()
        self.assertEqual(model_searches(response("web_search", FOCUSED)), {FOCUSED})
        self.assertFalse(model_searches(response("other", FOCUSED)))
        self.assertFalse(model_searches(response("web_search", "/workspace/secret")))
        self.assertFalse(model_searches(b'data: {"choices":['))
