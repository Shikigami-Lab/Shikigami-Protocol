"""R11: two independent views of the real legacy router and a synthetic pointer."""
import asyncio
import json
from uuid import uuid4
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api import memory, memory_v3
from src.core.session import Session
from src.memory.extraction_batches import message_hash
from src.memory.long_term_store import LongTermFact
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import host, topics
from src.memory.v3.store import load_facts, save_facts
from src.memory.engine import EngineRegistry, StaleEngine
from src.memory.memory_manager import MemoryManager


HEADER = "X-Memory-Version"


class MemoryBarrierTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.registry = EngineRegistry(self.root, "sample")
        self.app = FastAPI()
        self.app.include_router(memory.router)
        session = SimpleNamespace(profile_id="sample", storage_root=str(self.root))
        self.app.state.session_manager = SimpleNamespace(
            get_by_id=lambda key: session if key == "sample" else None,
            list_sessions=lambda: [session],
        )
        self.enterContext(patch("src.memory.memory_manager.log_memory_startup"))
        self.enterContext(patch.object(memory, "log_fact_add"))
        self.enterContext(patch.object(memory, "log_fact_clear_all"))
        self.reload_manager()
        self.fact = self.manager.facts.add("Striped tile")
        self.url = "/facts/" + self.fact.id
        self.a, self.b = [await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://localhost/memory/sample/",
        )) for _ in range(2)]

    def reload_manager(self):
        self.manager = MemoryManager("sample", str(self.root))
        self.app.state.memory_managers = {"sample": self.manager}

    async def version(self, client):
        client.headers.pop(HEADER, None)
        response = await client.get("/version")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["version"], self.registry.inspect().token())
        self.assertEqual(response.headers["cache-control"], "no-store")
        client.headers[HEADER] = response.headers[HEADER]
        return response.headers[HEADER]

    async def revision(self, client):
        response = await client.get("/facts")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers[HEADER], client.headers[HEADER])
        return response.json()["facts"][0]["action_revision"]

    async def test_unmanaged_defaults_and_explicit_stale_token(self):
        self.assertEqual((await self.a.put(self.url, json={"pinned": True})).status_code, 200)
        response = await self.a.put(self.url, headers={HEADER: "stale"}, json={"pinned": False})
        self.assertEqual(response.status_code, 409)
        self.assertTrue(self.manager.facts.get_by_id(self.fact.id).pinned)
        await self.version(self.a)
        self.assertFalse(self.registry.path.exists())

    async def test_no_header_cannot_write_even_after_switch_back(self):
        initial = self.registry.ensure()
        trial = self.registry.activate(initial, "v3", "c" * 32)
        self.registry.activate(trial, initial.engine, initial.generation)
        self.reload_manager()
        for path, method in [(self.url, "PUT"), ("/facts", "POST"), ("/facts/all", "DELETE")]:
            with self.subTest(path=path):
                response = await self.a.request(method, path, json={"content": "New tile"})
                self.assertEqual(response.status_code, 409)
        self.assertEqual([f.content for f in self.manager.facts.get_all()], ["Striped tile"])

    async def test_read_only_bootstrap_without_manager_and_invalid_control(self):
        self.app.state.memory_managers.clear()
        initial = self.registry.ensure()
        self.registry.activate(initial, "v3", "5" * 32)
        with patch.object(memory, "_get_or_create_manager", side_effect=AssertionError("constructed")):
            key = await self.version(self.a)
            self.assertEqual((await self.a.get("/facts")).status_code, 409)
            self.assertEqual((await self.b.get("/version", headers=[
                (HEADER, key), (HEADER, key)])).status_code, 409)
            self.registry.path.write_bytes(b"invalid")
            self.assertEqual((await self.b.get("/version")).status_code, 409)
            self.assertEqual((await self.b.post("/facts", json={"content": "X"})).status_code, 409)

    async def test_pointer_changes_after_object_check_before_save(self):
        initial = self.registry.ensure()
        self.reload_manager()
        await self.version(self.a)
        revision = await self.revision(self.a)
        check = memory._require_current_fact_revision

        def switch_after_check(*args, **kwargs):
            result = check(*args, **kwargs)
            self.registry.activate(initial, "v3", "6" * 32)
            return result

        with patch.object(memory, "_require_current_fact_revision", switch_after_check):
            result = await self.a.put(self.url, json={"expected_revision": revision, "pinned": True})
        self.assertEqual(result.status_code, 409)
        self.assertFalse(self.manager.facts.get_by_id(self.fact.id).pinned)

    async def test_initialization_must_exclude_unversioned_requests(self):
        with memory.pause_memory_api(self.app, "sample"):
            result = await self.a.put(self.url, json={"pinned": True})
            self.assertEqual(result.status_code, 409)
            self.registry.ensure()
        self.assertFalse(self.manager.facts.get_by_id(self.fact.id).pinned)
        await self.version(self.a)

    async def test_lost_control_does_not_reopen_unversioned_writes(self):
        self.registry.ensure()
        self.reload_manager()
        await self.version(self.a)
        self.registry.path.unlink()
        self.app.state.memory_managers.clear()
        response = await self.b.put(self.url, json={"pinned": True})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(self.manager.facts.get_by_id(self.fact.id).pinned)

    async def test_cold_start_missing_control_blocks_unversioned_put(self):
        initial = self.registry.ensure()
        trial = self.registry.activate(initial, "v3", "7" * 32)
        self.registry.activate(trial, initial.engine, initial.generation)
        facts = self.root / "long_term_facts.json"
        before = facts.read_bytes()
        self.registry.path.unlink()

        cold = FastAPI()
        cold.include_router(memory.router)
        session = SimpleNamespace(profile_id="sample", storage_root=str(self.root))
        cold.state.session_manager = SimpleNamespace(get_by_id=lambda _: session)
        cold.state.memory_managers = {}
        cold.state.config = SimpleNamespace(get_memory_config=lambda: {})
        with patch("src.config.profile_loader.ProfileLoader.load", return_value={}):
            async with AsyncClient(transport=ASGITransport(app=cold),
                                   base_url="http://localhost/memory/sample/") as client:
                response = await client.put(self.url, json={"pinned": True})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual((await client.get("/version")).status_code, 409)
        self.assertEqual(facts.read_bytes(), before)
        self.assertFalse(cold.state.memory_managers)
        self.assertFalse(self.registry.path.exists())

    async def test_late_body_never_reaches_a_fresh_manager(self):
        initial = self.registry.ensure()
        self.reload_manager()
        await self.version(self.a)

        async def delayed_body():
            trial = self.registry.activate(initial, "v3", "9" * 32)
            self.registry.activate(trial, initial.engine, initial.generation)
            self.reload_manager()
            yield b'{"content":"Queued"}'

        response = await self.a.post("/facts", content=delayed_body(),
                                     headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual([f.content for f in self.manager.facts.get_all()], ["Striped tile"])

    async def test_current_restore_and_conflicting_undo(self):
        self.registry.ensure()
        self.reload_manager()
        await self.version(self.a)
        first = await self.revision(self.a)
        response = await self.a.put(self.url, json={"content": "Blue tile", "expected_revision": first})
        self.assertEqual(response.status_code, 200)
        path = self.url + "/versions/restore"
        undo = {"version_index": 0, "expected_revision": first}
        self.assertEqual((await self.a.post(path, json=undo)).status_code, 409)
        undo["expected_revision"] = await self.revision(self.a)
        self.assertEqual((await self.a.post(path, json=undo)).status_code, 200)
        self.assertEqual(self.manager.facts.get_by_id(self.fact.id).content, "Striped tile")
        self.assertEqual((await self.a.post(path, json=undo)).status_code, 409)

    async def test_unloaded_changelog_uses_its_own_registry(self):
        self.app.state.memory_managers.clear()
        self.app.state.session_manager = None
        with patch("src.utils.paths.get_project_root", return_value=str(self.root)):
            root = self.root / "profiles" / "sample"
            self.registry = EngineRegistry(root, "sample")
            self.registry.ensure()
            self.assertEqual((await self.a.get("/changelog")).status_code, 409)
            await self.version(self.a)
            self.assertEqual((await self.a.get("/changelog")).status_code, 200)

    async def test_read_only_preview_is_bound_and_never_reuses_an_instance(self):
        self.registry = EngineRegistry(self.root, "sample", legacy_v2=True)
        first = self.registry.ensure()
        self.reload_manager()
        self.manager._cfg["enabled"] = True
        key = await self.version(self.a)
        preview = "/recall-preview"
        query = {"query": "tile"}
        before = (self.root / "long_term_facts.json").read_bytes()
        response = await self.a.post(preview, json=query)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers[HEADER], key)
        self.assertFalse(response.json()["vector_query"])
        self.assertEqual(before, (self.root / "long_term_facts.json").read_bytes())
        # A fresh profile with the same public name has a distinct storage instance.
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app.state.session_manager.get_by_id("sample").storage_root = str(self.root)
        self.registry = EngineRegistry(self.root, "sample", legacy_v2=True)
        replacement = self.registry.ensure()
        self.assertNotEqual(replacement.profile_instance, first.profile_instance)
        self.reload_manager()
        self.manager.facts.add("Striped tile")
        self.manager._cfg["enabled"] = True
        self.assertEqual((await self.a.post(preview, json=query)).status_code, 409)
        self.assertNotEqual(await self.version(self.b), key)
        self.assertEqual((await self.b.post(preview, json=query)).status_code, 200)

    async def test_missing_target_version_and_index_side_effects_fail_closed(self):
        self.registry.ensure()
        self.reload_manager()
        await self.version(self.a)
        for suffix, payload in [("/review", {"decision": "keep"}), ("/versions/restore", {"version_index": 0})]:
            with self.subTest(action=suffix):
                result = await self.a.post(self.url + suffix, json=payload)
                self.assertEqual(result.status_code, 409)
        self.manager.vectors = SimpleNamespace(is_available=lambda: True)
        result = await self.a.post("/facts", json={"content": "New tile"})
        self.assertEqual(result.status_code, 409)
        self.assertEqual([f.content for f in self.manager.facts.get_all()], ["Striped tile"])

    async def test_two_tabs_same_generation_old_revision_cannot_be_relabelled(self):
        initial = self.registry.ensure()
        self.reload_manager()
        first = await self.version(self.a)
        revision = await self.revision(self.a)
        edit = {"pinned": True, "expected_revision": revision}
        trial = self.registry.activate(initial, "v3", "d" * 32)
        await self.version(self.b)
        for client in (self.a, self.b):
            self.assertEqual((await client.get("/facts")).status_code, 409)
            self.assertEqual((await client.put(self.url, json=edit)).status_code, 409)
        self.registry.activate(trial, initial.engine, initial.generation)
        current = await self.version(self.b)
        self.assertNotEqual(current, first)
        self.assertEqual((await self.b.put(self.url, json=edit)).status_code, 409)
        self.reload_manager()
        self.assertEqual((await self.a.put(self.url, json=edit)).status_code, 409)
        self.assertEqual((await self.b.put(self.url, json=edit)).status_code, 409)
        self.assertEqual((await self.b.put(self.url, json={"pinned": True})).status_code, 409)
        self.assertFalse(self.manager.facts.get_by_id(self.fact.id).pinned)
        edit["expected_revision"] = await self.revision(self.b)
        self.assertNotEqual(edit["expected_revision"], revision)
        self.assertEqual((await self.b.put(self.url, json=edit)).status_code, 200)
        self.assertEqual((await self.b.put(self.url, json=edit)).status_code, 409)
        self.assertTrue(self.manager.facts.get_by_id(self.fact.id).pinned)
        self.assertEqual((await self.b.post("/facts", json={"content": "Glass bead"})).status_code, 201)

    async def test_old_pages_previews_undo_and_unfenced_jobs_never_dispatch(self):
        initial = self.registry.ensure()
        self.reload_manager()
        await self.version(self.a)
        trial = self.registry.activate(initial, "v3", "e" * 32)
        self.registry.activate(trial, initial.engine, initial.generation)
        self.reload_manager()
        await self.version(self.b)
        commands = {
            "/curation/preview": {},
            "/curation/bulk-preview": {"cursor": "page"},
            "/curation/bulk-preview/promote": {"page_token": "page", "fact_id": self.fact.id},
            "/curation/apply": {"preview_id": "1" * 32},
            "/changelog/rollback": {"run_id": "previous"},
            "/topics/index": {"undo": True},
            "/forgetting/run": {},
            "/summaries/generate": {"start_date": "2001-02-03"},
            "/vectors/sync_facts": {},
            "/extraction/sample/retry": {},
        }
        with patch.object(memory, "_require_manager", side_effect=AssertionError("dispatched")):
            for client in (self.a, self.b):
                for path, body in commands.items():
                    with self.subTest(path=path, version=client.headers[HEADER]):
                        self.assertEqual((await client.post(path, json=body)).status_code, 409)
            self.assertEqual((await self.a.get("/changelog")).status_code, 409)
            self.assertEqual((await self.a.get("/forgetting/preview")).status_code, 409)

    async def test_late_read_and_notification_are_invalid_after_round_trip(self):
        initial = self.registry.ensure()
        self.reload_manager()
        old = await self.version(self.a)
        started, resume = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            await resume.wait()
            return {"late": True}

        with patch.object(memory.asyncio, "to_thread", delayed), patch.object(
                memory, "_event_manager", return_value=self.manager):
            task = asyncio.create_task(self.a.get("/topics"))
            await asyncio.wait_for(started.wait(), 2)
            with self.assertRaises(StaleEngine):
                with memory.pause_memory_api(self.app, "sample"):
                    self.fail("active API read was not drained")
            trial = self.registry.activate(initial, "v3", "f" * 32)
            self.registry.activate(trial, initial.engine, initial.generation)
            resume.set()
            result = await task
        self.assertEqual(result.status_code, 409)
        self.assertNotIn("late", result.text)
        from src.memory.v3.api_guard import require_current
        with self.assertRaises(StaleEngine):
            require_current(self.registry, old)
        self.assertEqual(require_current(self.registry, await self.version(self.b)), self.registry.inspect())


class CenterTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory())) / "profiles" / "fixture"
        self.session = Session("fixture", "fixture", "Fixture", str(root))
        self.addCleanup(self.session.shutdown)
        self.registry = EngineRegistry(root, "fixture")
        self.version = self.registry.activate(self.registry.ensure(), "v3", "e" * 32)
        self.enterContext(patch("src.memory.memory_manager.log_memory_startup"))
        self.m = MemoryManager("fixture", str(root), dict(enabled=True, vector_enabled=False))
        self.addCleanup(self.m.shutdown)
        self.app = FastAPI()
        self.app.state.memory_managers = {"fixture": self.m}
        self.app.state.session_manager = SimpleNamespace(get_by_id=lambda _: self.session)
        self.app.include_router(memory.router)
        self.app.include_router(memory_v3.router)
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://localhost/memory/fixture/"))
        self.key = (await self.client.get("version")).headers[HEADER]
        self.client.headers[HEADER] = self.key
        self.enterContext(patch.object(host, "budget_snapshot", create=True,
            side_effect=lambda m, job_id=None: (dict(calls=1, cost=None, usage=[]) if job_id
                                               else dict(daily_cost=920000, remaining_cost=None))))

    async def test_recall_preview_matches_allowed_chat_facts(self):
        self.seed("Craft", "Brass compass")
        self.seed("Craft", "Brass ruler", forgotten=True)
        with patch.object(host, "_profile", return_value={}):
            data = await self.call("recall/preview", {"query": "Brass"})
        self.assertIn("compass", data["text"])
        self.assertNotIn("[single:", data["text"])
        self.assertNotIn("ruler", data["text"])
        self.assertEqual(len(data["selected"]), 1)

    def seed(self, label, text, *, forgotten=False):
        chat = self.session.conversation_store
        mid = chat.append("user", text)
        ref = dict(source="single", id=mid, timestamp=chat.get_memory_source_message(mid)["timestamp"],
                   speaker_role="user", content_hash=message_hash(text), start_char=0,
                   end_char=len(text), quote_hash=message_hash(text))
        f = LongTermFact(text, id=f"f_{mid}", source="auto", kind="stable", is_manual=False,
                         evidence=[ref], timeline={"id": f"ev_{mid}", "topic": label})
        if forgotten:
            f.versions.append(f.snapshot())
            f.archived, f.archive_reason = True, "forgotten"
        with self.m.facts.transaction() as db:
            topics.assign(db, f, label, [])
            save_facts(db, [*load_facts(db), f])
        return f

    async def call(self, path, body=None, code=200, **kw):
        if body is None:
            r = await self.client.get("v3/" + path, **kw)
        else:
            r = await self.client.post("v3/" + path, json=body, **kw)
        self.assertEqual(code, r.status_code, r.text)
        if code == 200:
            self.assertEqual(self.key, r.headers[HEADER])
            self.assertEqual("no-store", r.headers["cache-control"])
        return r.json()

    def write(self, obj, **kw):
        return dict(request_id=str(uuid4()), expected_revision=obj["revision"], **kw)

    async def test_version_origin_and_same_generation_round_trip(self):
        await self.call("overview", code=403, headers={"origin": "https://other.invalid"})
        await self.call("overview", code=409, headers={HEADER: "wrong"})
        self.client.headers.pop(HEADER)
        await self.call("topics", code=409)
        self.client.headers[HEADER] = self.key
        old = self.registry.activate(self.version, "classic", "legacy")
        self.registry.activate(old, "v3", self.version.generation)
        await self.call("overview", code=409)

    async def test_topic_pages_correction_replay_and_restriction(self):
        f = self.seed("Glass", "Frosted pane")
        self.seed("Stone", "Polished slab")
        first = await self.call("topics?limit=1")
        self.assertEqual(2, first["total"])
        page = "topics?limit=1&offset=1&snapshot=" + first["snapshot"]
        self.assertEqual("Stone", (await self.call(page))["items"][0]["name"])
        await self.call(page + "&q=stone", code=409)
        self.assertEqual(1, (await self.call("topics?q=glass"))["total"])
        tid = first["items"][0]["id"]
        item, = (await self.call("topics/" + tid + "/timeline"))["items"]
        self.assertEqual(f.content, item["sources"][0]["quote"])
        path = "facts/" + f.id
        body = self.write(item, content="Etched pane")
        receipt = await self.call(path + "/correct", body)
        self.assertEqual("applied", receipt["status"])
        self.assertEqual(receipt, await self.call(path + "/correct", body))
        await self.call(path + "/correct", dict(body, content="Clear"), 409)
        await self.call(path + "/pin", self.write(item, pinned=True), 409)
        await self.call(page, code=409)
        before, = (await self.call(path + "/versions"))["items"]
        self.assertEqual(f.content, before["content"])
        now, = (await self.call("facts?q=etched"))["items"]
        await self.call(path + "/pin", self.write(now, pinned=True))
        self.assertEqual(1, (await self.call("facts?state=pinned"))["total"])
        SourcePolicy.for_session(self.session).restrict("single", f.evidence[0]["id"], "no_record")
        self.assertNotIn("pane", json.dumps(await self.call("facts")))
        await self.call(path + "/versions", code=404)
        denied = await self.client.post("v3/" + path + "/correct", json=body)
        self.assertIn(denied.status_code, (403, 404, 409))

    async def test_signed_merge_and_reversal(self):
        self.assertEqual(0, (await self.call("topics/merges"))["total"])
        self.seed("Cloth", "sample A")
        self.seed("Fabric", "sample B")
        a, b = (await self.call("topics"))["items"]
        path = "topics/" + a["id"] + "/merge"
        data = dict(expected_revision=a["revision"], target_id=b["id"], target_revision=b["revision"])
        preview = await self.call(path + "/preview", data)
        self.assertTrue(preview["can_apply"])
        self.assertEqual(2, (await self.call("topics"))["total"])
        apply = dict(data, signature=preview["signature"], request_id=str(uuid4()))
        await self.call(path, dict(apply, signature="invalid"), 409)
        result = await self.call(path, apply)
        self.assertEqual(1, (await self.call("topics"))["total"])
        reopened = MemoryManager("fixture", str(self.registry.root), dict(enabled=True, vector_enabled=False))
        self.addCleanup(reopened.shutdown)
        self.app.state.memory_managers["fixture"] = reopened
        entry, = (await self.call("topics/merges"))["items"]
        self.assertEqual((result["change_id"], "Cloth", "Fabric", True),
                         (entry["id"], entry["source_name"], entry["target_name"], entry["can_undo"]))
        undo = "changes/" + entry["id"] + "/undo"
        p = await self.call(undo + "/preview", {"expected_revision": entry["revision"]})
        await self.call(undo, self.write(entry, signature=p["signature"]))
        self.assertEqual(2, (await self.call("topics"))["total"])
        done, = (await self.call("topics/merges"))["items"]
        self.assertFalse(done["can_undo"])
        self.assertEqual("undone", done["status"])

    async def test_merge_history_pagination_conflict_and_withdrawal(self):
        original = self.seed("Alpha", "Leaf")
        for name in ("Beta", "Gamma", "Theta"):
            self.seed(name, name)
        a, b, c, d = (await self.call("topics"))["items"]
        for source, target in ((a, b), (c, d)):
            path = "topics/" + source["id"] + "/merge"
            data = dict(expected_revision=source["revision"], target_id=target["id"],
                        target_revision=target["revision"])
            p = await self.call(path + "/preview", data)
            await self.call(path, dict(data, signature=p["signature"], request_id=str(uuid4())))
        first = await self.call("topics/merges?limit=1")
        self.assertEqual("Gamma", first["items"][0]["source_name"])
        next_page = "topics/merges?limit=1&offset=1&snapshot=" + first["snapshot"]
        self.assertEqual("Alpha", (await self.call(next_page))["items"][0]["source_name"])
        item, = (await self.call("facts?q=leaf"))["items"]
        await self.call("facts/" + item["id"] + "/pin", self.write(item, pinned=True))
        await self.call(next_page, code=409)
        current, stale = (await self.call("topics/merges"))["items"]
        self.assertTrue(current["can_undo"])
        self.assertFalse(stale["can_undo"])
        self.assertEqual("stale_revision", stale["reason"])
        SourcePolicy.for_session(self.session).restrict("single", original.evidence[0]["id"], "no_record")
        self.assertNotIn("Alpha", json.dumps(await self.call("topics/merges")))

    async def test_recovery_and_advanced(self):
        f = self.seed("Shapes", "Pentagon", forgotten=True)
        self.assertEqual(0, (await self.call("facts"))["total"])
        advanced = await self.call("advanced")
        self.assertEqual(1, advanced["forgotten"])
        self.assertFalse(advanced["can_repair"])
        row, = (await self.call("recovery"))["items"]
        path = "recovery/" + f.id + "/restore"
        p = await self.call(path + "/preview", {"expected_revision": row["revision"]})
        await self.call(path, self.write(row, signature=p["signature"]))
        self.assertEqual("Pentagon", (await self.call("facts"))["items"][0]["content"])
        self.assertEqual(0, (await self.call("recovery"))["total"])

    def job(self, page, status="paused_budget"):
        checkpoint = json.dumps(dict(results=[], unresolved=[], remaining=["never disclose"]))
        with self.m.facts.transaction() as db:
            db.execute("INSERT INTO runner_jobs(page,binding,status,checkpoint,reason) VALUES(?,?,?,?,?)",
                       (page, "sealed", status, checkpoint, "request_limit"))
            db.execute("INSERT INTO v3_windows(reason,bounds,pages,issued,created) VALUES(?,?,?,?,?)",
                       ("manual", "{}", "[{}]", page, 100.0))

    async def test_job_exact_resume_no_duplicate_dispatch_and_budget(self):
        self.job("sealed")
        overview = await self.call("overview")
        self.assertEqual(920000, overview["budget"]["daily_cost"])
        self.assertIsNone(overview["budget"]["remaining_cost"])
        job, = (await self.call("jobs"))["items"]
        self.assertTrue(job["can_resume"])
        self.assertNotIn("never disclose", json.dumps(await self.call("jobs/sealed")))
        body = self.write(job)
        with patch.object(host, "process", return_value=dict(status="paused_budget")) as run:
            await self.call("jobs/other/resume", body, 404)
            for _ in range(2):
                out = await self.call("jobs/sealed/resume", body)
                self.assertEqual("paused_budget", out["status"])
            run.assert_awaited_once()
            self.assertEqual("sealed", run.await_args.kwargs["expected_job"])
        with patch.object(host, "process", return_value=dict(status="conflict")):
            await self.call("jobs/sealed/resume", self.write(job), 409)

    async def test_older_version_requires_original_preview(self):
        f = self.seed("Dyes", "Blue")
        path = "facts/" + f.id
        row, = (await self.call("facts"))["items"]
        await self.call(path + "/correct", self.write(row, content="Indigo"))
        changed, = (await self.call("facts"))["items"]
        data = dict(index=0, expected_revision=changed["revision"])
        p = await self.call(path + "/restore/preview", data)
        await self.call(path + "/restore", dict(data, request_id=str(uuid4())), 409)
        await self.call(path + "/restore", self.write(changed, index=0, signature=p["signature"]))
        self.assertEqual("Blue", (await self.call("facts"))["items"][0]["content"])

    async def test_disabled_manual_and_manual_replay(self):
        overview = await self.call("overview")
        body = self.write(overview)
        with patch.object(host, "process", return_value=dict(status="partial", results=["hidden"])) as run:
            for _ in range(2):
                out = await self.call("manual", body)
                self.assertEqual("partial", out["status"])
                self.assertNotIn("hidden", json.dumps(out))
            run.assert_awaited_once()
            self.m._cfg["enabled"] = False
            await self.call("manual", body, 403)
            run.assert_awaited_once()

    async def test_daily_summary_distinct_from_diary(self):
        rows = [dict(date="2026-02-02", summary="A", diary=None, status="completed", sources=[]),
                dict(date="2026-02-01", summary="B", diary="C", status="completed", sources=[])]
        with patch("src.memory.v3.diary.list_days", side_effect=lambda m, offset=0, limit=20:
                   dict(items=rows[offset:offset+limit], total=len(rows))):
            page = await self.call("days?limit=1")
            self.assertIsNone(page["items"][0]["diary"])
            self.assertEqual(2, page["total"])
            self.assertEqual(1, (await self.call("overview"))["counts"]["diaries"])

    def completed_batch(self):
        from src.memory.v3 import operations
        rows, commands = {}, []
        for text in ("Oak", "Willow"):
            chat = self.session.conversation_store
            mid = chat.append("user", text)
            rows[str(mid)] = dict(source="single", id=mid, role="user", content=text,
                                  reference=f"single:{mid}", content_hash=message_hash(text),
                                  timestamp=chat.get_memory_source_message(mid)["timestamp"])
            commands.append(dict(op="add", content=text, quote=text, evidence=[str(mid)], topic="Trees"))
        with self.m.facts.transaction() as db:
            results = operations.apply(db, commands, rows, job_id="batch")
            self.assertEqual(["applied"] * 2, [r["status"] for r in results], results)
            checkpoint = dict(results=[dict(r, operation_id=str(i)) for i, r in enumerate(results)],
                              unresolved=[], reads=[{"body": "omitted"}])
            db.execute("""INSERT INTO runner_jobs(page,binding,status,checkpoint)
                          VALUES('batch','fixed','completed',?)""", (json.dumps(checkpoint),))

    async def test_job_undo_and_replay(self):
        self.completed_batch()
        job = await self.call("jobs/batch")
        self.assertNotIn("omitted", json.dumps(job))
        self.assertEqual(2, len(job["changes"]))
        path = "jobs/batch/undo"
        p = await self.call(path + "/preview", dict(expected_revision=job["revision"]))
        self.assertTrue(p["can_apply"], p)
        body = self.write(job, signature=p["signature"])
        self.assertEqual(2, len(self.m.facts.get_all()))
        result = await self.call(path, body)
        self.assertEqual(result, await self.call(path, body))
        self.assertEqual([], self.m.facts.get_all())

    async def test_conflicting_job_preserves_other_change_for_single_undo(self):
        self.completed_batch()
        job = await self.call("jobs/batch")
        path = "jobs/batch/undo"
        data = dict(expected_revision=job["revision"])
        p = await self.call(path + "/preview", data)
        item = (await self.call("facts?q=oak"))["items"][0]
        await self.call("facts/" + item["id"] + "/pin", self.write(item, pinned=True))
        await self.call(path, self.write(job, signature=p["signature"]), 409)
        self.assertEqual(2, len(self.m.facts.get_all()))
        job = await self.call("jobs/batch")
        conflicts = await self.call(path + "/preview", dict(expected_revision=job["revision"]))
        self.assertFalse(conflicts["can_apply"])
        change, = [c for c in job["changes"] if c["can_undo"]]
        path = "changes/" + change["id"] + "/undo"
        p = await self.call(path + "/preview", dict(expected_revision=change["revision"]))
        await self.call(path, self.write(change, signature=p["signature"]))
        self.assertEqual(["Oak"], [f.content for f in self.m.facts.get_all()])

    async def test_resume_can_select_a_specific_later_failed_page(self):
        self.job("earlier","paused_no_progress")
        self.job("later","failed")
        later=await self.call("jobs/later")
        self.assertTrue(later["can_resume"])
        with self.m.facts.transaction() as db:
            db.execute("UPDATE v3_windows SET pages=NULL WHERE issued='later'")
        self.assertFalse((await self.call("jobs/later"))["can_resume"])
        self.assertTrue((await self.call("jobs/earlier"))["can_resume"])

    async def test_actual_host_rejects_different_page_even_on_replay(self):
        self.job("requested")
        job = await self.call("jobs/requested")
        body = self.write(job)
        with patch.object(host, "_profile", return_value={}), patch.object(
                host, "capture", return_value={"key": "different"}) as capture, patch(
                "src.memory.v3.runner.run", side_effect=AssertionError("wrong page")):
            for _ in range(2):
                await self.call("jobs/requested/resume", body, 409)
            capture.assert_called_once()

    async def test_day_source_revocation_hides_both_texts(self):
        from src.memory.v3 import diary
        diary.sync_settings(self.m)
        fact = self.seed("Seed", "Kernel")
        with self.m.facts.transaction() as db:
            db.execute("""INSERT INTO v3_days(date,status,refs,parts)
                          VALUES('2026-02-01','completed',?,?)""",
                       (json.dumps(fact.evidence), json.dumps([dict(summary="Shell", diary="Sprout")])))
        day = await self.call("days/2026-02-01")
        self.assertEqual("Kernel", day["sources"][0]["quote"])
        self.assertEqual("Sprout", day["diary"])
        self.assertEqual("pending", (await self.call("days/2026-02-02"))["status"])
        await self.call("days/2026-02-30", code=422)
        SourcePolicy.for_session(self.session).restrict("single", fact.evidence[0]["id"], "deleted")
        self.assertEqual(dict(date="2026-02-01", status="withdrawn", summary="", diary=None, sources=[]),
                         await self.call("days/2026-02-01"))

    async def test_unknown_price_and_pending_range(self):
        with self.m.facts.transaction() as db:
            db.execute("INSERT INTO v3_frontiers VALUES('single',?,12,8,'[]')",
                       (self.version.profile_instance,))
        with patch.object(host, "budget_snapshot", return_value=dict(pricing_configured=False,
                spent_cost=0, pending_calls=None, remaining_cost=50, pending_cost=0, daily_cost=50)):
            result = await self.call("overview")
        self.assertEqual([None] * 4, [result["budget"][key] for key in (
            "spent_cost", "remaining_cost", "pending_cost", "pending_calls")])
        interval, = result["pending"]["ranges"]
        self.assertEqual((9, 12), (interval["start"], interval["end"]))

    async def test_cross_epoch_preview_and_malformed_input(self):
        self.seed("Stain", "Yellow")
        self.seed("Pigment", "Orange")
        a, b = (await self.call("topics"))["items"]
        path = "topics/" + a["id"] + "/merge"
        data = dict(expected_revision=a["revision"], target_id=b["id"], target_revision=b["revision"])
        preview = await self.call(path + "/preview", data)
        old = self.registry.activate(self.version, "classic", "legacy")
        self.registry.activate(old, "v3", self.version.generation)
        m = MemoryManager("fixture", str(self.registry.root), dict(enabled=True, vector_enabled=False))
        self.addCleanup(m.shutdown)
        self.app.state.memory_managers["fixture"] = m
        self.client.headers.pop(HEADER)
        self.key = (await self.client.get("version")).headers[HEADER]
        self.client.headers[HEADER] = self.key
        await self.call(path, dict(data, request_id=str(uuid4()), signature=preview["signature"]), 409)
        self.assertEqual(2, (await self.call("topics"))["total"])
        await self.call("facts?limit=101", code=422)
        await self.call("facts?offset=1", code=409)
        item = (await self.call("facts"))["items"][0]
        await self.call("facts/" + item["id"] + "/pin", self.write(item, pinned=1), 422)

    async def test_no_resume_after_ambiguous_outcome(self):
        self.job("timeout")
        with self.m.facts.transaction() as db:
            db.execute("UPDATE runner_jobs SET status='interrupted', reason='unknown_outcome'")
        job = await self.call("jobs/timeout")
        self.assertFalse(job["can_resume"])
        with patch.object(host, "process") as run:
            await self.call("jobs/timeout/resume", self.write(job), 409)
            run.assert_not_awaited()

    async def test_stalled_proposals_are_kept_separately(self):
        await self.check_partial_page(legacy=False)

    async def test_resume_old_stall_without_replaying_the_page(self):
        await self.check_partial_page(legacy=True)

    async def test_resume_old_stall_runs_reads_and_keeps_specialist_manual(self):
        await self.check_partial_page(legacy=True, pending=True)

    async def test_repeated_remaining_work_needs_explicit_disposition(self):
        await self.check_partial_page(legacy=True, pending=True, repeat=True)

    async def test_new_stall_repeats_only_two_tasks_after_manual_reads(self):
        await self.check_partial_page(legacy=False, pending=True, repeat=True)

    async def test_auto_detaches_old_page_and_can_retry_after_frontier_advances(self):
        await self.check_partial_page(True, pending=True, recover=True)

    async def test_old_invalid_reference_keeps_retry_and_does_not_replay_success(self):
        from src.memory.v3.turns import TurnLedger
        chat = self.session.conversation_store
        turns = TurnLedger(chat)
        message = "Mars and Neptune"
        turn = turns.accept("single", [turns.instance], None, {"message": message})
        chat.append("user", message, turn=turn)
        chat.append("assistant", "OK", turn=turn, speaker="fixture", final_status="completed")
        with patch.object(host, "_profile", return_value={}):
            work = host.capture(self.m, self.session, self.app, {}, reason="manual")
            ref = next(k for k, row in work["rows"].items() if row["content"] == message)
            good = dict(op="add", content="Mars", quote="Mars", topic="Sky", evidence=[ref])
            bad = dict(good, content="Neptune", quote="Neptune", evidence=["missing"])

            async def propose(page, context):
                return {"operations": [good, bad]}

            stalled = await host.process(self.app, self.session, reason="manual", work=work, decide=propose)
            self.assertEqual(stalled["status"], "paused_no_progress")
            result = await host.process(self.app, self.session, decide=propose)
            self.assertEqual((result["status"], result["requests"]), ("partial", 0))
            self.assertEqual(result["results"], stalled["results"])
            self.assertEqual(result["review"], stalled["unresolved"])
            self.assertEqual(result["review"][0]["reason"], "unknown_reference")
            path = "jobs/" + work["key"]
            job = await self.call(path)
            self.assertEqual((job["applied_count"], job["review_count"], job["can_resume"]), (1, 1, True))

            async def correct(page, context):
                issue, = context["unresolved"]
                return {"operations": [dict(bad, evidence=[ref], resolves=issue["operation_id"])]}

            with patch("src.memory.v3.decision.make_decider", return_value=correct), \
                    patch.object(host, "_ledger", return_value=None):
                done = await self.call(path + "/resume", self.write(job))
            self.assertEqual(done["status"], "completed")
            self.assertEqual((await self.call(path))["applied_count"], 2)
            self.assertEqual((await self.call("facts"))["total"], 2)

    async def check_partial_page(self, legacy, pending=False, repeat=False, recover=False):
        from contextlib import nullcontext
        from src.memory.long_term_store import fact_action_revision
        from src.memory.v3.turns import TurnLedger
        from src.memory.v3 import runner
        target = self.seed("Samples", "Basalt")
        other = self.seed("Samples", "Clay")
        chat = self.session.conversation_store
        turns = TurnLedger(chat)
        names = "Amber Opal Jade Garnet Quartz Beryl Onyx".split()
        text = " ".join(names) + " Clay"
        self.m._cfg.update(v3_page_chars=len(text), v3_max_requests=4)
        attempt = turns.accept("single", [turns.instance], None, {"message": text})
        chat.append("user", text, turn=attempt)
        chat.append("assistant", "OK", turn=attempt, speaker="fixture", final_status="completed")
        sends = []
        extra = dict(reads=[dict(name="memory_search", query=n) for n in names[:5]],
                     remaining=["compare", "catalog"], cognition=["portrait"]) if pending else {}

        async def decide(work, context):
            sends.append(work["key"])
            if pending and len(sends) == 4:
                self.assertEqual(len(context["reads"]), 5)
                self.assertEqual(context["remaining"], extra["remaining"])
                if recover:
                    self.assertEqual(len(context["unresolved"]), 5)
                else:
                    self.assertFalse(context["unresolved"])
                    self.assertEqual(len(context["review"]), 5)
                if repeat and not legacy:
                    return dict(operations=[], remaining=extra["remaining"])
                return dict(operations=[], **(extra if repeat else {}))
            if len(sends) > 1:
                return dict(operations=[], **(extra if len(sends) <= 3 else {}))
            ref = next(k for k, row in work["rows"].items() if row["content"] == text)
            adds = [dict(op="add", content=name, topic="Samples", evidence=[ref], quote=name)
                    for name in names]
            edit = dict(op="update", id=target.id, content="Revised", quote=names[0], evidence=[ref])
            return {"operations": [*adds, dict(op="reinforce", id=other.id, quote="Clay",
                evidence=[ref], expected_revision=fact_action_revision(other)),
                edit, dict(edit, quote="absent"), dict(edit, expected_revision=fact_action_revision(target)),
                dict(adds[0], content="Variant"), dict(adds[1], content="Another variant")], **extra}

        with patch.object(host, "_profile", return_value={}), patch.object(host, "_ledger", return_value=None), \
                patch("src.memory.v3.decision.make_decider", return_value=decide):
            with patch.object(runner, "_can_set_aside", return_value=False) if legacy else nullcontext():
                result = await self.call("manual", self.write(await self.call("overview")))
            self.assertEqual(len(sends), 3, result)
            path = "jobs/" + sends[0]
            job = await self.call(path)
            self.assertEqual(job["applied_count"], 8, job)
            if legacy:
                self.assertEqual(job["status"], "paused_no_progress")
                with self.m.facts.transaction() as db:
                    state = json.loads(db.execute("SELECT checkpoint FROM runner_jobs WHERE page=?",
                                                  (sends[0],)).fetchone()[0])
                    state.pop("more")
                    self.assertEqual(state["no_progress_count"], 2)
                    db.execute("UPDATE runner_jobs SET checkpoint=? WHERE page=?", (json.dumps(state), sends[0]))
            if recover:
                with patch("src.memory.v3.cognition.process", return_value=dict(
                        status="completed", requests=1, results={"portrait":"applied"})) as portrait:
                    auto = await host.process(self.app, self.session, reason="daily", decide=decide)
                    self.assertEqual(auto["status"], "partial")
                    job = await self.call(path)
                    self.assertTrue(job["can_resume"])
                    self.assertEqual((job["review_count"], job["read_count"], job["remaining_count"]), (5,5,2))
                    result = await self.call(path + "/resume", self.write(job))
                    portrait.assert_awaited_once()
            elif legacy or pending:
                self.assertEqual(job["status"], "paused_no_progress")
                self.assertEqual(host.capture(self.m, self.session, self.app, {}, reason="daily")["key"], sends[0])
                body = self.write(await self.call(path))
                if pending:
                    self.m._cfg["v3_max_requests"] = 1
                    before = await self.call(path)
                    self.assertEqual((before["read_count"], before["remaining_count"], before["cognition_count"]), (5, 2, 1))
                    self.assertFalse(before["can_defer"])
                    await self.call(path + "/resume", self.write(before, defer_remaining=True), 409)
                    with patch.object(host, "memory_read", wraps=host.memory_read) as reader:
                        result = await self.call(path + "/resume", body)
                        self.assertEqual(reader.call_count, 5)
                    self.assertEqual(result["requests"], 1)
                    self.assertEqual(result["status"], "paused_no_progress" if repeat else "paused_budget", result)
                    self.assertIsNone(host.capture(self.m, self.session, self.app, {}, reason="daily"))
                    again = await self.call(path)
                    self.assertEqual(again["can_defer"], repeat)
                    if repeat:
                        await self.call(path + "/resume", self.write(before, defer_remaining=True), 409)
                        self.assertEqual(again["remaining_count"], 2)
                        self.assertEqual(again["read_count"], 5 if legacy else 0)
                    body = self.write(again, defer_remaining=repeat)
                    with patch("src.memory.v3.cognition.process", return_value=dict(
                            status="completed", results={"portrait":"unchanged"}, requests=1)) as specialist:
                        result = await self.call(path + "/resume", body)
                        self.assertEqual(result["requests"], 0 if repeat else 1, result)
                        self.assertEqual(result, await self.call(path + "/resume", body))
                        if repeat:
                            specialist.assert_not_awaited()
                        else:
                            specialist.assert_awaited_once()
                            self.assertEqual(specialist.await_args.args[4], ["portrait"])
                else:
                    result = await self.call(path + "/resume", body)
                    self.assertEqual(result["requests"], 1)
                    self.assertEqual(sends[-1], sends[0])
                    self.assertEqual(result, await self.call(path + "/resume", body))
                await self.call(path + "/resume", self.write(job), 409)
            self.assertEqual(result["status"], "partial", result)
            job = await self.call(path)
            self.assertTrue(job["can_resume"])
            self.assertEqual((job["status"], job["review_count"]), ("partial", 5))
            self.assertEqual(job["deferred"], repeat)
            self.assertEqual(job["remaining_count"], 2 if repeat else 0)
            self.assertEqual(job["cognition_count"], int(repeat))
            self.assertEqual(len({r["id"] for r in job["rejections"]}), 5)
            self.assertCountEqual([r["reason"] for r in job["rejections"]],
                ["missing_exact_quote", "missing_target_or_revision", "Source already belongs to another event",
                 "operation_conflict", "operation_conflict"])
            self.assertFalse((await self.call("overview"))["pause_reason"])
            self.assertEqual(len(sends), 3 + int(legacy or pending))
            following = await host.process(self.app, self.session, reason="daily", decide=decide)
            self.assertEqual(following["status"], "completed", following)
            self.assertNotEqual(sends[-1], sends[0])
            self.assertEqual(len(sends), 4 + int(legacy or pending))
            with self.m.facts.transaction() as db:
                facts = load_facts(db)
                self.assertCountEqual([f.content for f in facts], [*names, "Basalt", "Clay"])
                self.assertEqual(len(next(f for f in facts if f.id == other.id).versions), 1)
                self.assertEqual(db.execute("SELECT count(*) FROM v3_windows").fetchone()[0], 0)

    async def test_week_with_restart_edit_and_withdrawal(self):
        from time import time
        from src.memory.v3.turns import TurnLedger
        from src.memory.source_policy import SourcePolicy
        from src.memory.v3.visibility import authorized
        root = self.m._storage_root
        start = time() - 7 * 86400
        labels = "Linen Wool Silk Cotton Hemp Felt Canvas".split()
        ids = []
        pages = set()

        async def decide(work, context):
            self.assertNotIn(work["key"], pages)
            pages.add(work["key"])
            ref, row = next((k,r) for k,r in work["rows"].items() if r["role"] == "user")
            return dict(operations=[dict(op="add", content=row["content"], topic="Samples",
                                         evidence=[ref], quote=row["content"])])

        with patch.object(host, "_profile", return_value={}):
            for day, text in enumerate(labels):
                now = start + day * 86400
                if day == 3:
                    self.session.shutdown()
                    self.m.shutdown()
                    self.session = Session("fixture", "fixture", "Fixture", str(root))
                    self.m = MemoryManager("fixture", str(root), dict(enabled=True, vector_enabled=False))
                    self.app.state.memory_managers["fixture"] = self.m
                    self.addCleanup(self.m.shutdown)
                    self.addCleanup(self.session.shutdown)
                chat = self.session.conversation_store
                ledger = TurnLedger(chat)
                with patch("time.time", return_value=now):
                    attempt = ledger.accept("single", [ledger.instance], None, {"message": text})
                    ids.append(chat.append("user", text, turn=attempt))
                    chat.append("assistant", "OK", turn=attempt, speaker="fixture", final_status="completed")
                    outcome = await host.process(self.app, self.session, reason="daily", now=now, decide=decide)
                self.assertEqual(outcome["status"], "completed", outcome)
                self.assertIn(text, (await self.call("recall/preview", {"query": text}))["text"])
            self.assertEqual(len(pages), 7)
            self.assertCountEqual([f.content for f in authorized(self.m)], labels)
            messages = chat.get_all()
            messages[0].content = "Revised sample"
            chat.save_all(messages)
            self.assertTrue(chat.delete_by_id(ids[1]))
            policy = SourcePolicy(root)
            for mid in ids[:2]:
                policy.restrict("single", mid, "deny_model")
            self.assertCountEqual([f.content for f in authorized(self.m)], labels[2:])
            preview = await self.call("recall/preview", {"query":"Linen Wool Canvas"})
            self.assertNotIn("Linen", preview["text"])
            self.assertNotIn("Wool", preview["text"])
            self.assertIn("Canvas", preview["text"])

    async def test_manual_to_paused_resume_to_undo_with_real_scheduler(self):
        from src.memory.v3.turns import TurnLedger
        text = "Slate specimen"
        chat = self.session.conversation_store
        turns = TurnLedger(chat)
        attempt = turns.accept("single", [turns.instance], None, {"message": text})
        chat.append("user", text, turn=attempt)
        chat.append("assistant", "OK", turn=attempt, speaker="fixture", final_status="completed")
        self.m._cfg["v3_max_requests"] = 1
        sent = []

        async def decide(work, context):
            sent.append(work["key"])
            if len(sent) == 1:
                command = dict(op="add", content=text, topic="Minerals",
                               evidence=[next(iter(work["rows"]))], quote=text)
                return {"operations": [command], "continue": True}
            return {"operations": []}

        with patch.object(host, "_profile", return_value={}), patch.object(host, "_ledger", return_value=None), \
                patch("src.memory.v3.decision.make_decider", return_value=decide):
            summary = await self.call("overview")
            body = self.write(summary)
            paused = await self.call("manual", body)
            self.assertEqual("paused_budget", paused["status"], paused)
            self.assertEqual(paused, await self.call("manual", body))
            job = (await self.call("overview"))["latest_job"]
            self.assertTrue(job["can_resume"])
            resumed = await self.call("jobs/" + job["id"] + "/resume", self.write(job))
            self.assertEqual("completed", resumed["status"], resumed)
            self.assertEqual([job["id"]] * 2, sent)
        self.assertEqual(1, (await self.call("facts"))["total"])
        path = "jobs/" + job["id"]
        finished = await self.call(path)
        preview = await self.call(path + "/undo/preview", dict(expected_revision=finished["revision"]))
        self.assertTrue(preview["can_apply"], preview)
        await self.call(path + "/undo", self.write(finished, signature=preview["signature"]))
        self.assertEqual(0, (await self.call("facts"))["total"])

    async def test_archive_only_topic_merge_does_not_duplicate_history(self):
        archived = self.seed("Glaze", "Matte")
        self.seed("Surface", "Smooth")
        with self.m.facts.transaction() as db:
            facts = load_facts(db)
            fact = next(f for f in facts if f.id == archived.id)
            fact.archived, fact.archive_reason = True, "archived"
            save_facts(db, facts)
        for src, dst in (("Glaze", "Surface"), ("Surface", "Glaze")):
            with self.subTest(source=src):
                entries = {item["name"]: item for item in (await self.call("topics"))["items"]}
                source, target = entries[src], entries[dst]
                data = dict(expected_revision=source["revision"], target_id=target["id"],
                            target_revision=target["revision"])
                path = "topics/" + source["id"] + "/merge"
                p = await self.call(path + "/preview", data)
                await self.call(path, dict(data, request_id=str(uuid4()), signature=p["signature"]))
                only, = (await self.call("topics"))["items"]
                self.assertEqual((dst, [src]), (only["name"], only["aliases"]))
                timeline = await self.call("topics/" + target["id"] + "/timeline")
                self.assertEqual(only["count"], timeline["total"])
                self.assertCountEqual(["Matte", "Smooth"], [f["content"] for f in timeline["items"]])
                change = (await self.call("topics/merges"))["items"][0]
                undo = "changes/" + change["id"] + "/undo"
                plan = await self.call(undo + "/preview", dict(expected_revision=change["revision"]))
                await self.call(undo, self.write(change, signature=plan["signature"]))
                self.assertEqual(2, (await self.call("topics"))["total"])

    async def test_local_repair_requires_projection_and_is_idempotent(self):
        snapshot = await self.call("advanced")
        with patch.object(self.m, "repair_v3_index", return_value={"status": "ready"}) as repair:
            await self.call("advanced/repair", self.write(snapshot), 409)
            repair.assert_not_awaited()
            with patch("src.memory.v3.vectors.status", return_value=dict(
                    vector_provider="local", vector_status="pending", vector_pending=1, vector_count=0)):
                body = self.write(await self.call("advanced"))
                for _ in range(2):
                    self.assertEqual("completed", (await self.call("advanced/repair", body))["status"])
            repair.assert_awaited_once()
