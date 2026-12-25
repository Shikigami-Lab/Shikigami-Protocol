"""R01 host and optional offline, real SDK checks. Only disposable fixtures."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from src.agent import worker_mount
from src.agent.runtime import AgentRuntime
from src.agent.worker_mount import WorkerMount
from src.agent.workspace import WorkspaceChangedError, WorkspaceStore


class PublicationCrashTests(unittest.TestCase):
    """Exit inside the real rename, growth registration and snapshot boundaries."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.getenv("WORKER_TEST_ROOT"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "data" / "agent"
        self.base = self.open_store().directory("unit")
        self.original = self.base / "one.txt"
        self.original.write_bytes(b"original")
        self.addition = self.base / "extra.txt"
        self.unknown = self.base / ".prior-unknown"
        self.unknown.write_bytes(b"keep")

    def open_store(self):
        from src.agent.projects.service import Projects
        store = WorkspaceStore(self.root / "workspaces", profiles_root=self.root.parents[1] / "profiles")
        Projects(SimpleNamespace(workspaces=store, store=SimpleNamespace(), data_root=self.root,
                                 _runs={}, autonomy_allowed=lambda _: False))
        return store

    def interrupt(self, point):
        script = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
from src.agent.projects.service import Projects
from src.agent.worker_mount import WorkerMount
from src.agent.workspace import WorkspaceStore

root, point = Path(sys.argv[1]), sys.argv[2]
store = WorkspaceStore(root / 'workspaces', profiles_root=root.parents[1] / 'profiles')
worker = SimpleNamespace(profile_id='unit', project=('trial', 1, 0))
projects = Projects(SimpleNamespace(workspaces=store, store=SimpleNamespace(), data_root=root,
                                    _runs={'work': worker}, autonomy_allowed=lambda _: False))
mount = WorkerMount(store, 'unit', 'work')
(mount.path / 'extra.txt').write_bytes(b'unshared')
(mount.path / 'one.txt').write_bytes(b'edited')
rename, publish, snapshot = os.rename, projects.published, store.snapshot
def claim(src, dst, **kw):
    rename(src, dst, **kw)
    if point == 'claimed' and Path(dst).name.startswith('.prior-'):
        os._exit(73)
def register(*args):
    if point == 'installed':
        os._exit(73)
    publish(*args)
    if point == 'registered':
        os._exit(73)
def commit(*args, **kw):
    result = snapshot(*args, **kw)
    if point == 'committed':
        os._exit(73)
    return result
os.rename, projects.published, store.snapshot = claim, register, commit
mount.publish(lambda: None)
"""
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script,
                                 str(self.root), point], cwd=Path(__file__).resolve().parents[1], timeout=30)
        self.assertEqual(result.returncode, 73)

    def assert_rolled_back(self):
        store = self.open_store()
        mount = WorkerMount(store, "unit", "ordinary")
        self.addCleanup(mount.discard)
        self.assertFalse((mount.path / "extra.txt").exists())
        self.assertEqual((mount.path / "one.txt").read_bytes(), b"original")
        self.assertFalse(self.addition.exists())
        self.assertEqual(self.original.read_bytes(), b"original")
        self.assertEqual(self.unknown.read_bytes(), b"keep")
        self.assertFalse(store.versions("unit", "extra.txt"))
        self.assertEqual(list(self.base.glob(".prior-*")), [self.unknown])
        self.assertFalse(list(self.base.glob(".output-*")))

    def test_crash_after_prior_rename(self):
        self.interrupt("claimed")
        self.assertFalse(self.original.exists())
        self.assert_rolled_back()

    def test_crash_before_growth_registration(self):
        self.interrupt("installed")
        self.assertEqual(self.addition.read_bytes(), b"unshared")
        self.assert_rolled_back()

    def test_crash_after_registration_before_commit(self):
        self.interrupt("registered")
        self.assert_rolled_back()

    def test_runtime_startup_recovers_before_any_mount(self):
        self.interrupt("registered")
        app = SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(agent={})))
        runtime = AgentRuntime(app, root=self.root.parents[1], profile_loader=lambda _: {})
        try:
            self.assertEqual(self.original.read_bytes(), b"original")
            self.assertFalse(self.addition.exists())
            self.assertFalse(runtime.projects.db.outputs("unit"))
        finally:
            asyncio.run(runtime.close())

    def test_second_store_waits_for_live_publication(self):
        writer, reader = self.open_store(), self.open_store()
        writer.projects.rt._runs["work"] = SimpleNamespace(profile_id="unit", project=("trial", 1, 0))
        mount = WorkerMount(writer, "unit", "work")
        self.addCleanup(mount.discard)
        (mount.path / "extra.txt").write_bytes(b"unshared")
        entered, release, attempted = threading.Event(), threading.Event(), threading.Event()
        publish = writer.projects.published

        def pause(*args):
            entered.set()
            self.assertTrue(release.wait(8))
            publish(*args)

        def copy():
            attempted.set()
            return WorkerMount(reader, "unit", "ordinary")

        with patch.object(writer.projects, "published", pause), ThreadPoolExecutor(2) as pool:
            job = pool.submit(mount.publish, lambda: None)
            try:
                self.assertTrue(entered.wait(5))
                view = pool.submit(copy)
                self.assertTrue(attempted.wait(3))
                with self.assertRaises(TimeoutError):
                    view.result(timeout=0.2)
            finally:
                release.set()
            job.result(timeout=5)
            ordinary = view.result(timeout=5)
            self.addCleanup(ordinary.discard)
            self.assertFalse((ordinary.path / "extra.txt").exists())
            self.assertEqual(self.addition.read_bytes(), b"unshared")

    def test_undo_preserves_previous_growth_binding(self):
        db = self.open_store().projects.db
        db.record_outputs("unit", "trial", "earlier", {"one.txt": "a" * 64})
        self.interrupt("registered")
        WorkerMount.recover(self.open_store())
        self.assertEqual(db.outputs("unit"), {("trial", "one.txt"): ("earlier", "a" * 64)})
        self.assertEqual(self.original.read_bytes(), b"original")

    def test_recovery_itself_can_be_interrupted(self):
        self.interrupt("installed")
        move = worker_mount._move

        def stop_after_restore(*args):
            move(*args)
            raise OSError("recovery interrupted")

        with patch("src.agent.worker_mount._move", stop_after_restore), self.assertRaises(OSError):
            WorkerMount.recover(self.open_store())
        self.assert_rolled_back()

    def test_crash_after_commit_only_finishes_cleanup(self):
        self.interrupt("committed")
        store = self.open_store()
        mount = WorkerMount(store, "unit", "ordinary")
        self.addCleanup(mount.discard)
        self.assertFalse((mount.path / "extra.txt").exists())
        self.assertFalse((mount.path / "one.txt").exists())
        self.assertEqual(self.addition.read_bytes(), b"unshared")
        self.assertEqual(self.original.read_bytes(), b"edited")
        self.assertEqual(list(self.base.glob(".prior-*")), [self.unknown])

    def test_replacement_blocks_mount_and_preserves_both_files(self):
        self.interrupt("installed")
        self.original.write_bytes(b"edited by owner")
        with self.assertRaises(WorkspaceChangedError):
            WorkerMount(self.open_store(), "unit", "ordinary")
        self.assertEqual(self.original.read_bytes(), b"edited by owner")
        self.assertTrue(any(p.read_bytes() == b"original" for p in self.base.glob(".prior-*")))

    def test_displaced_output_cannot_reappear_as_an_ordinary_file(self):
        self.interrupt("installed")
        moved = self.addition.rename(self.base / "different.txt")
        with self.assertRaises(WorkspaceChangedError):
            WorkerMount(self.open_store(), "unit", "ordinary")
        self.assertEqual(moved.read_bytes(), b"unshared")
        moved.rename(self.addition)
        self.assert_rolled_back()

    def test_missing_growth_receipt_blocks_committed_recovery(self):
        self.interrupt("committed")
        store = self.open_store()
        with store.projects.db.write() as db:
            db.execute("DELETE FROM project_output WHERE path='extra.txt'")
        with self.assertRaises(WorkspaceChangedError):
            WorkerMount(store, "unit", "ordinary")
        self.assertEqual(self.addition.read_bytes(), b"unshared")


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.getenv("WORKER_TEST_ROOT"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        preset = dict(base_url="http://fixture.invalid/v1", model="fixture")
        self.options = dict(enabled=True, workspace_enabled=True, code_enabled=True)
        config = SimpleNamespace(agent=self.options, get_active_llm_preset=lambda: preset)
        self.version = SimpleNamespace(profile_instance="unit-a")
        state = SimpleNamespace(config=config, memory_managers={
            "unit": SimpleNamespace(engine_version=self.version)})
        self.runtime = AgentRuntime(SimpleNamespace(state=state), root=self.root, profile_loader=lambda _: {})
        self.addAsyncCleanup(self.runtime.close)
        self.run = self.runtime.prepare(SimpleNamespace(id="unit", profile_id="unit"),
            [dict(role="system", content="Fixture"), dict(role="user", content="Inspect")], preset)
        self.store = self.runtime.workspaces
        self.base = self.store.directory("unit")
        self.file = self.base / "one.txt"
        self.file.write_bytes(b"alpha")
        self.policy = self.store.policy
        self.grant = self.policy.create("unit", "unit-a", "job", {"tag": "sealed-marker"},
                                        write_fields=["tag"])
        self.original = self.policy.root / (self.grant.file_id + ".json")

    def start(self):
        command = self.runtime._command(self.run)
        spec, = [arg for arg in command if arg.endswith(",target=/workspace")]
        self.assertEqual("readonly" in spec.split(","), self.run.worker_mount.partial)
        view = Path(spec.split("source=")[1].split(",")[0])
        self.assertNotEqual(view, self.base)
        self.assertFalse(view.is_relative_to(self.base))
        return view

    async def finish(self, kind="completed"):
        await self.runtime._publish(self.run, {"type": kind})
        return self.runtime.store.get_run(self.run.id)["state"]

    async def test_filtered_copy_delta_and_versions(self):
        (self.base / ".secret").write_bytes(b"unlisted")
        os.link(self.original, self.base / "alias")
        view = self.start()
        self.assertEqual([p.name for p in view.iterdir()], ["one.txt"])
        self.assertFalse(self.file.samefile(view / "one.txt"))
        (view / "one.txt").write_bytes(b"bravo")
        (view / "new").mkdir()
        (view / "new/out").write_bytes(b"output")
        (view / ".unknown").write_bytes(b"ignore")
        self.assertEqual(self.file.read_bytes(), b"alpha")
        self.assertEqual(await self.finish(), "completed")
        self.assertEqual(self.file.read_bytes(), b"bravo")
        self.assertEqual((self.base / "new/out").read_bytes(), b"output")
        self.assertFalse((self.base / ".unknown").exists())
        self.assertFalse(view.exists())
        self.assertEqual({r["path"] for r in self.run.artifacts}, {"one.txt", "new/out"})
        self.assertEqual(len(self.store.versions("unit", "one.txt")), 2)

    async def test_same_length_manual_edit_with_preserved_mtime_wins(self):
        view = self.start()
        stamp = self.file.stat()
        self.file.write_bytes(b"local")
        os.utime(self.file, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        (view / "one.txt").write_bytes(b"other")
        self.assertEqual(await self.finish(), "failed")
        self.assertEqual(self.file.read_bytes(), b"local")
        self.assertFalse(view.exists())

    async def test_restore_and_upload_not_replaced_by_stale_copy(self):
        version = self.store.snapshot("unit", "saved")
        self.store.write_file("unit", "one.txt", b"new")
        view = self.start()
        self.store.restore("unit", "one.txt", version)
        self.store.write_file("unit", "two.txt", b"upload")
        (view / "one.txt").write_bytes(b"edit")
        (view / "two.txt").write_bytes(b"insert")
        self.assertEqual(await self.finish(), "failed")
        self.assertEqual(self.file.read_bytes(), b"alpha")
        self.assertEqual((self.base / "two.txt").read_bytes(), b"upload")

    async def test_conflict_on_second_target_rolls_back_first_edit(self):
        view = self.start()
        (view / "one.txt").write_bytes(b"edited")
        (view / "two.txt").write_bytes(b"worker")
        self.store.write_file("unit", "two.txt", b"uploaded")
        self.assertEqual(await self.finish(), "failed")
        self.assertEqual(self.file.read_bytes(), b"alpha")
        self.assertEqual((self.base / "two.txt").read_bytes(), b"uploaded")
        self.assertFalse(list(self.base.glob(".prior-*")))
        self.assertFalse(list(self.base.glob(".output-*")))

    async def test_relocated_protected_file_cannot_be_replaced(self):
        moved = self.original.rename(self.base / "entry")
        view = self.start()
        self.assertFalse((view / "entry").exists())
        (view / "entry").write_bytes(b"bad")
        self.assertEqual(await self.finish(), "failed")
        self.assertIn("choose a new filename", self.runtime.store.get_run(self.run.id)["error"])
        self.assertFalse(self.run.artifacts)
        self.assertIn(b"sealed-marker", moved.read_bytes())

    async def discard(self, kind, expected):
        view = self.start()
        (view / "one.txt").write_bytes(b"bad")
        self.assertEqual(await self.finish(kind), expected)
        self.assertFalse(view.exists())
        self.assertEqual(self.file.read_bytes(), b"alpha")
        self.assertFalse(self.run.artifacts)

    async def test_failure(self):
        await self.discard("failed", "failed")

    async def test_cancel(self):
        self.run.cancel_requested = True
        await self.discard("completed", "cancelled")

    async def test_revoked(self):
        view = self.start()
        (view / "one.txt").write_bytes(b"bad")
        self.options.update(workspace_enabled=False, code_enabled=False)
        self.assertEqual(await self.finish(), "cancelled")
        self.assertEqual(self.file.read_bytes(), b"alpha")
        self.assertFalse(view.exists())

    async def test_new_instance(self):
        view = self.start()
        (view / "one.txt").write_bytes(b"bad")
        self.version.profile_instance = "unit-b"
        self.assertEqual(await self.finish(), "cancelled")
        self.assertEqual(self.file.read_bytes(), b"alpha")

    async def test_revocation_during_after_snapshot_rolls_back_versions_and_files(self):
        view = self.start()
        (view / "one.txt").write_bytes(b"updated")
        (view / "two.txt").write_bytes(b"added")
        read = self.store.read_bytes

        def revoke(profile, name):
            data = read(profile, name)
            if name == "two.txt":
                self.options["enabled"] = False
            return data

        with patch.object(self.store, "read_bytes", revoke):
            self.assertEqual(await self.finish(), "cancelled")
        self.assertEqual(self.file.read_bytes(), b"alpha")
        self.assertFalse((self.base / "two.txt").exists())
        self.assertFalse(self.store.versions("unit", "two.txt"))
        self.assertEqual(len(self.store.versions("unit", "one.txt")), 1)

    async def test_interrupted_commit_and_unknown_neighbor(self):
        rename = os.replace
        def stop(*args, **kwargs):
            rename(*args, **kwargs)
            raise OSError("interrupted")

        with patch("os.replace", stop), self.assertRaises(OSError):
            self.policy.update(self.grant, {"tag": "candidate"})
        orphan, = set(self.policy.root.iterdir()) - {self.original}
        unknown = self.policy.root / ".pending-other"
        unknown.write_bytes(b"unknown")
        with patch("src.agent.workspace_policy.time.time", return_value=time.time() + 172800):
            self.assertEqual(self.policy.reap_orphans(), 1)
        self.assertFalse(orphan.exists())
        self.assertEqual(unknown.read_bytes(), b"unknown")
        self.assertIn(b"sealed-marker", self.original.read_bytes())

    async def test_recover_only_marked_view_after_failed_container_cleanup(self):
        view = self.start()
        sibling = view.parent / "other"
        sibling.mkdir()
        (sibling / "keep").write_bytes(b"unknown")
        self.run.cleanup_failed = True
        self.assertEqual(await self.finish("failed"), "failed")
        self.assertTrue(view.exists())
        with patch("src.agent.runtime.subprocess.run", return_value=SimpleNamespace(returncode=0)):
            self.runtime._recover_cleanup("unit")
        self.assertFalse(view.exists())
        self.assertTrue((sibling / "keep").exists())

    async def start_autonomous_workspace(self):
        await self.finish("cancelled")
        self.options["autonomy_enabled"] = True
        session = SimpleNamespace(id="unit", profile_id="unit")
        self.runtime.app.state.session_manager = SimpleNamespace(get_current=lambda: session)
        self.run = self.runtime.prepare(session, [dict(role="system", content="Fixture"),
            dict(role="user", content="Organize")], self.runtime.tool_model_preset(), origin="reflection")
        return self.start()

    def autonomous_receipt(self):
        results = [row["payload"]["result"] for row in self.runtime.reflection_results("unit")
                   if "outcome" in row["payload"]["result"]]
        self.assertEqual(len(results), 1)
        return results[0]

    async def test_reflection_rejected_move_drops_worker_success(self):
        view = await self.start_autonomous_workspace()
        (view / "one.txt").rename(view / "two.txt")
        await self.runtime._publish(self.run, {"type": "reply_delta", "text": "Moved successfully"})
        self.assertEqual(await self.finish(), "failed")
        receipt = self.autonomous_receipt()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("rename", receipt["error"])
        self.assertEqual(receipt["outcome"]["artifacts"], [])
        self.assertFalse(receipt["outcome"].get("summary"))
        self.assertEqual(self.file.read_bytes(), b"alpha")
        self.assertFalse((self.base / "two.txt").exists())

    async def test_reflection_failed_links_keep_published_file_only(self):
        view = await self.start_autonomous_workspace()
        (view / "one.txt").write_bytes(b"revised")
        self.run.file_effects["one.txt"] = {}
        await self.runtime._publish(self.run, {"type": "reply_delta", "text": "All links saved"})
        with patch("src.agent.file_effects.apply", side_effect=ValueError("link failed")):
            self.assertEqual(await self.finish(), "failed")
        receipt = self.autonomous_receipt()
        self.assertIn("Files published", receipt["error"])
        self.assertEqual([a["path"] for a in receipt["outcome"]["artifacts"]], ["one.txt"])
        self.assertEqual(self.file.read_bytes(), b"revised")
        self.assertFalse(receipt["outcome"].get("summary"))

    async def test_entry_budget_rejects_merged_tree_before_staging(self):
        for n in range(3):
            (self.base / f"empty{n}").mkdir()
        with patch("src.agent.workspace.MAX_ENTRIES", 5):
            view = self.start()
            (view / "one.txt").write_bytes(b"edit")
            (view / "new").mkdir()
            (view / "new/two.txt").write_bytes(b"extra")
            self.assertEqual(await self.finish(), "failed")
            self.assertIn("exceeds limits", self.runtime.store.get_run(self.run.id)["error"])
            self.assertFalse(self.run.artifacts)
            self.assertEqual(self.file.read_bytes(), b"alpha")
            self.assertFalse((self.base / "new").exists())
            self.assertFalse(self.store.inventory("unit")["truncated"])

    async def test_entry_added_after_preflight_rolls_back_worker_files_only(self):
        with patch("src.agent.workspace.MAX_ENTRIES", 2):
            view = self.start()
            (view / "one.txt").write_bytes(b"edited")
            (view / "two.txt").write_bytes(b"added")
            snapshot = self.store.snapshot

            def concurrent_addition(*args, **kwargs):
                (self.base / "outside-edit").mkdir()
                return snapshot(*args, **kwargs)

            with patch.object(self.store, "snapshot", side_effect=concurrent_addition):
                self.assertEqual(await self.finish(), "failed")
            self.assertTrue((self.base / "outside-edit").is_dir())
            self.assertEqual(self.file.read_bytes(), b"alpha")
            self.assertFalse((self.base / "two.txt").exists())
            self.assertFalse(self.store.versions("unit", "two.txt"))
            self.assertFalse(self.run.artifacts)
            self.assertFalse(self.store.inventory("unit")["truncated"])

    async def test_exact_entry_budget_counts_shared_parent_once_and_ignores_rollback_copy(self):
        (self.base / "empty").mkdir()
        with patch("src.agent.workspace.MAX_ENTRIES", 5):
            view = self.start()
            (view / "one.txt").write_bytes(b"edit")
            (view / "shared").mkdir()
            for name in ("a", "b"):
                (view / "shared" / name).write_bytes(b"result")
            self.assertEqual(await self.finish(), "completed")
            self.assertFalse(self.run.workspace_warning)
            self.assertEqual({a["path"] for a in self.run.artifacts}, {"one.txt", "shared/a", "shared/b"})
            self.assertFalse(self.store.inventory("unit")["truncated"])
            self.assertTrue(self.store.versions("unit", "shared/a")[0]["snapshot_complete"])

    async def test_delete_rejects_entire_publication(self):
        view = self.start()
        (view / "one.txt").unlink()
        (view / ".unknown").write_bytes(b"hidden")
        (view / "new.txt").write_bytes(b"ordinary")
        self.assertEqual(await self.finish(), "failed")
        self.assertIn("delete", self.runtime.store.get_run(self.run.id)["error"])
        self.assertEqual(self.file.read_bytes(), b"alpha")
        self.assertFalse((self.base / "new.txt").exists())
        self.assertFalse((self.base / ".unknown").exists())
        self.assertFalse(self.run.artifacts)

    async def test_move_cannot_publish_as_copy(self):
        view = self.start()
        (view / "sorted").mkdir()
        (view / "one.txt").rename(view / "sorted/two.txt")
        await self.runtime._publish(self.run, {"type": "reply_delta", "text": "Moved successfully"})
        self.assertEqual(await self.finish(), "failed")
        event = (await self.run.queue.get())["agent_event"]
        self.assertEqual(event["type"], "failed")
        self.assertIn("rename", event["error"])
        from src.agent.projection import reply_evidence
        row = self.runtime.store.get_run(self.run.id)
        evidence = reply_evidence(self.run, row, self.runtime.store.task_context("unit", self.run.id),
                                  screen_allowed=False)
        self.assertEqual(evidence["error"], event["error"])
        self.assertNotIn("worker_conclusion", evidence)
        self.assertFalse((self.base / "sorted").exists())
        self.assertEqual(self.file.read_bytes(), b"alpha")

    async def test_501_files_allow_read_only_and_manual_recovery(self):
        for n in range(500):
            (self.base / f"{n}.txt").write_bytes(b"item")
        view = self.start()
        self.assertEqual(len(list(view.iterdir())), 500)
        self.assertTrue(self.run.worker_mount.partial)
        self.assertEqual(await self.finish(), "completed")
        result = self.runtime.store.get_run(self.run.id)["events"][-1]["result"]
        self.assertIn("500", result["workspace_warning"])
        self.assertIn("read-only", result["workspace_warning"])
        self.assertFalse(result["artifacts"])
        with self.assertRaisesRegex(ValueError, "move"):
            self.store.write_file("unit", "one.txt", b"fixed")
        (self.base / "499.txt").rename(self.root / "archived.txt")
        self.store.write_file("unit", "one.txt", b"fixed")
        self.assertEqual(self.file.read_bytes(), b"fixed")

    async def test_partial_view_cannot_publish_an_edit(self):
        with patch("src.agent.workspace.MAX_FILES", 1):
            (self.base / "two.txt").write_bytes(b"other")
            view = self.start()
            next(view.iterdir()).write_bytes(b"bad")
            self.assertEqual(await self.finish(), "failed")
            self.assertIn("move", self.runtime.store.get_run(self.run.id)["error"])
            self.assertEqual(self.file.read_bytes(), b"alpha")
            self.assertEqual((self.base / "two.txt").read_bytes(), b"other")

    async def test_depth_limit_allows_non_file_task(self):
        (self.base / "deep").mkdir()
        (self.base / "deep/item").write_bytes(b"keep")
        with patch("src.agent.workspace.MAX_DEPTH", 1):
            view = self.start()
            self.assertFalse((view / "deep").exists())
            self.assertEqual(await self.finish(), "completed")
            self.assertIn("shorten", self.run.workspace_warning)
        self.assertEqual((self.base / "deep/item").read_bytes(), b"keep")

    async def test_oversize_omission_allows_read_only(self):
        (self.base / "large").write_bytes(b"oversize")
        with patch("src.agent.workspace.MAX_FILE_BYTES", 5):
            view = self.start()
            self.assertFalse((view / "large").exists())
            self.assertEqual((view / "one.txt").read_bytes(), b"alpha")
            self.assertEqual(await self.finish(), "completed")
            self.assertIn("incomplete", self.run.workspace_warning)
        self.assertEqual((self.base / "large").read_bytes(), b"oversize")

    async def test_oversized_output_cannot_publish_other_changes(self):
        view = self.start()
        (view / "one.txt").write_bytes(b"edit")
        (view / "large").write_bytes(b"oversize")
        with patch("src.agent.workspace.MAX_FILE_BYTES", 5):
            self.assertEqual(await self.finish(), "failed")
        self.assertIn("smaller", self.runtime.store.get_run(self.run.id)["error"])
        self.assertEqual(self.file.read_bytes(), b"alpha")
        self.assertFalse((self.base / "large").exists())

    @unittest.skipUnless(shutil.which("node"), "requires Node for the shipped Vue task card")
    async def test_workspace_notices_reach_vue(self):
        import httpx
        from fastapi import FastAPI
        from src.api import agent, workspace

        session = SimpleNamespace(id="unit", profile_id="unit")
        app = FastAPI()
        app.state.agent_runtime = self.runtime
        app.state.session_manager = SimpleNamespace(get_by_id=lambda _: session)
        app.include_router(agent.router)
        app.include_router(workspace.router)
        events = []
        view = self.start()
        (view / "one.txt").rename(view / "two.txt")
        self.assertEqual(await self.finish(), "failed")
        events.append((await self.run.queue.get())["agent_event"])

        def next_view():
            self.run = self.runtime.prepare(session, [dict(role="system", content="Fixture"),
                dict(role="user", content="Inspect")], self.runtime.tool_model_preset())
            return self.start()

        moved = self.original.rename(self.base / "protected.json")
        (next_view() / moved.name).write_bytes(b"bad")
        self.assertEqual(await self.finish(), "failed")
        self.assertIn(b"sealed-marker", moved.read_bytes())
        events.append((await self.run.queue.get())["agent_event"])
        version = self.store.snapshot("unit", "fixture")
        for n in range(500):
            (self.base / f"{n}.txt").write_bytes(b"item")
        next_view()
        self.assertEqual(await self.finish(), "completed")
        events.append((await self.run.queue.get())["agent_event"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver/api/agent/") as client:
            runs = await client.get("runs", params={"profile_id": "unit"})
            files = await client.get("workspace/files", params={"profile_id": "unit"})
            upload = await client.post("workspace/upload", data={"profile_id": "unit"},
                                       files={"file": ("new.txt", b"new")})
            restore = await client.post("workspace/restore", json=dict(
                profile_id="unit", path="one.txt", version_id=version))
            self.assertEqual([r.status_code for r in (runs, files, upload, restore)], [200, 200, 413, 413])
        payload = dict(events=events, runs=runs.json(), files=files.json(),
                       upload=upload.json(), restore=restore.json())
        fixture = self.root / "workspace-ui.json"
        fixture.write_text(json.dumps(payload), encoding="utf-8")
        check = subprocess.run(["node", "--test", "--test-name-pattern=workspace wire",
                                "tests/agent-workspace-ui.test.js"],
                               cwd=Path(__file__).resolve().parents[1], capture_output=True,
                               env={**os.environ, "WORKSPACE_UI_FIXTURE": str(fixture)},
                               encoding="utf-8", timeout=30)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("workspace wire", check.stdout)

    async def test_reap_only_stale_verified_orphans(self):
        with patch("os.unlink", side_effect=PermissionError):
            grant = self.policy.update(self.grant, {"tag": "revised"})
        unknown = self.policy.root / ("a" * 32 + ".json")
        unknown.write_bytes(b"unknown")
        self.assertEqual(self.policy.reap_orphans(), 0)
        with patch("src.agent.workspace_policy.time.time", return_value=time.time() + 172800):
            reopened = WorkspaceStore(self.store.root).policy
        self.assertFalse(self.original.exists())
        self.assertEqual(unknown.read_bytes(), b"unknown")
        self.assertEqual(reopened.export("unit", "unit-a", grant.file_id), {"tag": "revised"})
        self.assertEqual(len(reopened.protected_ids()), 1)

    async def test_altered_orphan_remains_protected(self):
        with patch("os.unlink", side_effect=PermissionError):
            self.policy.update(self.grant, {"tag": "revised"})
        self.original.write_bytes(b"changed")
        with patch("src.agent.workspace_policy.time.time", return_value=time.time() + 172800):
            self.assertEqual(self.policy.reap_orphans(), 0)
        self.assertIn(self.policy.identity(self.original.stat()), self.policy.protected_ids())

    @unittest.skipUnless(os.getenv("WORKER_TEST_ROOT"), "requires disposable root and local rc2 image")
    async def test_real_offline_worker(self):
        await self.offline_worker(partial=False)

    @unittest.skipUnless(os.getenv("WORKER_TEST_ROOT"), "requires disposable root and local rc2 image")
    async def test_real_offline_partial_mount_is_read_only(self):
        (self.base / "deep").mkdir()
        with patch("src.agent.workspace.MAX_DEPTH", 1):
            await self.offline_worker(partial=True)

    async def offline_worker(self, *, partial):
        runtime = self.runtime
        bundle = self.root / "bundle"
        bundle.mkdir()
        for name in ("worker.py", "agent.mjs", "controls.mjs", "history.mjs",
                     "native-access.mjs", "prompt-context.mjs"):
            shutil.copyfile(runtime.bundle_root / name, bundle / name)
        runtime.bundle_root = bundle
        (self.base / ".hidden").write_bytes(b"sealed-marker")
        moved = self.original.rename(self.base / "protected.json")
        wires = []
        command = runtime._command

        def isolated(run):
            args = command(run)
            self.assertIn("--pull=never", args)
            self.assertIn("--rm", args)
            self.assertEqual(args[args.index("--network") + 1], "none")
            for i, arg in enumerate(args):
                if arg == "--mount":
                    path = Path(args[i+1].split("source=")[1].split(",")[0]).resolve()
                    self.assertTrue(path.is_relative_to(self.root))
                    self.assertFalse(path == self.base or moved.is_relative_to(path))
            return args

        async def model(message, respond):
            wires.append(json.dumps(message["body"]["messages"]))
            if len(wires) == 1:
                args = {"description": "Inspect synthetic mount",
                        "command": "ls -A; cat one.txt; cat .hidden protected.json 2>/dev/null; "
                                   "if (printf result > result.txt) 2>/dev/null; then printf witness; "
                                   "else printf blocked; fi"}
                delta = dict(role="assistant", tool_calls=[dict(index=0, id="probe", type="function",
                    function=dict(name="bash", arguments=json.dumps(args)))])
            else:
                delta = dict(role="assistant", content="done")
            await respond("start", status=200, content_type="text/event-stream")
            for data, reason in ((delta, None), ({}, "tool_calls" if len(wires) == 1 else "stop")):
                body = dict(id="fixture", object="chat.completion.chunk", created=1, model="fixture",
                            choices=[dict(index=0, delta=data, finish_reason=reason)])
                await respond("chunk", data=("data: " + json.dumps(body) + "\n\n").encode())
            await respond("chunk", data=b"data: [DONE]\n\n")
            await respond("end")

        with (patch.object(runtime, "_command", isolated),
              patch.object(runtime, "status", AsyncMock(return_value={"available": True})),
              patch.object(self.run.gateway, "relay", model)):
            events = [e["agent_event"] async for e in runtime.stream(self.run)]
        self.assertEqual(events[-1]["type"], "completed", (events[-1], self.run.diagnostics))
        self.assertEqual(len(wires), 2)
        self.assertIn("alphablocked" if partial else "alphawitness", wires[-1])
        self.assertNotIn("sealed-marker", "".join(wires))
        self.assertIn(b"sealed-marker", moved.read_bytes())
        if partial:
            self.assertIn("partial, read-only view", wires[0])
            self.assertIn("read-only", events[-1]["workspace_warning"])
            self.assertFalse((self.base / "result.txt").exists())
        else:
            self.assertEqual((self.base / "result.txt").read_bytes(), b"result")
