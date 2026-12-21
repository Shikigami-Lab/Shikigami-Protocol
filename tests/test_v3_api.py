"""R11: two independent views of the real legacy router and a synthetic pointer."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api import memory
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
