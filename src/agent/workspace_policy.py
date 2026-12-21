"""Host-only managed records. Never expose grants, paths or export to tools.

The host supplies the current profile instance and confirmed commitment. Only
new files are supported. Existing workspace files and snapshots are not
eligible for adoption. The reserved .managed namespace fails _parts checks.
"""
from contextlib import nullcontext
from dataclasses import dataclass, replace
import hashlib
import json
import os
import sqlite3
import stat
import uuid

from src.agent.workspace import (
    MAX_DEPTH, MAX_ENTRIES, MAX_FILE_BYTES, WorkspaceChangedError, WorkspaceLimitError,
    _directory, _linked, _lstat, _open_file, _regular, validate_profile_id,
)


@dataclass(frozen=True)
class FileGrant:
    profile_id: str
    profile_instance: str
    commitment_id: str
    file_id: str
    version: int
    epoch: int


def _encode(fields):
    if (type(fields) is not dict or not fields or any(
            type(k) is not str or not k.strip() or len(k) > 128 or
            type(v) not in (str, int, float, bool, type(None)) for k, v in fields.items())):
        raise ValueError("Expected a nonempty record of scalar fields")
    data = json.dumps(fields, sort_keys=True, allow_nan=False, ensure_ascii=False).encode()
    if len(data) > MAX_FILE_BYTES:
        raise WorkspaceLimitError("Managed record exceeds file limit")
    return data


class WorkspacePolicy:
    def __init__(self, store):
        self.store = store
        self.root = store.root / ".managed"

    @staticmethod
    def identity(info):
        return f"{info.st_dev}:{info.st_ino}"

    def _registered(self, db):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_files'").fetchone():
            return True
        if self.store._entry_info(self.root) is not None:
            raise ValueError("Missing managed file registry")
        return False

    @staticmethod
    def _protected(db, identity=None):
        # Older registries may only contain published files. Read both sets
        # in one statement so publication cannot fall between two lookups.
        query = "SELECT identity FROM managed_files"
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_staging'").fetchone():
            query += " UNION ALL SELECT identity FROM managed_staging"
        if identity is None:
            return db.execute(query)
        return db.execute("SELECT 1 FROM (" + query + ") WHERE identity=?", (identity,))

    def protected_ids(self, *, db=None):
        # Include revoked originals and catch a host-side rename into any
        # profile's ordinary tree. No V3 schema creation on ordinary access.
        with (self.store._database() if db is None else nullcontext(db)) as db:
            if not self._registered(db):
                return set()
            return {row[0] for row in self._protected(db)}

    def check_ordinary(self, info, *, db=None):
        with (self.store._database() if db is None else nullcontext(db)) as db:
            if self._registered(db) and self._protected(db, self.identity(info)).fetchone():
                raise ValueError("Managed file outside its host directory")

    def check_mount(self, base):
        # Ordinary inventory silently skips links and hidden directories.
        # A raw bind mount cannot skip them, so inspect the whole tree.
        observed = set()
        pending = [(base, 0)]
        count = 0
        while pending:
            parent, depth = pending.pop()
            with _directory(parent) as fd, os.scandir(parent if fd is None else fd) as entries:
                for entry in entries:
                    count += 1
                    if count > MAX_ENTRIES or depth >= MAX_DEPTH:
                        raise WorkspaceLimitError("Cannot verify entire worker mount")
                    path = parent / entry.name
                    info = _lstat(path, fd)
                    if _linked(info):
                        raise ValueError("Unsafe worker mount")
                    if stat.S_ISDIR(info.st_mode):
                        pending.append((path, depth + 1))
                    else:
                        _regular(info, check_size=False)
                        observed.add(self.identity(info))
        # A different connection may have registered a staging inode during
        # the walk. Resolve protected identities after collecting the entries.
        if observed and not observed.isdisjoint(self.protected_ids()):
            raise ValueError("Unsafe worker mount")

    def create(self, profile_id, profile_instance, commitment_id, fields, *,
               read_fields=(), write_fields=()):
        """Host approval boundary. No caller-selected filename or existing path."""
        for key in (profile_id, profile_instance, commitment_id):
            validate_profile_id(key)
        if type(fields) is not dict:
            raise ValueError("Expected a managed record")
        fields = fields.copy()
        data = _encode(fields)

        def scope_json(scope):
            if not isinstance(scope, (set, frozenset, list, tuple)):
                raise ValueError("Invalid managed field scope")
            names = set(scope)
            if not names <= fields.keys():
                raise ValueError("Unknown managed field")
            return json.dumps(sorted(names))

        readable, writable = scope_json(read_fields), scope_json(write_fields)
        profiles = self.store.profiles_root
        if profiles and (profiles in self.root.parents or self.root in profiles.parents or profiles == self.root):
            raise ValueError("Managed directory overlaps profile storage")
        grant = FileGrant(profile_id, profile_instance, commitment_id, uuid.uuid4().hex, 1, 1)
        with self.store._database() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS managed_files (
                file_id TEXT PRIMARY KEY, profile TEXT NOT NULL, instance TEXT NOT NULL,
                commitment TEXT NOT NULL, version INTEGER NOT NULL, epoch INTEGER NOT NULL,
                revoked INTEGER NOT NULL, readable TEXT NOT NULL, writable TEXT NOT NULL,
                identity TEXT NOT NULL UNIQUE, digest TEXT NOT NULL, blob_id TEXT)""")
            with _directory(self.root, create=True) as fd:
                target = self._path(grant.file_id)
                identity = self._write(target, fd, data, db, grant, create=True)
            db.execute("""INSERT INTO managed_files
                       (file_id,profile,instance,commitment,version,epoch,revoked,readable,writable,identity,digest)
                       VALUES (?,?,?,?,1,1,0,?,?,?,?)""",
                       (grant.file_id, profile_id, profile_instance, commitment_id,
                        readable, writable, identity, hashlib.sha256(data).hexdigest()))
        return grant

    def _path(self, file_id):
        # Only use IDs read back from the host registry.
        if uuid.UUID(hex=file_id).hex != file_id:
            raise ValueError("Invalid managed file identity")
        return self.root / (file_id + ".json")

    def _owner(self, db, profile_id, profile_instance, file_id):
        if not self._registered(db):
            raise PermissionError("Unknown managed file")
        row = db.execute("SELECT * FROM managed_files WHERE file_id=? AND profile=? AND instance=?",
                         (file_id, profile_id, profile_instance)).fetchone()
        if row is None:
            raise PermissionError("Unknown managed file")
        return row

    def _active(self, db, grant, *, check_version=True):
        row = self._owner(db, grant.profile_id, grant.profile_instance, grant.file_id)
        if row["revoked"] or row["epoch"] != grant.epoch or row["commitment"] != grant.commitment_id:
            raise PermissionError("Inactive managed grant")
        if check_version and grant.version != row["version"]:
            raise WorkspaceChangedError("Stale managed version")
        return row

    def revoke(self, grant):
        # Version-independent: a write that won the commit race must not
        # prevent withdrawal. In-flight work rechecks the durable epoch.
        with self.store._database() as db:
            db.execute("BEGIN IMMEDIATE")
            self._active(db, grant, check_version=False)
            db.execute("UPDATE managed_files SET revoked=1, epoch=epoch+1 WHERE file_id=?", (grant.file_id,))

    def _original(self, row):
        # Initial and pre-pointer records live at their original file ID.
        blob_id = row["blob_id"] if "blob_id" in row.keys() else None
        return self._path(row["file_id"] if blob_id is None else blob_id)

    def _load(self, row):
        target = self._original(row)
        with _open_file(target) as (stream, info):
            data = stream.read(MAX_FILE_BYTES + 1)
            if (self.identity(info) != row["identity"] or
                    hashlib.sha256(data).hexdigest() != row["digest"] or
                    not os.path.samestat(info, target.lstat())):
                raise WorkspaceChangedError("Managed original changed")
        return json.loads(data)

    def export(self, profile_id, profile_instance, file_id):
        """Owner only, including after withdrawal. Never a tool operation."""
        with self.store._database() as db:
            return self._load(self._owner(db, profile_id, profile_instance, file_id))

    def read(self, grant):
        with self.store._database() as db:
            row = self._active(db, grant)
            allowed = json.loads(row["readable"])
            if not allowed:
                raise PermissionError("No managed read access")
            record = self._load(row)
            self._active(db, grant)
            return {key: record[key] for key in allowed}

    def update(self, grant, changes):
        if type(changes) is not dict:
            raise ValueError("Expected a field patch")
        changes = changes.copy()
        _encode(changes)
        with self.store._database() as db:
            row = self._active(db, grant)
            if not changes.keys() <= set(json.loads(row["writable"])):
                raise PermissionError("No managed write access for these fields")
            data = _encode({**self._load(row), **changes})
            # Never overwrite the last committed version. A crash before
            # COMMIT leaves the new, unreachable blob covered by staging.
            blob_id = uuid.uuid4().hex
            with _directory(self.root) as fd:
                identity = self._write(self._path(blob_id), fd, data, db, grant)
            if "blob_id" not in row.keys() and not any(
                    col[1] == "blob_id" for col in db.execute("PRAGMA table_info(managed_files)")):
                db.execute("ALTER TABLE managed_files ADD COLUMN blob_id TEXT")
            db.execute("INSERT INTO managed_staging VALUES (?)", (row["identity"],))
            db.execute("""UPDATE managed_files SET version=version+1, blob_id=?, identity=?, digest=?
                          WHERE file_id=?""",
                       (blob_id, identity, hashlib.sha256(data).hexdigest(), grant.file_id))
            db.commit()
            self._retire(db, row)
        return replace(grant, version=grant.version + 1)

    def _retire(self, db, row):
        # Only after the pointer commit. A moved, edited or busy old blob
        # stays protected. Cleanup failure cannot undo a successful update.
        try:
            target = self._original(row)
            with _directory(self.root) as fd:
                self._load(row)
                info = _lstat(target, fd)
                _regular(info)
                if self.identity(info) != row["identity"]:
                    return
                if fd is None:
                    os.unlink(target)
                else:
                    os.unlink(target.name, dir_fd=fd)
                    os.fsync(fd)
            db.execute("DELETE FROM managed_staging WHERE identity=?", (row["identity"],))
            db.commit()
        except (OSError, ValueError, sqlite3.Error):
            db.rollback()

    def _write(self, target, fd, data, db, grant, *, create=False):
        # Staging is durable independently of the later publication. Readers
        # on other connections must see the identity before the first byte.
        db.execute("CREATE TABLE IF NOT EXISTS managed_staging (identity TEXT PRIMARY KEY)")
        temp = target.parent / (".pending-" + uuid.uuid4().hex)
        name = temp if fd is None else temp.name
        options = {} if fd is None else {"dir_fd": fd}
        handle = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
                         0o600, **options)
        info = None
        registered = False
        try:
            with os.fdopen(handle, "wb") as stream:
                info = os.fstat(stream.fileno())
                identity = self.identity(info)
                db.execute("INSERT INTO managed_staging VALUES (?)", (identity,))
                db.commit()
                registered = True
                current = _lstat(temp, fd)
                _regular(current)
                if not os.path.samestat(info, current):
                    raise WorkspaceChangedError("Managed staging file displaced")
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            with _open_file(temp) as (stream, staged):
                if not os.path.samestat(info, staged) or stream.read(len(data) + 1) != data:
                    raise WorkspaceChangedError("Managed staging file changed")
            db.execute("BEGIN IMMEDIATE")
            if not create:
                self._load(self._active(db, grant))
            if self.store._entry_info(target) is not None:
                raise WorkspaceChangedError("Managed target appeared")
            if not os.path.samestat(info, _lstat(temp, fd)):
                raise WorkspaceChangedError("Managed staging file replaced")
            if fd is None:
                os.replace(temp, target)
            else:
                os.replace(temp.name, target.name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
            # Same transaction as the caller's managed_files insert/update.
            db.execute("DELETE FROM managed_staging WHERE identity=?", (identity,))
            return identity
        except BaseException:
            db.rollback()
            # Never release a missing, moved, replaced or multiply linked
            # identity. An interrupted publication stays protected on restart.
            try:
                current = _lstat(temp, fd)
                if info is not None and os.path.samestat(info, current) and current.st_nlink == 1:
                    os.unlink(name, **options)
                    if registered:
                        db.execute("DELETE FROM managed_staging WHERE identity=?", (identity,))
                        db.commit()
            except FileNotFoundError:
                pass
            raise
