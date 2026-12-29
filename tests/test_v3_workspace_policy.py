"""Offline R01 contract. Only synthetic records in temporary host storage."""
import asyncio
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
import httpx

from src.agent import pinned_recall, workspace_policy
from src.agent.context import build_turn_context
from src.agent.runtime import AgentRuntime
from src.agent.workspace import WorkspaceChangedError, WorkspaceStore
from src.agent.workspace_catalog import WorkspaceCatalog
from src.api.workspace import router


class WorkspacePolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = WorkspaceStore(self.root / "host", profiles_root=self.root / "profiles")
        self.policy = self.store.policy
        self.grant = self.policy.create("unit", "instance-a", "job-a",
                                        {"count": 2, "label": "quartz"},
                                        read_fields={"count"}, write_fields={"count"})
        self.original = self.policy.root / (self.grant.file_id + ".json")
        self.digest = hashlib.sha256(self.original.read_bytes()).digest()
        self.mount = self.store.directory("unit")
        self.catalog = WorkspaceCatalog(self.root / "profiles", self.store)
        self.runtime = SimpleNamespace(
            workspaces=self.store, catalog=self.catalog, _runs={}, _state_lock=threading.RLock(),
            tools_allowed=lambda _: True, access_for=lambda _: {"workspace_enabled": True},
            bundle_root=self.root / "bundle", data_root=self.root / "runtime")

    def reopen(self):
        return WorkspaceStore(self.root / "host", profiles_root=self.root / "profiles").policy

    def assert_preserved(self, path):
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), self.digest)
        self.assertFalse(list(self.policy.root.glob(".pending-*")))

    def test_separate_mount_and_revocation(self):
        mount = self.store.directory("unit")
        self.store.write_file("unit", "plain.txt", b"sample")
        self.assertEqual([p.name for p in mount.iterdir()], ["plain.txt"])
        self.assertEqual(self.policy.read(self.grant), {"count": 2})
        self.policy.revoke(self.grant)
        with self.assertRaises(PermissionError):
            self.policy.read(self.grant)
        with self.assertRaises(PermissionError):
            self.policy.update(self.grant, {"count": 3})
        self.assertEqual(self.policy.export("unit", "instance-a", self.grant.file_id),
                         {"count": 2, "label": "quartz"})

    def test_grant_scope_fields_version_and_restart(self):
        for change in (dict(profile_id="other"), dict(profile_instance="instance-b"),
                       dict(commitment_id="job-b"), dict(file_id="0"*32), dict(epoch=2)):
            grant = replace(self.grant, **change)
            with self.subTest(change=change), self.assertRaises(PermissionError):
                self.policy.read(grant)
            with self.assertRaises(PermissionError):
                self.policy.update(grant, {"count": 4})
        with self.assertRaises(PermissionError):
            self.policy.update(self.grant, {"count": 3, "label": "mica"})
        with self.assertRaises(PermissionError):
            self.policy.export("unit", "instance-b", self.grant.file_id)
        self.assert_preserved(self.original)
        current = self.policy.update(self.grant, {"count": 5})
        other = self.reopen()
        self.assertEqual(other.read(current), {"count": 5})
        with self.assertRaises(WorkspaceChangedError):
            other.update(self.grant, {"count": 6})
        other.revoke(self.grant)
        with self.assertRaises(PermissionError):
            self.reopen().read(current)
        self.assertEqual(other.export("unit", "instance-a", current.file_id),
                         {"count": 5, "label": "quartz"})

    def test_write_only_and_read_only(self):
        grant = self.policy.create("unit", "instance-a", "job-b", {"x": 1}, write_fields={"x"})
        with self.assertRaises(PermissionError):
            self.policy.read(grant)
        self.policy.update(grant, {"x": 7})
        self.assertEqual(self.policy.export("unit", "instance-a", grant.file_id), {"x": 7})
        read = self.policy.create("unit", "instance-a", "job-c", {"x": 8}, read_fields={"x"})
        with self.assertRaises(PermissionError):
            self.policy.update(read, {"x": 9})
        self.assertEqual(self.policy.read(read), {"x": 8})

    def test_revoke_after_read_before_return(self):
        load = self.policy._load
        other = self.reopen()

        def withdraw(row):
            record = load(row)
            other.revoke(self.grant)
            return record

        with patch.object(self.policy, "_load", side_effect=withdraw), self.assertRaises(PermissionError):
            self.policy.read(self.grant)
        self.assert_preserved(self.original)

    def test_revoke_during_staging_across_stores(self):
        other = self.reopen()
        with patch("os.fsync", side_effect=lambda _: other.revoke(self.grant)), self.assertRaises(PermissionError):
            self.policy.update(self.grant, {"count": 6})
        self.assert_preserved(self.original)

    def test_same_bytes_different_file_during_staging(self):
        saved = self.policy.root / "saved"

        def swap(_):
            self.original.rename(saved)
            self.original.write_bytes(saved.read_bytes())

        with patch("os.fsync", side_effect=swap), self.assertRaises(WorkspaceChangedError):
            self.policy.update(self.grant, {"count": 6})
        self.assert_preserved(self.original)
        self.assert_preserved(saved)

    def test_external_edit_and_replace_failure(self):
        with patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            self.policy.update(self.grant, {"count": 6})
        self.assert_preserved(self.original)
        self.original.write_bytes(b'{"count": 9}')
        with self.assertRaises(WorkspaceChangedError):
            self.policy.update(self.grant, {"count": 6})
        self.assertEqual(self.original.read_bytes(), b'{"count": 9}')

    def assert_recoverable(self, grant, count):
        other = self.reopen()
        self.assertEqual(other.export("unit", "instance-a", grant.file_id),
                         {"count": count, "label": "quartz"})
        self.assertEqual(other.read(grant), {"count": count})
        self.assertTrue(all(other.identity(path.stat()) in other.protected_ids()
                            for path in other.root.iterdir()))
        current = other.update(grant, {"count": 9})
        self.assertEqual(self.reopen().read(current), {"count": 9})

    def test_denied_sqlite_commit_keeps_last_committed_version(self):
        current = self.policy.update(self.grant, {"count": 3})
        database = self.store._database
        denied = []

        @contextmanager
        def fail_commit():
            with database() as db:
                publishing = False

                def authorize(action, table, column, *_):
                    nonlocal publishing
                    if action == sqlite3.SQLITE_UPDATE and table == "managed_files":
                        publishing = True
                    if publishing and action == sqlite3.SQLITE_TRANSACTION and table == "COMMIT":
                        denied.append(table)
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                db.set_authorizer(authorize)
                yield db

        with patch.object(self.store, "_database", fail_commit), self.assertRaises(sqlite3.DatabaseError):
            self.policy.update(current, {"count": 4})
        self.assertEqual(denied, ["COMMIT"])
        self.assert_recoverable(current, 3)

    def test_process_exit_after_replace_preserves_export_on_restart(self):
        # Exit without context manager cleanup immediately after the real rename.
        script = """
import os, sys
from src.agent.workspace import WorkspaceStore
from src.agent.workspace_policy import FileGrant
store = WorkspaceStore(sys.argv[1], profiles_root=sys.argv[2])
grant = FileGrant("unit", "instance-a", "job-a", sys.argv[3], 1, 1)
rename = os.replace
def interrupt(*args, **kwargs):
    rename(*args, **kwargs)
    os._exit(73)
os.replace = interrupt
store.policy.update(grant, {"count": 6})
"""
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script,
                                 str(self.store.root), str(self.store.profiles_root), self.grant.file_id],
                                cwd=Path(__file__).resolve().parents[1], timeout=20)
        self.assertEqual(result.returncode, 73)
        self.assert_recoverable(self.grant, 2)

    def test_busy_retired_version_stays_protected_after_successful_commit(self):
        with patch("os.unlink", side_effect=PermissionError):
            current = self.policy.update(self.grant, {"count": 8})
        moved = self.original.rename(self.mount / "old.md")
        other = self.reopen()
        self.assertEqual(other.read(current), {"count": 8})
        with self.assertRaises(ValueError):
            other.store.read_bytes("unit", moved.name)
        with self.assertRaises(ValueError):
            other.store.worker_directory("unit")

    def test_legacy_registry_upgrades_without_changing_grant(self):
        with self.store._database() as db:
            db.execute("ALTER TABLE managed_files DROP COLUMN blob_id")
        self.assert_recoverable(self.grant, 2)

    def test_snapshot_shares_connection_but_sees_new_protection(self):
        for i in range(12):
            (self.mount / f"{i:02}.txt").write_bytes(b"ordinary")
        with (patch("sqlite3.connect", wraps=sqlite3.connect) as connect,
              patch.object(self.store, "_migration_record", wraps=self.store._migration_record) as marker):
            snapshot = self.store.snapshot("unit", "batch")
            self.assertEqual(connect.call_count, 1)
            self.assertEqual(marker.call_count, 1)
        self.assertEqual(self.store.snapshot_manifest("unit", snapshot)["saved_files"], 12)
        other = self.reopen().store
        read = self.store.read_bytes

        def register_after_inventory(profile, path, **kwargs):
            if path == "01.txt":
                with other._database() as db:
                    db.execute("INSERT INTO managed_staging(identity) VALUES (?)",
                               (other.policy.identity((self.mount / path).stat()),))
            return read(profile, path, **kwargs)

        with patch.object(self.store, "read_bytes", side_effect=register_after_inventory):
            with self.assertRaises(ValueError):
                self.store.snapshot("unit", "race")
        self.assertEqual(len(self.store.versions("unit", "01.txt")), 1)

    def test_legacy_copy_cannot_reclassify_moved_original(self):
        legacy = WorkspaceStore(self.store.root).directory("other")
        moved = self.original.rename(legacy / "entry.md")
        with self.assertRaises(ValueError):
            self.store.directory("other")
        self.assert_preserved(moved)

    def test_ordinary_upload_target_swapped_during_write(self):
        moved = self.mount / "note.txt"
        moved.write_bytes(b"ordinary")
        with patch("os.fsync", side_effect=lambda _: os.replace(self.original, moved)):
            with self.assertRaises(ValueError):
                self.store.write_file("unit", moved.name, b"overwrite")
        self.assert_preserved(moved)
        self.assertFalse(list(self.mount.glob(".upload-*")))

    def test_staged_content_tampering_never_published(self):
        sync = os.fsync

        def changed(fd):
            os.write(fd, b"extra")
            sync(fd)

        with patch("os.fsync", side_effect=changed), self.assertRaises(WorkspaceChangedError):
            self.policy.update(self.grant, {"count": 7})
        self.assert_preserved(self.original)

    def test_staging_visible_before_first_byte_then_released_on_publish_or_safe_cleanup(self):
        other = self.reopen()
        fdopen = os.fdopen
        observed = []

        @contextmanager
        def inspect_write(fd, mode):
            with fdopen(fd, mode) as stream:
                if mode != "wb":
                    yield stream
                    return

                def write(data):
                    info = os.fstat(fd)
                    self.assertEqual(info.st_size, 0)
                    with self.assertRaises(ValueError):
                        other.check_ordinary(info)
                    observed.append(other.identity(info))
                    return stream.write(data)

                yield SimpleNamespace(write=write, flush=stream.flush, fileno=stream.fileno)

        with patch("os.fdopen", side_effect=inspect_write):
            current = self.policy.update(self.grant, {"count": 3})
            with patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
                self.policy.update(current, {"count": 4})
        self.assertEqual(len(observed), 2)
        self.assertEqual(other.protected_ids(), {observed[0]})
        with self.store._database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM managed_staging").fetchone()[0], 0)

    def test_moved_staging_is_protected_during_and_after_failed_publication(self):
        other = self.reopen().store
        moved = self.mount / "slot.md"
        self.store.write_file("unit", moved.name, b"ordinary")
        self.catalog.describe("unit", moved.name, pinned=True)
        original_open = workspace_policy._open_file

        def verify_blocked(store):
            with self.assertRaises(ValueError):
                store.read_bytes("unit", moved.name)
            self.assertEqual(store.list_files("unit"), [])
            with patch.object(pinned_recall, "_semantic", return_value={}):
                self.assertEqual(asyncio.run(pinned_recall.recall(self.runtime, "unit", "quartz")), "")
            with self.assertRaises(ValueError):
                store.worker_directory("unit")

        def displace(path, **kwargs):
            if path.name.startswith(".pending-"):
                # Windows permits rename after the writer closes its handle.
                os.replace(path, moved)
                self.assertIn(b"quartz", moved.read_bytes())
                verify_blocked(other)
            return original_open(path, **kwargs)

        for create in (False, True):
            with self.subTest(create=create):
                with patch.object(workspace_policy, "_open_file", side_effect=displace):
                    with self.assertRaises(FileNotFoundError):
                        if create:
                            self.policy.create("unit", "instance-a", "job-b", {"label": "quartz"})
                        else:
                            self.policy.update(self.grant, {"count": 7})
                verify_blocked(self.reopen().store)
                self.assert_preserved(self.original)

    def test_changes_cannot_gain_fields_while_loading(self):
        changes = {"count": 3}
        load = self.policy._load

        def mutate(row):
            changes["label"] = "mica"
            return load(row)

        with patch.object(self.policy, "_load", side_effect=mutate):
            self.policy.update(self.grant, changes)
        self.assertEqual(self.policy.export("unit", "instance-a", self.grant.file_id)["label"], "quartz")

    def test_concurrent_update_loses_to_new_version(self):
        other = self.reopen()
        sync = os.fsync
        winner = []

        def publish_first(fd):
            with patch("os.fsync", sync):
                winner.append(other.update(self.grant, {"count": 4}))
            sync(fd)

        with patch("os.fsync", side_effect=publish_first), self.assertRaises(WorkspaceChangedError):
            self.policy.update(self.grant, {"count": 3})
        self.assertEqual(self.policy.read(winner[0]), {"count": 4})
        self.assertFalse(list(self.policy.root.glob(".pending-*")))

    def test_mount_rechecks_new_staging_identity_during_traversal(self):
        scan = os.scandir
        moved = self.mount / "relocated.md"
        def on_scan(path):
            if not moved.exists():
                moved.touch()
                with self.store._database() as db:
                    db.execute("INSERT INTO managed_staging(identity) VALUES(?)",
                               (self.policy.identity(moved.stat()),))
                moved.write_text("test line", encoding="utf-8")
            return scan(path)
        with patch.object(os, "scandir", side_effect=on_scan):
            with self.assertRaises(ValueError):
                self.policy.check_mount(self.mount)

    def test_mount_command_and_hidden_hardlink(self):
        hidden = self.mount / ".hidden"
        hidden.mkdir()
        os.link(self.original, hidden / "copy")
        run = SimpleNamespace(id="dry", profile_id="unit", access={"workspace_enabled": True})
        command = AgentRuntime._command(self.runtime, run)
        mounts = [command[i+1] for i, part in enumerate(command) if part == "--mount"]
        self.assertNotIn(f"type=bind,source={self.mount},target=/workspace", mounts)
        self.assertIn(f"type=bind,source={run.worker_mount.path},target=/workspace", mounts)
        for spec in mounts:
            source = Path(spec.split("source=")[1].split(",")[0])
            self.assertFalse(self.original.is_relative_to(source))
        self.assertFalse((run.worker_mount.path / ".hidden").exists())
        with self.assertRaises(ValueError):
            self.policy.update(self.grant, {"count": 7})
        self.assert_preserved(self.original)

    def test_reserved_paths_and_renamed_original_after_revocation(self):
        rel = self.original.relative_to(self.store.root).as_posix()
        for path in (rel, rel.upper(), "../" + rel, str(self.original)):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.store.write_file("unit", path, b"overwrite")
            with self.assertRaises(ValueError):
                self.store.read_bytes("unit", path)
        self.store.write_file("unit", "slot.md", b"ordinary")
        self.catalog.describe("unit", "slot.md", pinned=True)
        version = self.store.snapshot("unit", "before")
        self.policy.revoke(self.grant)
        moved = self.mount / "slot.md"
        os.replace(self.original, moved)
        for operation in (self.store.read_bytes, self.store.read_file, self.catalog.describe):
            with self.assertRaises(ValueError):
                operation("unit", moved.name)
        with self.assertRaises(ValueError):
            self.store.restore("unit", moved.name, version)
        with self.assertRaises(ValueError):
            self.store.worker_directory("unit")
        self.assertEqual(self.catalog.context("unit"), "")
        after = self.store.snapshot("unit", "after")
        self.assertEqual(self.store.snapshot_manifest("unit", after)["saved_files"], 0)
        self.assert_preserved(moved)

    def test_pinned_request_rechecks_live_identity(self):
        self.store.write_file("unit", "slot.md", b"mineral ordinary")
        self.catalog.describe("unit", "slot.md", pinned=True)
        moved = self.mount / "slot.md"

        def swap(*_):
            os.replace(self.original, moved)
            return {}

        with patch.object(pinned_recall, "_semantic", return_value={}):
            self.assertIn("ordinary", asyncio.run(pinned_recall.recall(self.runtime, "unit", "mineral")))
        with patch.object(pinned_recall, "_semantic", side_effect=swap):
            excerpt = asyncio.run(pinned_recall.recall(self.runtime, "unit", "mineral"))
        self.assertEqual(excerpt, "")
        context = self.catalog.context("unit") + asyncio.run(pinned_recall.recall(self.runtime, "unit", "quartz"))
        for origin in ("user", "reflection"):
            request = build_turn_context(profile_id="unit", request_id="dry", context_revision=1,
                                         origin=origin, messages=[
                                             {"role": "system", "content": "fixture" + context},
                                             {"role": "user", "content": "mineral"}])
            self.assertNotIn("quartz", str(request["messages"]))
            self.assertNotIn("slot.md", str(request["messages"]))
        self.assert_preserved(moved)

    def test_api_preview_upload_restore_and_ordinary_success(self):
        asyncio.run(self.exercise_api())

    def test_version_work_off_loop_and_retired_upload_denied(self):
        asyncio.run(self.exercise_version_work())

    async def exercise_version_work(self):
        from starlette.datastructures import UploadFile

        app = FastAPI()
        session = SimpleNamespace(profile_id="unit", retired=False)
        app.state.agent_runtime = self.runtime
        app.state.session_manager = SimpleNamespace(get_by_id=lambda _: session)
        app.include_router(router)
        loop_thread = threading.get_ident()
        workers = []
        snapshot = self.store.snapshot
        read = UploadFile.read

        def record(*args, **kwargs):
            workers.append(threading.get_ident())
            return snapshot(*args, **kwargs)

        async def retire(file, size=-1):
            session.retired = True
            return await read(file, size)

        args = {"profile_id": "unit", "path": "slot.md"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test/api/agent/workspace/") as client:
            with patch.object(self.store, "snapshot", side_effect=record):
                first = await client.post("upload", data=args, files={"file": ("slot.md", b"one")})
                self.assertEqual(first.status_code, 200)
                restored = await client.post("restore", json={**args, "version_id": first.json()["snapshot_id"]})
                self.assertEqual(restored.status_code, 200)
            self.assertEqual(len(workers), 3)
            self.assertNotIn(loop_thread, workers)
            with patch.object(UploadFile, "read", retire):
                late = await client.post("upload", data=args, files={"file": ("slot.md", b"two")})
            self.assertEqual(late.status_code, 409)
            self.assertEqual(self.store.read_bytes("unit", "slot.md"), b"one")

    async def exercise_api(self):
        app = FastAPI()
        app.state.agent_runtime = self.runtime
        app.state.session_manager = SimpleNamespace(get_by_id=lambda key: SimpleNamespace(profile_id=key))
        app.include_router(router)
        args = {"profile_id": "unit", "path": "slot.md"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test/api/agent/workspace/") as client:
            uploaded = await client.post("upload", data=args, files={"file": ("slot.md", b"ordinary")})
            self.assertEqual(uploaded.status_code, 200)
            moved = self.mount / "slot.md"
            os.replace(self.original, moved)
            for response in (
                await client.get("file", params=args),
                await client.get("file", params={**args, "download": True}),
                await client.post("upload", data=args, files={"file": ("slot.md", b"overwrite")}),
                await client.post("restore", json={**args, "version_id": uploaded.json()["snapshot_id"]}),
            ):
                self.assertEqual(response.status_code, 400)
                self.assertNotIn("quartz", response.text)
            self.assert_preserved(moved)
            result = await client.post("upload", data={"profile_id": "unit"}, files={"file": ("note.txt", b"ok")})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(self.store.read_bytes("unit", "note.txt"), b"ok")
