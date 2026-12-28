"""Explicit switch and stale-tab barriers with a real registry and session."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
import httpx
from src.api import memory, trial
from src.config.app_config import AppConfig
from src.core.session import Session
from src.memory.engine import EngineRegistry


class Trial(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home=Path(self.enterContext(TemporaryDirectory()))
        root=self.home/'profiles'/'demo'
        self.s=Session('demo','demo','Demo',str(root))
        self.addCleanup(self.s.shutdown)
        self.s.conversation_store.append("user","An earlier message.")
        self.reg=EngineRegistry(root,"demo")
        self.app=app=FastAPI()
        app.include_router(memory.router)
        app.include_router(trial.router)
        app.state.config=AppConfig(memory={"enabled":True,"vector_enabled":False})
        app.state.session_manager=NS(get_by_id=lambda pid:self.s if pid=='demo' else None)
        app.state.memory_managers={}
        app.state.memory_snapshot_root=self.home/'points'
        app.state.memory_snapshot_key=b'X'*32
        self.enterContext(patch("src.config.profile_loader.ProfileLoader.load",
                          return_value={"profile_id":"demo","display_name":"Fixture"}))
        self.http=await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url="http://test"))
        self.base="/memory/demo/v3/"
        self.token=(await self.http.get("/memory/demo/version")).headers["X-Memory-Version"]
        self.point=None
        self.revision='source-1'
        def create(*args):
            self.point=dict(point_id='point',signature='signed',verified=False)
            return self.point
        def verify(*args):
            self.point.update(verified=True,verified_at=1)
            return self.point
        from contextlib import nullcontext
        self.snapshot=NS(create=create,rehearse=verify,latest=lambda *a:self.point,
                         guard=lambda *a:nullcontext())
        self.importer=NS(preview=lambda *a:dict(digest=self.revision,counts={},blockers=[],ready=True),
                         stage=lambda *a:dict(digest=self.revision,ready=True,blockers=[]))
        if not getattr(self, "real", False):
            self.enterContext(patch.object(trial,"modules",return_value=(self.snapshot,self.importer,NS(capture=lambda *a:{}))))

    async def op(self,path,code=200,**body):
        if path!='migration/preview':
            body.setdefault("request_id",uuid4().hex)
        r=await self.http.post(self.base+path,json=body,headers={"X-Memory-Version":self.token})
        self.assertEqual(r.status_code,code,r.text)
        return r.json()

    async def test_preview_never_enrolls_and_signature_binds_source(self):
        info=await self.op("migration/preview",mode="migrate")
        self.assertFalse(info["can_apply"])
        self.assertFalse(self.reg.path.exists())
        original=self.token
        create=await self.op("recovery-points/create")
        self.assertTrue(create["switched"])
        await self.op("migration/preview",409,mode="migrate")
        self.token=create["version_key"]
        self.assertFalse((await self.op("migration/preview",mode="migrate"))["can_apply"])
        await self.op("recovery-points/verify",point_id="point")
        info=await self.op("migration/preview",mode="migrate")
        self.assertTrue(info["can_apply"])
        await self.op("migration/apply",409,signature=info["signature"],confirm=True,
                      legacy_vector_authoritative=True)
        self.assertNotEqual(self.reg.inspect().engine,"v3")
        self.revision='source-2'
        await self.op("migration/apply",409,signature=info["signature"],confirm=True)
        self.assertNotEqual(self.reg.inspect().engine,"v3")
        info=await self.op("migration/preview",mode="migrate")
        result=await self.op("migration/apply",signature=info["signature"],confirm=True)
        self.assertTrue(result["switched"])
        self.assertEqual(self.reg.inspect().engine,"v3")
        self.assertEqual(self.s.conversation_store.count_all(),1)
        await self.op("migration/apply",409,signature=info["signature"],confirm=True)
        self.token=original
        await self.op("migration/preview",409,mode="migrate")

    async def test_active_job_refuses_switch_before_binding(self):
        self.app.state.memory_api_active={"demo":1}
        await self.op("recovery-points/create",409)
        self.assertFalse(self.reg.path.exists())

    async def test_other_persona_queue_does_not_block_preview(self):
        import asyncio
        async def auto_extract(self, started, done):
            started.set()
            await done.wait()
        for pid,code in (("another",200),("demo",409)):
            started,done=asyncio.Event(),asyncio.Event()
            task=asyncio.create_task(auto_extract(NS(_profile_id=pid),started,done))
            self.app.state.memory_v3_tasks={("another",1,"daily"):task}
            await started.wait()
            try:
                await self.op("migration/preview",code,mode="migrate")
            finally:
                done.set()
                await task


class RoundTrip(IsolatedAsyncioTestCase):
    real=True
    op=Trial.op

    async def asyncSetUp(self):
        from src.agent.runtime import AgentRuntime
        from src.memory.v3.commitments import Commitments
        from src.memory.long_term_store import LongTermFact
        await Trial.asyncSetUp(self)
        self.enterContext(patch("src.utils.paths.get_project_root",return_value=str(self.home)))
        (self.home/"config").mkdir()
        (self.home/"config"/"app.yaml").write_text("memory: {enabled: true, vector_enabled: false}")
        self.card=self.home/"profiles/demo.json"
        self.card.write_text(json.dumps(dict(profile_id="demo",base_prompt="A visitor.")))
        state=self.app.state
        rt=state.agent_runtime=AgentRuntime(self.app,root=self.home,profile_loader=lambda _: {})
        self.addAsyncCleanup(rt.close)
        self.addCleanup(lambda: [m.shutdown() for m in state.memory_managers.values()])
        state.memory_commitments=Commitments(rt.data_root,rt.workspaces)
        self.facts=Path(self.s.storage_root)/"long_term_facts.json"
        self.facts.write_text(json.dumps(dict(facts=[LongTermFact("Copper ink",id="ink").to_dict()],
                                            source_cursors={"single":1})))
        self.initial=self.facts.read_bytes()

    async def test_upgrade_quote_unknown_and_changed_preset(self):
        cfg = self.app.state.config
        cfg.memory.update(extraction_llm_preset="sample")
        cfg.llm_presets["sample"] = dict(type="openai_compat", model="sample",
                                        base_url="https://sample.invalid/v1", api_key="placeholder")
        preview = await self.op("migration/preview", mode="migrate")
        plan = preview["upgrade"]
        self.assertEqual(plan["pages"], 1)
        self.assertIsNone(plan["topic_cost"])
        self.assertNotIn("placeholder", json.dumps(preview))
        cfg.llm_presets["sample"]["model"] = "changed"
        await self.op("migration/upgrade", code=409, confirm=True, review=plan["review"])
        self.assertFalse(self.reg.inspect().profile_instance)

    async def test_upgrade_review_binds_same_length_prompt_change(self):
        cfg = self.app.state.config
        cfg.memory.update(extraction_llm_preset="sample")
        cfg.llm_presets["sample"] = dict(type="openai_compat", model="sample",
                                        base_url="https://sample.invalid/v1", api_key="placeholder")
        rules = {"organize":"Sort by label."}
        profile = dict(profile_id="demo", memory_config=dict(v3_prompts=rules))
        with patch("src.config.profile_loader.ProfileLoader.load", return_value=profile):
            preview = await self.op("migration/preview", mode="migrate")
            rules["organize"] = "Sort by color."
            await self.op("migration/upgrade", code=409, confirm=True, review=preview["upgrade"]["review"])
        self.assertFalse(self.reg.inspect().profile_instance)

    async def test_upgrade_checks_review_and_rehearses(self):
        plan = await self.op("migration/preview", mode="migrate")
        self.assertEqual(plan["counts"]["facts"], 1)
        self.assertFalse(plan["upgrade"]["vectors"])
        self.assertFalse(self.reg.inspect().profile_instance)
        await self.op("migration/upgrade", code=409, confirm=True, review="stale")
        self.assertFalse(self.reg.inspect().profile_instance)
        done = await self.op("migration/upgrade", confirm=True, review=plan["upgrade"]["review"])
        self.assertTrue(done["restore_point"]["verified"])
        self.assertEqual(done["version"]["engine"], "v3")
        await self.op("migration/upgrade", code=409, confirm=True, review=plan["upgrade"]["review"])
        self.assertEqual(self.initial, self.facts.read_bytes())

    async def test_first_upgrade_uses_existing_completed_turns_in_preview(self):
        from src.memory.v3.turns import TurnLedger
        chat = self.s.conversation_store
        turns = TurnLedger(chat)
        turn = turns.accept("single", [turns.instance], None, {"message": "Skylight"})
        chat.append("user", "Skylight", turn=turn)
        chat.append("assistant", "Noted", turn=turn, speaker="demo", final_status="completed")
        plan = await self.op("migration/preview", mode="migrate")
        self.assertFalse(self.reg.inspect().profile_instance)
        result = await self.op("migration/upgrade", confirm=True, review=plan["upgrade"]["review"])
        self.assertTrue(result["restore_point"]["verified"])
        self.assertEqual(result["version"]["profile_instance"], turns.instance)
        manager = self.app.state.memory_managers["demo"]
        with manager.facts._connection(write=False) as db:
            row = db.execute("SELECT committed,sealed FROM v3_frontiers WHERE source='single'").fetchone()
            self.assertEqual(tuple(row), (1, 1))

    async def test_upgrade_preserves_open_legacy_index(self):
        from src.memory.vector_store import VectorMemoryStore
        from unittest.mock import Mock
        self.reg.ensure()
        self.token = (await self.http.get("/memory/demo/version")).headers["X-Memory-Version"]
        manager = memory.get_or_create_manager_for_session(self.app, self.s)
        client = Mock()
        with patch.object(VectorMemoryStore, "_init"):
            store = VectorMemoryStore(self.s.storage_root, {})
        store._client = client
        manager.vectors = store
        plan = await self.op("migration/preview", mode="migrate")
        client.close.assert_not_called()
        from src.memory.v3 import snapshot
        create = snapshot.create
        def capture(*args):
            client.close.assert_called_once()
            return create(*args)
        with patch.object(snapshot, "create", side_effect=capture):
            result = await self.op("migration/upgrade", confirm=True, review=plan["upgrade"]["review"])
        self.assertTrue(result["restore_point"]["verified"])
        client.delete_collection.assert_not_called()
        client.reset.assert_not_called()
        client.close.assert_called_once()

    async def test_missing_loaded_facts_cannot_be_upgraded_as_an_empty_library(self):
        manager = memory.get_or_create_manager_for_session(self.app, self.s)
        self.assertEqual(manager.facts.count(), 1)
        self.facts.unlink()
        self.assertEqual(manager.facts.count(), 0)
        plan = await self.op("migration/preview", mode="migrate")
        await self.op("migration/upgrade", code=409, confirm=True, review=plan["upgrade"]["review"])
        self.assertEqual(self.reg.inspect().engine, "classic")
        self.assertFalse(self.reg.inspect().profile_instance)

    async def test_loaded_sources_stay_required_when_creating_a_recovery_point(self):
        self.reg.ensure()
        self.token = (await self.http.get("/memory/demo/version")).headers["X-Memory-Version"]
        manager = memory.get_or_create_manager_for_session(self.app, self.s)
        manager.day_store.add_summary("2025-03-04", "Tile samples arrived.")
        self.assertEqual(manager.day_store.count(), 1)
        for path in (self.facts, self.facts.parent / "day_summaries.json"):
            original = path.read_bytes()
            path.unlink()
            # Opening memory settings refreshes both caches before the action.
            manager.facts.count()
            manager.day_store.count()
            await self.op("recovery-points/create", code=409)
            self.assertIs(self.app.state.memory_managers["demo"], manager)
            path.write_bytes(original)
        result = await self.op("recovery-points/create")
        self.assertTrue(result["restore_point"]["id"])

    async def test_file_in_use_during_snapshot_is_not_a_version_conflict(self):
        from src.memory.v3 import snapshot
        self.reg.ensure()
        self.token = (await self.http.get("/memory/demo/version")).headers["X-Memory-Version"]
        plan = await self.op("migration/preview", mode="migrate")
        busy = PermissionError("private file path")
        busy.winerror = 32
        with patch.object(snapshot, "_scan", side_effect=busy):
            error = await self.op("migration/upgrade", code=423, confirm=True, review=plan["upgrade"]["review"])
        self.assertNotIn("private file path", str(error))
        self.assertEqual(self.reg.inspect().engine, "classic")
        self.assertEqual(self.facts.read_bytes(), self.initial)
        result = await self.op("migration/upgrade", confirm=True, review=plan["upgrade"]["review"])
        self.assertTrue(result["restore_point"]["verified"])

    async def test_upgrade_drill_failure_stays_legacy_and_can_retry(self):
        from src.memory.v3 import snapshot
        plan = await self.op("migration/preview", mode="migrate")
        with patch.object(snapshot, "rehearse", side_effect=ValueError("failed drill")):
            await self.op("migration/upgrade", code=409, confirm=True, review=plan["upgrade"]["review"])
        self.assertNotEqual(self.reg.inspect().engine, "v3")
        self.token = (await self.http.get("/memory/demo/version")).headers["X-Memory-Version"]
        plan = await self.op("migration/preview", mode="migrate")
        result = await self.op("migration/upgrade", confirm=True, review=plan["upgrade"]["review"])
        self.assertEqual(result["version"]["engine"], "v3")

    async def test_upgrade_browser_real_routes(self):
        await self.browser_upgrade(1)

    async def test_upgrade_pauses_then_resumes_in_advanced(self):
        await self.browser_upgrade(41)

    async def test_fence_persona_after_switch(self):
        await self.browser_upgrade(1, change="persona")

    async def test_fence_introduction_after_switch(self):
        await self.browser_upgrade(1, change="introduction")

    async def test_fence_introduction_at_send_guard(self):
        await self.browser_upgrade(1, change="send")

    async def test_fence_new_fact_after_switch(self):
        await self.browser_upgrade(1, change="upgrade")

    async def test_fence_changed_fact_after_organization(self):
        await self.browser_upgrade(1, change="organize")

    async def test_fence_vector_limit_and_resume(self):
        await self.browser_upgrade(65)

    async def test_fence_rollback_no_legacy_probe(self):
        with patch("src.memory.memory_manager.VectorMemoryStore") as provider:
            await self.flip("migrate")
            self.app.state.config.memory["vector_enabled"] = True
            old = await self.flip("rollback")
            provider.assert_not_called()
            self.assertIsNotNone(old.vectors)
            provider.assert_called_once()

    async def browser_upgrade(self, count, change=None):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("requires local Playwright")
        import os
        from test_v3_trialui import HTML, STATIC, HEADER
        from src.api import memory_v3
        from src.memory.v3 import host
        from src.memory.v3.budget import Rates

        pw = await self.enterAsyncContext(async_playwright())
        if not Path(pw.chromium.executable_path).exists():
            self.skipTest("requires local Chromium")
        browser = await pw.chromium.launch()
        self.addAsyncCleanup(browser.close)
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network blocked")))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("DNS blocked")))
        self.enterContext(patch("src.memory.memory_manager.VectorMemoryStore",
                                side_effect=AssertionError("legacy embedding probe")))
        profile = dict(profile_id="demo", display_name="Fixture", base_prompt="Sort samples. {{persona}}",
                       user_persona={"introduction":"Sample catalog."})
        if change in ("persona", "introduction", "send"):
            self.enterContext(patch("src.config.profile_loader.ProfileLoader.load", return_value=profile))
        from src.api import v3_history
        self.app.include_router(v3_history.router)
        self.app.include_router(memory_v3.router)
        cfg = self.app.state.config
        if count > 1:
            from src.memory.long_term_store import LongTermFact
            rows = [LongTermFact(f"Pigment {i}", id=f"sample{i}").to_dict() for i in range(count)]
            self.facts.write_text(json.dumps(dict(facts=rows, source_cursors={"single":1})))
            self.initial = self.facts.read_bytes()
        cfg.memory.update(v3_max_requests=1, extraction_llm_preset="fixture", vector_enabled=True,
                          embedding=dict(provider="gemini", gemini_model="gemini-embedding-001"))
        cfg.llm_presets["fixture"] = dict(type="openai_compat", model="fixture",
                                         base_url="https://fixture.invalid/v1", api_key="sample")
        if count == 1:
            cfg.llm_presets["fixture"]["max_tokens"] = 9000
        def quote(**kwargs):
            if change == "send" and self.reg.inspect().engine == "v3":
                profile["user_persona"]["introduction"] = "New notes during reservation."
            return Rates(2, 3), 32000

        self.app.state.memory_rate_policy = quote
        self.enterContext(patch.dict(os.environ, {"GEMINI_API_KEY":"sample", "EMBEDDING_API_KEY":""}))
        sent, calls, errors = [], [], []

        def reply(req):
            body = json.loads(req.content)
            if "input" in body:
                sent.append("index")
                return httpx.Response(200, json={"data":[dict(index=i, embedding=[3.,4.])
                                                         for i in range(len(body["input"]))]})
            sent.append("topics")
            ids = [row["id"] for row in json.loads(body["messages"][-1]["content"])["facts"]]
            answer = dict(items=[dict(id=i, primary="Pigment", related=[]) for i in ids],
                          summaries=[dict(topic="Pigment", members=ids, summary="Pigment samples")])
            return httpx.Response(200, json={"id":req.headers["x-attempt-id"], "model":"fixture",
                "choices":[{"message":{"content":json.dumps(answer)}}],
                "usage":{"prompt_tokens":30, "completion_tokens":10, "total_tokens":40}})

        self.enterContext(patch("httpx.HTTPTransport", return_value=httpx.MockTransport(reply)))

        async def serve(route):
            req = route.request
            path = req.url.split(".invalid/")[-1].split("#")[0]
            if not path:
                return await route.fulfill(content_type="text/html", body=HTML.replace("'p'", "'demo'"))
            if path in ("libs/vue.global.prod.js","js/settings.js","js/memory-v3.js","js/memory-history.js","js/memory-entries.js","js/memory-journal.js","css/memory-v3.css"):
                return await route.fulfill(path=STATIC / path)
            if not path.startswith("memory/demo/"):
                return await route.abort()
            headers = {k:v for k,v in req.headers.items() if k in (HEADER.lower(),"content-type")}
            try:
                resp = await self.http.request(req.method, "/"+path, headers=headers, content=req.post_data)
            except Exception as exc:
                errors.append(str(exc))
                return await route.abort()
            if path.endswith("/organize") and resp.is_success and not change and count == 1:
                replay = await self.http.request(req.method, "/"+path, headers=headers, content=req.post_data)
                if replay.status_code != resp.status_code or replay.json() != resp.json():
                    errors.append("Organization receipt did not replay")
            if path.endswith("/upgrade") and resp.is_success:
                if change == "persona":
                    profile["base_prompt"] = "New lab instructions."
                if change == "introduction":
                    profile["user_persona"]["introduction"] = "Added catalog notes."
            if change in ("upgrade","organize") and path.endswith("/"+change) and resp.is_success:
                from src.memory.v3.store import save_facts, load_facts
                from src.memory.long_term_store import LongTermFact
                with self.app.state.memory_managers["demo"].facts.transaction() as db:
                    facts = load_facts(db)
                    if change == "upgrade":
                        facts.append(LongTermFact("Late sample", id="late"))
                    else:
                        facts[0].content = "Revised sample"
                    save_facts(db, facts)
            calls.append((path,resp.status_code,resp.json().get("status")))
            await route.fulfill(status=resp.status_code, headers=dict(resp.headers), body=resp.content)

        page = await browser.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))
        await page.route("**/*", serve)
        await page.goto("https://trial.invalid/#en")
        await page.locator('[data-v3-action="upgrade"]').wait_for(timeout=5000)
        plan = await page.evaluate("host.$refs.memoryCenter.migration.data.upgrade")
        self.assertTrue(plan["organize"] and plan["remote"], plan)
        self.assertEqual((plan["pages"],plan["batches"]), ((count+39)//40,(count+63)//64))
        if count == 1:
            self.assertGreater(plan["topic_cost"], 0)
        else:
            self.assertIsNone(plan["topic_cost"])
        self.assertNotIn("Sample catalog.", json.dumps(plan))
        self.assertNotIn("Sort samples.", json.dumps(plan))
        self.assertGreater(plan["vector_cost"], 0)
        self.assertEqual(sent, [])
        self.assertEqual(await page.locator("input:checked").count(), 0)
        for option in (("index",) if count == 65 else ("organize","index")):
            await page.locator(f'[data-v3-option="{option}"]').check(timeout=3000)
        await page.locator('[data-v3-action="upgrade"]').click()
        await page.wait_for_function("!!window.lastToast", timeout=10000)
        message = await page.evaluate("window.lastToast")
        if change:
            self.assertFalse(errors)
            self.assertEqual(sent, ["topics"] if change=="organize" else [], (calls, message))
            self.assertIn(409, [status for _,status,_ in calls])
            self.assertNotIn("Selected steps completed", message)
            return
        if count == 65:
            self.assertIn("request limit", message, (calls, errors, message))
            self.assertEqual(sent, ["index"])
            page.set_default_timeout(5000)
            await page.wait_for_function("host.$refs.memoryCenter.result?.vector_pending===1")
            self.assertNotIn("Check your budget", await page.locator("body").inner_text())
            for action in ("repair", "confirm-repair"):
                await page.locator(f'[data-v3-action="{action}"]').click()
            await page.wait_for_function("host.$refs.memoryCenter.result?.vector_status==='ready'")
            self.assertEqual(sent, ["index","index"])
            return
        if count == 1:
            self.assertIn("Selected steps completed", message, (calls, errors, sent, message))
            self.assertEqual(sent, ["topics","index"])
        else:
            self.assertIn("request limit", message, (calls, errors, sent, message))
            self.assertEqual(sent, ["topics"])
            page.set_default_timeout(4000)
            for action in ("organize", "confirm-organize", "repair", "confirm-repair"):
                await page.locator(f'[data-v3-action="{action}"]').click()
            await page.wait_for_function("host.$refs.memoryCenter.result?.vector_status==='ready'")
            self.assertEqual(sent, ["topics","topics","index"])
        await page.wait_for_function("host.$refs.memoryCenter.result?.overview?.organization?.pending===0")
        self.assertEqual(await page.locator('[data-v3-action="organize"]').count(), 0)
        self.assertFalse(errors)
        manager = self.app.state.memory_managers["demo"]
        self.assertEqual(len(host._ledger(manager).rows(profile_id="demo")), len(sent))
        self.assertEqual(self.facts.read_bytes(), self.initial)

    async def flip(self,mode):
        preview=await self.op("migration/preview",mode=mode)
        result=await self.op("recovery-points/create")
        if result.get("switched"):
            self.token=result["version_key"]
        point=result["restore_point"]["id"]
        checked=await self.op("recovery-points/verify",point_id=point)
        self.assertTrue(checked["restore_point"]["verified"])
        preview=await self.op("migration/preview",mode=mode)
        self.assertTrue(preview["can_apply"],preview)
        switched=await self.op("migration/"+("apply" if mode=="migrate" else "rollback"),
                               signature=preview["signature"],confirm=True)
        self.assertTrue(switched["switched"])
        self.token=switched["version_key"]
        self.assertEqual(self.facts.read_bytes(),self.initial)
        return self.app.state.memory_managers["demo"]

    async def test_failed_return_can_be_retried_with_a_new_epoch(self):
        m=await self.flip("migrate")
        original=m.engine_version
        real=trial.get_or_create_manager_for_session
        def start(app, session):
            if self.reg.inspect().engine=="classic":
                raise ValueError("injected startup failure")
            return real(app,session)
        with patch.object(trial,"get_or_create_manager_for_session",start):
            with self.assertRaisesRegex(AssertionError,"409"):
                await self.flip("rollback")
        self.assertGreater(self.reg.inspect().epoch,original.epoch)
        self.token=(await self.http.get("/memory/demo/version")).headers["X-Memory-Version"]
        self.assertEqual(self.reg.generation_epoch(self.reg.inspect()),original.epoch)
        again=await self.flip("rollback")
        self.assertEqual(again.engine_version.engine,"classic")

    async def test_trial_commitments_pause_on_return(self):
        m=await self.flip("migrate")
        service=self.app.state.memory_commitments
        owner=("demo",m.engine_version.profile_instance)
        service.create(*owner,dict(title="Sample",topic="Color",instruction="Record colors",fields=["name"]))
        self.assertEqual(len(service.active(*owner)),1)
        await self.flip("rollback")
        self.assertFalse(service.active(*owner))
        self.assertEqual(service.list_tasks(*owner)[0]["status"],"paused")

    async def test_authenticated_archive_is_owner_only_and_revocation_hides_text(self):
        from src.api import memory_v3
        from src.memory.v3 import visibility
        from src.memory.source_guard import revoke
        from src.memory.long_term_store import LongTermFact
        self.app.include_router(memory_v3.router)
        old = json.loads(self.initial)
        for reason in ("legacy_forgotten", "low_value", "merged", "source_changed"):
            old["facts"].append(LongTermFact("Past "+reason, id="past_"+reason, source="auto",
                is_manual=False, archived=True, archive_reason=reason).to_dict())
        self.facts.write_text(json.dumps(old))
        self.initial = self.facts.read_bytes()
        m = await self.flip("migrate")
        headers={"X-Memory-Version":self.token}
        async def fetch(path):
            r = await self.http.get(self.base+path,headers=headers)
            self.assertEqual(r.status_code,200)
            return r.json()
        page = await fetch("facts")
        self.assertEqual(page["inventory"],dict(all=5,active=1,archived=4,expired=0))
        self.assertEqual(page["restricted"],1)
        archive = await fetch("facts?state=archived")
        self.assertEqual(len([r for r in archive["items"] if r.get("content")]),3)
        self.assertTrue(all(r["read_only"] for r in archive["items"]))
        self.assertNotIn("Past source_changed",json.dumps(page))
        self.assertEqual((await fetch("facts?q=source_changed"))["total"],0)
        self.assertEqual([f.id for f in visibility.authorized(m,active=True)],["ink"])
        revoke(self.s.storage_root)
        self.assertNotIn("Past ",json.dumps(await fetch("facts")))

    async def test_switching_back_selects_original_prompt_rules(self):
        cfg = self.app.state.config.memory
        cfg["task_prompts"] = {"extraction_prompt":"Classic capture", "day_summary_prompt":"Classic diary",
                               "review_prompt":"Classic review"}
        cfg["v3_prompts"] = {"daily_summary":"Global V3 diary"}
        profile = {"display_name":"Example","memory_config":{"v3_prompts":{"daily_summary":"Personal V3 diary"}}}
        current = await self.flip("migrate")
        text = current._memory_system_prompt("day_summary_prompt", profile, self.app)
        self.assertIn("Personal V3 diary", text)
        self.assertNotIn("Classic diary", text)
        original = await self.flip("rollback")
        for task, rule in cfg["task_prompts"].items():
            text = original._memory_system_prompt(task, profile, self.app)
            self.assertIn(rule, text)
            self.assertNotIn("V3 diary", text)

    async def test_legacy_to_trial_and_back_preserves_new_speech_and_original(self):
        m=await self.flip("migrate")
        self.assertEqual(self.reg.inspect().engine,"v3")
        self.assertIn("ink",[f.id for f in m.facts.get_all()])
        self.s.conversation_store.append("user","Second visit.")
        trial._reset(self.app,self.s)
        current=memory.get_or_create_manager_for_session(self.app,self.s)
        self.assertEqual(current.engine_version,self.reg.inspect())
        original=await self.flip("rollback")
        self.assertEqual(original.engine_version.engine,"classic")
        self.assertEqual(self.s.conversation_store.count_all(),2)
        self.assertIn("ink",[f.id for f in original.facts.get_all()])
