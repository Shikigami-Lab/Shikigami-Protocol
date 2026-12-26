"""Per-run ordinary file copies. Never infer host deletions from missing outputs."""
from contextlib import contextmanager
import hashlib
import json
import os
import shutil
import stat
import uuid

from src.agent.workspace import (
    MAX_FILES, MAX_WORKSPACE_BYTES, WORKSPACE_REPAIR, WorkspaceChangedError, WorkspaceLimitError,
    _directory, _linked, _lstat, _open_file, _parts, _regular, validate_profile_id,
)


class PublicationDenied(WorkspaceChangedError):
    """Only fixed, user-facing messages. Never include worker paths or contents."""


@contextmanager
def _publication(store):
    """Serialize copy/recovery/publish across store instances, including a restart."""
    root = store.root / ".worker-publications"
    with store._lock, _directory(root, create=True) as fd:
        lock = root / "guard"
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        handle = os.open(lock if fd is None else lock.name, flags, 0o600,
                         **({} if fd is None else {"dir_fd": fd}))
        try:
            info = _lstat(lock, fd)
            _regular(info)
            if not os.path.samestat(info, os.fstat(handle)):
                raise WorkspaceChangedError("Publication lock replaced")
            if fd is None:
                import msvcrt
                msvcrt.locking(handle, msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield root
        finally:
            os.close(handle)


def _marker(root, profile):
    key = os.path.normcase(validate_profile_id(profile))
    return root / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def _move(source, target, fd):
    # Never overwrite a new file. On POSIX recovery also handles an interruption
    # between the link and unlink of these two specific names.
    if fd is None:
        os.rename(source, target)
    else:
        os.link(source.name, target.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        os.unlink(source.name, dir_fd=fd)


def _signature(store, path):
    data, stamp = store._migration_bytes(path)
    return [*stamp[:2], hashlib.sha256(data).hexdigest()]


def _repair_file(store, base, entry, phase):
    target = base.joinpath(*_parts(entry["path"]))
    token = uuid.UUID(hex=entry["token"]).hex
    prior = target.parent / (".prior-" + token)
    staged = target.parent / (".output-" + token)
    previous, written = entry["previous"], entry["written"]
    with _directory(target.parent) as fd:
        def remove(path):
            if fd is None:
                os.unlink(path)
            else:
                os.unlink(path.name, dir_fd=fd)

        def require(path, expected):
            if not expected or _signature(store, path) != expected:
                raise WorkspaceChangedError("Workspace recovery conflict")

        # Complete an interrupted exclusive move (install or undo) only for
        # the recorded inode and exactly the two expected links.
        if fd is not None and phase == "undo":
            for side, expected in ((staged, written), (prior, previous)):
                a, b = store._entry_info(target), store._entry_info(side)
                if (expected and a and b and a.st_nlink == b.st_nlink == 2
                        and stat.S_ISREG(a.st_mode) and os.path.samestat(a, b)
                        and [a.st_dev, a.st_ino] == expected[:2]):
                    remove(side)

        backup = store._entry_info(prior)
        pending = store._entry_info(staged)
        if backup:
            require(prior, previous)
        if written is None:
            # Removal is a reversible move to the journal backup. Never overwrite
            # a new host file that appeared during the transaction.
            if backup and phase == "undo":
                _move(prior, target, fd)
            elif backup and phase == "committed":
                remove(prior)
            if fd is not None:
                os.fsync(fd)
            return
        if pending:
            require(staged, written)
        if phase == "committed":
            require(target, written)
            if backup:
                remove(prior)
        elif phase == "undo":
            # Keep every output accounted for until the whole undo is durable.
            # A missing output might have been moved into the ordinary tree.
            if not pending:
                if not store._entry_info(target) or (previous and not backup):
                    raise WorkspaceChangedError("Displaced workspace output")
                require(target, written)
                _move(target, staged, fd)
            if backup:
                _move(prior, target, fd)
        elif pending:
            remove(staged)
        if fd is not None:
            os.fsync(fd)


def _check_outputs(store, record):
    outputs = store.projects.db.outputs(record["profile"])
    for entry in record["files"]:
        if entry["written"] is None:
            continue
        key = record["project"], os.path.normcase(entry["path"])
        if outputs.get(key) != (record["run"], entry["written"][2]):
            raise WorkspaceChangedError("Missing project publication receipt")


def _undo_outputs(store, record):
    # Growth is a separate SQLite database. Only undo this exact registration,
    # never a subsequent project edit or the historical journal fallback.
    with store.projects.db.write() as db:
        for entry in record["files"]:
            if entry["written"] is None:
                continue
            key = record["profile"], record["project"], os.path.normcase(entry["path"])
            removed = db.execute("""DELETE FROM project_output
                WHERE profile=? AND item=? AND path=? AND run=? AND digest=?""",
                (*key, record["run"], entry["written"][2])).rowcount
            if removed and entry["binding"]:
                db.execute("INSERT INTO project_output(profile,item,path,run,digest) VALUES(?,?,?,?,?)",
                           (*key, *entry["binding"]))


def _recover(store, marker, profile):
    if store._entry_info(marker) is None:
        return
    with _open_file(marker) as (stream, _):
        record = json.loads(stream.read())
    if record["profile"] != profile or record["version"] != 1:
        raise WorkspaceChangedError("Mismatched workspace publication")
    base = store.directory(profile)
    with _directory(base):
        if store.policy.identity(base.lstat()) != record["base"]:
            raise WorkspaceChangedError("Workspace replaced during publication")
        phase = record["phase"]
        if phase == "prepared":
            # The snapshot commits only after growth recorded the full batch.
            with store._database() as db:
                committed = db.execute("SELECT 1 FROM snapshots WHERE profile=? AND run_id=? AND id=?",
                                       (profile, record["run"], record["snapshot"])).fetchone()
            if not committed:
                for entry in reversed(record["files"]):
                    _repair_file(store, base, entry, "undo")
                if record["project"] and record["snapshot"]:
                    _undo_outputs(store, record)
            # Cleanup may itself be interrupted or outlive snapshot retention.
            record["phase"] = phase = "committed" if committed else "reverted"
            store._save_migration_record(marker, record)
        if phase not in ("committed", "reverted"):
            raise WorkspaceChangedError("Invalid publication phase")
        if phase == "committed" and record["project"]:
            _check_outputs(store, record)
        for entry in reversed(record["files"]):
            _repair_file(store, base, entry, phase)
        marker.unlink()


class WorkerMount:
    @staticmethod
    def recover(store, profile=None):
        with _publication(store) as root:
            if profile is not None:
                _recover(store, _marker(root, profile), profile)
                return
            for marker in root.glob("*.json"):
                with _open_file(marker) as (stream, _):
                    pid = json.loads(stream.read())["profile"]
                if marker != _marker(root, pid):
                    raise WorkspaceChangedError("Unknown workspace publication")
                _recover(store, marker, pid)

    def __init__(self, store, profile, run_id):
        self.store = store
        self.profile = profile
        self.run_id = run_id
        self.projects = getattr(store, "projects", None)
        run = getattr(getattr(self.projects, "rt", None), "_runs", {}).get(run_id)
        self.project = run.project[0] if run and run.profile_id == profile and run.project else None
        self.path = store.root / ".workers" / uuid.uuid4().hex
        self.before = {}
        with _directory(self.path.parent, create=True):
            self.path.mkdir(mode=0o700)
            self.identity = store.policy.identity(self.path.lstat())
        try:
            with _publication(store) as root:
                _recover(store, _marker(root, profile), profile)
                self.policy = self.projects.file_policy(profile, run_id) if self.projects else {}
                self.base = store.directory(profile)
                self.base_id = store.policy.identity(self.base.lstat())
                sid = store.snapshot(profile, run_id + "-before", copy_file=self._copy)
                self.partial = not store.snapshot_manifest(profile, sid)["complete"]
        except BaseException:
            self.discard()
            raise

    def _copy(self, name, data, stamp):
        expected = self.policy.get(os.path.normcase(name))
        if expected is not None and hashlib.sha256(data).hexdigest() != expected:
            return
        dest = self.path / name
        with _directory(dest.parent, create=True), dest.open("xb") as stream:
            stream.write(data)
        self.before[name] = stamp, hashlib.sha256(data).digest()

    def verify(self):
        with _publication(self.store) as root:
            _recover(self.store, _marker(root, self.profile), self.profile)
            self._verify()

    def _verify(self):
        if self.projects:
            policy = self.projects.file_policy(self.profile, self.run_id)
            for name, (_, digest) in self.before.items():
                expected = policy.get(os.path.normcase(name))
                if expected is not None and expected != digest.hex():
                    raise WorkspaceChangedError("Project sharing changed")
        info = self.path.lstat()
        if (_linked(info) or not stat.S_ISDIR(info.st_mode) or
                self.store.policy.identity(info) != self.identity):
            raise WorkspaceChangedError("Worker directory replaced")

    def discard(self):
        self.remove_copy(self.store, self.path.name, self.identity)

    @staticmethod
    def remove_copy(store, token, identity):
        path = store.root / ".workers" / uuid.UUID(hex=token).hex
        with _directory(path.parent):
            info = store._entry_info(path)
            if info is None:
                return
            if (_linked(info) or not stat.S_ISDIR(info.st_mode) or
                    store.policy.identity(info) != identity):
                raise WorkspaceChangedError("Worker directory replaced")
            shutil.rmtree(path)

    def publish(self, authorize):
        """Caller confirms the worker has exited. Roll back on late denial or error."""
        with _publication(self.store) as root, _directory(self.path), _directory(self.base):
            marker = _marker(root, self.profile)
            _recover(self.store, marker, self.profile)
            authorize()
            self._verify()
            if self.store.policy.identity(self.base.lstat()) != self.base_id:
                raise WorkspaceChangedError("Workspace replaced")
            output = self.store._inventory_at(self.path)
            if output["truncated"]:
                raise WorkspaceLimitError("Incomplete worker output")
            # Only originals included in a complete worker copy can be removed.
            removed = self.before.keys() - {row["path"] for row in output["files"]}
            total = 0
            edits = {}
            for row in output["files"]:
                name = row["path"]
                data, _ = self.store._migration_bytes(self.path / name)
                total += len(data)
                if total > MAX_WORKSPACE_BYTES:
                    raise WorkspaceLimitError("Worker output exceeds budget")
                if name in self.before and hashlib.sha256(data).digest() == self.before[name][1]:
                    continue
                edits[name] = data
            if not edits and not removed:
                authorize()
                sid = self.store.snapshot(self.profile, self.run_id, before_commit=lambda _: authorize())
                return [], self.store.snapshot_manifest(self.profile, sid)

            # The copy omits empty directories and filtered entries. Check the merged
            # tree before _stage can create even one directory on the host.
            current = self.store._inventory_at(self.base, planned=edits)
            if self.partial or current["truncated"]:
                raise PublicationDenied("Partial workspace is read-only. No files saved. " + WORKSPACE_REPAIR)
            sizes = {row["path"]: row["size"] for row in current["files"]}
            for name in removed:
                sizes.pop(name, None)
            sizes.update({name: len(data) for name, data in edits.items()})
            if len(sizes) > MAX_FILES or sum(sizes.values()) > MAX_WORKSPACE_BYTES:
                raise WorkspaceLimitError("Workspace exceeds budget")

            record = dict(version=1, profile=self.profile, base=self.base_id, project=self.project,
                          run=self.run_id, snapshot=None, phase="prepared", files=[])
            try:
                for name in sorted(removed):
                    stamp, digest = self.before[name]
                    record["files"].append(dict(path=name, token=uuid.uuid4().hex, written=None,
                                                previous=[*stamp[:2], digest.hex()]))
                for name, data in edits.items():
                    record["files"].append(self._stage(name, data))
                if self.project:
                    bindings = self.projects.db.outputs(self.profile)
                    for entry in record["files"]:
                        old = bindings.get((self.project, os.path.normcase(entry["path"])))
                        entry["binding"] = old if old and old[0] else None
                self.store._save_migration_record(marker, record)
            except BaseException:
                for entry in record["files"]:
                    _repair_file(self.store, self.base, entry, "reverted")
                raise
            try:
                for entry in record["files"]:
                    authorize()
                    self._install(entry)
                rollback_paths = {(self.base / entry["path"]).parent / (".prior-" + entry["token"])
                                  for entry in record["files"] if entry["previous"]}
                installed = self.store._inventory_at(self.base, rollback_paths=rollback_paths)
                if "entry_limit" in installed["truncation_reasons"]:
                    raise WorkspaceLimitError("Workspace exceeds budget")
                artifacts = [f for f in installed["files"] if f["path"] in edits]
                manifest = {}

                def finish(result):
                    authorize()
                    if "entry_limit" in result["truncation_reasons"]:
                        raise WorkspaceLimitError("Workspace exceeds budget")
                    # The existing snapshot transaction has inserted its row but
                    # has not committed. Persist its exact ID as the commit witness.
                    db = self.store._snapshot_local.db
                    record["snapshot"] = db.execute(
                        "SELECT id FROM snapshots WHERE profile=? AND run_id=? ORDER BY rowid DESC LIMIT 1",
                        (self.profile, self.run_id)).fetchone()[0]
                    self.store._save_migration_record(marker, record)
                    if self.projects:
                        self.projects.published(self.profile, self.run_id, edits)
                    if self.project:
                        _check_outputs(self.store, record)
                    authorize()
                    manifest.update(result)

                self.store.snapshot(self.profile, self.run_id, before_commit=finish, rollback_paths=rollback_paths)
                return artifacts, manifest
            finally:
                _recover(self.store, marker, self.profile)

    def _stage(self, name, data):
        target = self.base / name
        previous = self.before.get(name)
        token = uuid.uuid4().hex
        new = target.parent / (".output-" + token)
        with _directory(target.parent, create=True) as fd:
            if previous is None and self.store._entry_info(target) is not None:
                raise PublicationDenied("A target is unavailable or already exists. No files saved. "
                                        "Refresh the workspace and choose a new filename.")
            opts = {} if fd is None else {"dir_fd": fd}
            path = new if fd is None else new.name
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             getattr(os, "O_BINARY", 0), 0o600, **opts)
            staged = os.fstat(handle)
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                written = [staged.st_dev, staged.st_ino, hashlib.sha256(data).hexdigest()]
                if _signature(self.store, new) != written:
                    raise WorkspaceChangedError("Staged output changed")
            except BaseException:
                if os.path.samestat(_lstat(new, fd), staged):
                    os.unlink(path, **opts)
                raise
            return dict(path=name, token=token, written=written,
                        previous=[*previous[0][:2], previous[1].hex()] if previous else None)

    def _install(self, entry):
        name = entry["path"]
        target = self.base / name
        old = target.parent / (".prior-" + entry["token"])
        new = target.parent / (".output-" + entry["token"])
        with _directory(target.parent) as fd:
            if entry["previous"]:
                if (self.store._migration_stamp(_lstat(target, fd))[:-1] != self.before[name][0][:-1]
                        or _signature(self.store, target) != entry["previous"]):
                    raise WorkspaceChangedError("Workspace changed during task")
                if fd is None:
                    os.rename(target, old)
                else:
                    os.rename(target.name, old.name, src_dir_fd=fd, dst_dir_fd=fd)
                if _signature(self.store, old) != entry["previous"]:
                    raise WorkspaceChangedError("Workspace changed during task")
            if entry["written"] is None:
                if fd is not None:
                    os.fsync(fd)
                return
            if _signature(self.store, new) != entry["written"]:
                raise WorkspaceChangedError("Staged output changed")
            _move(new, target, fd)
            if fd is not None:
                os.fsync(fd)
