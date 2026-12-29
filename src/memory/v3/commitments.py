"""Owner-approved logs outside model mounts. Only the host outbox calls apply."""
import base64
import csv
import hashlib
import io
import json
import os
import sqlite3
import time
import uuid

from src.agent.workspace import (
    MAX_FILE_BYTES, WorkspaceChangedError, WorkspaceLimitError, _directory, _lstat, _open_file,
    _regular, validate_profile_id,
)
from src.agent.workspace_catalog import WorkspaceCatalog
from src.agent.workspace_policy import FileGrant, _encode
from ..extraction_batches import message_hash
from ..source_policy import SourcePolicy, V3Extraction


_TEXT_LOGS = {"md", "markdown", "txt", "log"}
_SPEC = {"title", "topic", "instruction", "fields"}
_COMMON = {"op", "operation_id", "source_id", "source_refs", "evidence", "quote"}
_RECORD = {"commitment_id", "version", "entry_id", "expected_version", "values"}
_NEXT = {
    ("proposed", "approve"): "active", ("active", "pause"): "paused",
    ("paused", "resume"): "active", ("proposed", "revoke"): "revoked",
    ("active", "revoke"): "revoked", ("paused", "revoke"): "revoked",
}


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _text(value, limit=256):
    if type(value) is not str or not value.strip() or len(value) > limit or "\0" in value:
        raise ValueError("Invalid commitment text")
    return value


def _version(value):
    if type(value) is not int or value < 1:
        raise ValueError("Expected a positive version")
    return value


def _overlap(previous, current):
    # A different quote can change the event hash while the first durable
    # write is still missing its facts-DB receipt. Never append on ambiguity.
    for a in previous:
        if not isinstance(a, dict) or "start_char" not in a:
            continue
        for b in current:
            if (isinstance(b, dict) and "start_char" in b and a["id"] == b["id"]
                    and not (a.get("item") and b.get("item") and a["item"] != b["item"])
                    and a["start_char"] < b["end_char"] and b["start_char"] < a["end_char"]):
                return True
    return False


def _description(data):
    return dict(title=_text(data["title"]), topic=_text(data["topic"]),
                instruction=_text(data["instruction"], 4096))


def _spec(data):
    if type(data) is not dict or data.keys() != _SPEC:
        raise ValueError("Invalid task definition")
    fields = data["fields"]
    if type(fields) is not list or not 1 <= len(fields) <= 64:
        raise ValueError("Expected field names")
    names = [_text(k, 128).strip() for k in fields]
    if len(set(names)) != len(names) or "_events" in names:
        raise ValueError("Duplicate or reserved field")
    return dict(_description(data), fields=names)


def _task(row):
    spec = json.loads(row["spec"])
    if (row["operation_id"] or "").startswith("chat:"):
        # Older chat-created tasks may still contain the entire user message.
        spec["instruction"] = spec["topic"] = spec["title"]
    return dict(spec, id=row["id"], version=row["version"],
                status=row["status"], has_file=bool(row["file_id"]), imported=row["import_rows"] is not None)


def _lookup(db, profile_id, instance, task_id):
    row = db.execute("SELECT * FROM commitments WHERE profile=? AND instance=? AND id=?",
                     (profile_id, instance, _text(task_id))).fetchone()
    if row is None:
        raise PermissionError("Unknown commitment")
    return row


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate object keys")
    return obj


def _parse_log(raw, fmt):
    """No type inference for CSV, no executable expressions or nested JSON."""
    text = raw.decode("utf-8-sig")
    try:
        if fmt == "csv":
            reader = csv.reader(io.StringIO(text, newline=""), strict=True)
            fields = next(reader, [])
            items = (dict(zip(fields, row, strict=True)) for row in reader if row)
        else:
            items = json.loads(text, object_pairs_hook=_unique_object)
            if not isinstance(items, list) or not all(type(row) is dict for row in items):
                raise ValueError("Expected an array of objects")
            fields = list(dict.fromkeys(k for row in items for k in row))
        if (not fields or len(fields) > 64 or len(fields) != len(set(fields))
                or any(_text(k, 128) != k.strip() or k in {"_events", "_original"} for k in fields)):
            raise ValueError("Invalid column names")
        rows = []
        for row in items:
            patch = {k: v for k, v in row.items()
                     if v is not None and not (isinstance(v, str) and not v.strip())}
            if not patch or any(type(v) not in (str, bool, int, float) for v in patch.values()):
                raise ValueError("Expected a nonempty flat record")
            rows.append(patch)
            if len(rows) > 30000:
                raise WorkspaceLimitError("Too many rows")
        if not rows:
            raise ValueError("No records")
        return fields, rows
    except (csv.Error, RecursionError) as exc:
        raise ValueError("Invalid log format") from exc


def _import_columns(fields, rows, task_id, raw):
    columns = {k: {} for k in fields}
    events = []
    for n, values in enumerate(rows, 1):
        key = f"import:{n}"
        for field, value in values.items():
            columns[field][key] = value
        events.append(dict(entry_id=uuid.uuid5(uuid.UUID(task_id), key).hex, entry_version=1,
                           operation_id=key, source_id=key, version=1, digest=_digest(_json(values).encode()),
                           source_refs=[dict(source="import", id=n)]))
    result = {name: _json(column) for name, column in columns.items()}
    result["_events"] = _json(events)
    result["_original"] = base64.b64encode(raw).decode("ascii")
    _encode(result)  # Enforce the actual managed file limit before asking for approval.
    return result


def _versions(db, profile_id, path):
    # Archive only this profile's path. On Windows its historical casing can vary.
    db.create_function("normal_path", 1, os.path.normcase)
    return [(row["snapshot"], row["path"], row["modified"], _digest(row["data"]), row["data"])
            for row in db.execute("""SELECT f.* FROM files f JOIN snapshots s ON f.snapshot=s.id
                WHERE s.profile=? AND normal_path(f.path)=? ORDER BY f.snapshot,f.path""",
                                  (profile_id, os.path.normcase(path)))]


def _detach_versions(db, versions):
    for snapshot, path, _, _, data in versions:
        db.execute("DELETE FROM files WHERE snapshot=? AND path=?", (snapshot, path))
        size, count = db.execute("SELECT coalesce(sum(size),0),count(*) FROM files WHERE snapshot=?",
                                 (snapshot,)).fetchone()
        manifest = json.loads(db.execute("SELECT manifest FROM snapshots WHERE id=?", (snapshot,)).fetchone()[0])
        manifest.update(saved_files=count, saved_bytes=size, complete=False)
        manifest.setdefault("omitted", []).append(dict(path=path, size=len(data), reason="managed"))
        db.execute("UPDATE snapshots SET size=?, manifest=? WHERE id=?", (size, _json(manifest), snapshot))


class PausedSource(PermissionError):
    """The log is active now, but was paused when this message arrived."""


class Commitments:
    def __init__(self, root, workspace_store):
        # Reuse the host-only versions DB so lifecycle and grant epochs change
        # atomically. No duplicate log in the agent root or the facts DB.
        self.store = workspace_store
        self.policy = workspace_store.policy
        self._previews = {}
        self._catalog = (WorkspaceCatalog(self.store.profiles_root, self.store)
                         if self.store.profiles_root else None)
        with self.store._database() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS commitments(
                id TEXT PRIMARY KEY, profile TEXT NOT NULL, instance TEXT NOT NULL,
                spec TEXT NOT NULL, status TEXT NOT NULL, version INTEGER NOT NULL,
                source_id TEXT, operation_id TEXT, file_id TEXT UNIQUE, epoch INTEGER,
                approved_at REAL, UNIQUE(profile,instance,source_id),
                UNIQUE(profile,instance,operation_id))""")
            columns = {col[1] for col in db.execute("PRAGMA table_info(commitments)")}
            if "import_rows" not in columns:
                db.execute("ALTER TABLE commitments ADD COLUMN import_rows INTEGER")
            if "pauses" not in columns:
                db.execute("ALTER TABLE commitments ADD COLUMN pauses TEXT NOT NULL DEFAULT '[]'")
            db.execute("""CREATE TABLE IF NOT EXISTS commitment_backups(
                task TEXT NOT NULL, snapshot TEXT NOT NULL, path TEXT NOT NULL,
                modified REAL NOT NULL, digest TEXT NOT NULL, content BLOB NOT NULL,
                PRIMARY KEY(task,snapshot,path))""")
            db.execute("""CREATE TABLE IF NOT EXISTS commitment_transfers(
                task TEXT PRIMARY KEY, profile TEXT NOT NULL, instance TEXT NOT NULL,
                file_id TEXT UNIQUE NOT NULL, identity TEXT NOT NULL, digest TEXT NOT NULL,
                spec TEXT NOT NULL, pinned INTEGER NOT NULL, approved_at REAL NOT NULL)""")
        self._recover_transfers()

    def drop_previews(self, profile_id, profile_instance):
        with self.store._lock:
            self._previews = {k: v for k, v in self._previews.items()
                              if v[1] != (profile_id, profile_instance)}

    def _recover_transfers(self):
        """Before accepting work, reconcile each approved but unpublished transfer."""
        with self.store._lock, self.store._database() as db:
            tasks = db.execute("SELECT task FROM commitment_transfers").fetchall()
            for (task_id,) in tasks:
                self._recover_one(task_id)

    def _recover_one(self, task_id):
        with self.store._database() as db:
            db.execute("BEGIN IMMEDIATE")
            intent = db.execute("SELECT * FROM commitment_transfers WHERE task=?", (task_id,)).fetchone()
            if not intent:
                return
            pid, instance = intent["profile"], intent["instance"]
            self.policy.check_instance(db, pid, instance)
            grant = FileGrant(pid, instance, task_id, intent["file_id"], 1, 1)
            row = self.policy._active(db, grant)
            original = db.execute("SELECT * FROM commitment_backups WHERE task=? AND snapshot=''",
                                  (task_id,)).fetchone()
            if (not original or original["digest"] != intent["digest"]
                    or _digest(original["content"]) != intent["digest"]):
                raise WorkspaceChangedError("Cannot verify transfer backup")
            path = original["path"]
            raw = original["content"]
            sealed = self.policy._path(task_id)
            moved = self.store._entry_info(sealed) is not None
            identity = None
            unchanged = False
            if not moved:
                target = self.store._path(pid, path)
                info = self.store._entry_info(target)
                unchanged = (info and self.policy.identity(info) == intent["identity"]
                             and self.store.read_bytes(pid, path) == raw)
            if unchanged:
                # The move never took place (or rollback already restored it).
                # Re-pin only the original inode, never a replacement by name.
                if intent["pinned"] and self._catalog:
                    from src.memory.engine import EngineRegistry
                    current = EngineRegistry(self.store.profiles_root / pid, pid).inspect()
                    if current.profile_instance in ("", instance):
                        self._catalog.describe(pid, path, pinned=True)
                self.policy.stage_retirement(db, row)
                db.execute("DELETE FROM managed_files WHERE file_id=?", (grant.file_id,))
                db.execute("DELETE FROM commitment_backups WHERE task=?", (task_id,))
                identity = row["identity"]
            else:
                # Never overwrite a new occupant of the ordinary path. Finish
                # the transfer paused, with owner export but no agent access.
                if moved:
                    with _open_file(sealed) as (stream, info):
                        identity = self.policy.identity(info)
                        if identity != intent["identity"] or stream.read(MAX_FILE_BYTES + 1) != raw:
                            raise WorkspaceChangedError("Displaced transfer original")
                fmt = path.rsplit(".", 1)[-1].lower()
                columns = self.policy._load(row)  # verifies the managed file digest
                if fmt in _TEXT_LOGS:
                    # Recover the approved extraction, never reinterpret the original.
                    fields = json.loads(intent["spec"])["fields"]
                    rows = json.loads(columns["_events"])
                    if (set(columns) != {*fields, "_events", "_original"}
                            or columns["_original"] != base64.b64encode(raw).decode("ascii")):
                        raise WorkspaceChangedError("Unverified transfer log")
                else:
                    fields, rows = _parse_log(raw, fmt)
                    if (fields != json.loads(intent["spec"])["fields"]
                            or columns != _import_columns(fields, rows, task_id, raw)):
                        raise WorkspaceChangedError("Unverified transfer log")
                archived = {}
                for r in db.execute("SELECT * FROM commitment_backups WHERE task=? AND snapshot<>''", (task_id,)):
                    if _digest(r["content"]) != r["digest"]:
                        raise WorkspaceChangedError("Unverified archived version")
                    archived[r["snapshot"], r["path"]] = r["digest"]
                versions = [v for v in _versions(db, pid, path) if (v[0], v[1]) in archived]
                if any(archived[v[0], v[1]] != v[3] for v in versions):
                    raise WorkspaceChangedError("Changed transfer history")
                _detach_versions(db, versions)
                if moved:
                    db.execute("""INSERT INTO managed_staging(identity,target,digest,created,profile,instance)
                               VALUES(?,?,?,?,?,?)""", (identity, sealed.name, intent["digest"],
                                                         time.time(), pid, instance))
                db.execute("UPDATE managed_files SET epoch=epoch+1 WHERE file_id=?", (grant.file_id,))
                db.execute("""INSERT INTO commitments
                    (id,profile,instance,spec,status,version,file_id,epoch,approved_at,import_rows)
                    VALUES(?,?,?,?,'paused',1,?,2,?,?)""",
                    (task_id, pid, instance, intent["spec"], grant.file_id, intent["approved_at"], len(rows)))
            db.execute("DELETE FROM commitment_transfers WHERE task=?", (task_id,))
        if identity:
            with self.store._database() as db:
                self.policy._retire(db, {"identity": identity})

    def list_tasks(self, profile_id, profile_instance):
        with self.store._database() as db:
            return [_task(row) for row in db.execute(
                "SELECT * FROM commitments WHERE profile=? AND instance=? ORDER BY rowid",
                (profile_id, profile_instance))]

    def active(self, profile_id, profile_instance, *, include_paused=False):
        with self.store._database() as db:
            if not self.policy._registered(db):
                return []
            rows = db.execute("""SELECT c.* FROM commitments c
                JOIN managed_files f ON f.file_id=c.file_id AND f.commitment=c.id
                AND f.profile=c.profile AND f.instance=c.instance AND f.epoch=c.epoch
                WHERE c.profile=? AND c.instance=? AND (c.status='active' OR (? AND c.status='paused')) AND f.revoked=0
                ORDER BY c.rowid""", (profile_id, profile_instance, include_paused)).fetchall()
        chats = {r["id"]: r for r in rows if (r["operation_id"] or "").startswith("chat:")}
        visible = self._visible_creations(profile_id, profile_instance, chats.values())
        return [_task(r) for r in rows if r["id"] not in chats or r["id"] in visible]

    def _visible_creations(self, profile_id, instance, chats):
        """Verify original user turns in one policy snapshot, outside the workspace DB."""
        if not chats or not self.store.profiles_root:
            return set()
        root = self.store.profiles_root / validate_profile_id(profile_id)
        path = root / "chat_records.db"
        visible = set()
        try:
            if not path.is_file() or path.resolve() != path:
                return set()
            policy = SourcePolicy(root, instance, profile_id=profile_id)
            view = V3Extraction()
            with policy.messages(path, "single", view) as db:
                for row in chats:
                    source = db.execute("""SELECT m.id, m.content FROM v3_turns t
                        JOIN v3_audience a USING(turn_id) JOIN messages m ON m.id=t.user_id
                        JOIN v3_identity i ON i.instance=a.instance AND i.singleton=1
                        WHERE t.turn_id=? AND a.instance=? AND t.source='single'
                        AND m.role='user' AND m.generation_status='completed'""",
                        (row["operation_id"].split(":", 2)[1], instance)).fetchone()
                    if source and source[1] and source[0] not in view.masks:
                        identity = ["single", source[0], message_hash(source[1])]
                        if row["operation_id"].count(":") == 2:
                            identity.append(row["operation_id"].split(":", 2)[2])
                        if row["source_id"] == _json(identity):
                            visible.add(row["id"])
        except (sqlite3.Error, OSError, ValueError):
            return set()
        return visible

    def _new_file(self, profile_id, instance, task_id, spec):
        columns = dict.fromkeys(spec["fields"], "{}")
        columns["_events"] = "[]"
        return self.policy.create(profile_id, instance, task_id, columns,
                                  read_fields=list(columns), write_fields=list(columns))

    def create(self, profile_id, profile_instance, definition, *, chat_turn=None, recheck=None):
        """Explicit user action. No model-defined destinations or file adoption."""
        spec = _spec(definition)
        operation = source = None
        if chat_turn is not None:
            turn_id, message_id, fingerprint, requested_at = chat_turn
            # Multiple independent logs can originate in one turn. Retries of
            # the same log keep the original receipt and schema.
            slot = _digest(spec["title"].casefold().encode())
            operation = f"chat:{_text(turn_id)}:{slot}"
            source = _json(["single", message_id, fingerprint, slot])
            with self.store._database() as db:
                prior = db.execute("""SELECT * FROM commitments WHERE profile=? AND instance=?
                    AND operation_id=?""", (profile_id, profile_instance, operation)).fetchone()
                if prior:
                    if prior["source_id"] != source or prior["spec"] != _json(spec):
                        raise WorkspaceChangedError("Conflicting request")
                    if prior["status"] != "active":
                        raise PermissionError("Inactive commitment")
                    return _task(prior)
        task_id = uuid.uuid4().hex
        grant = self._new_file(profile_id, profile_instance, task_id, spec)
        try:
            if recheck:
                recheck()
            with self.store._database() as db:
                db.execute("BEGIN IMMEDIATE")
                self.policy._active(db, grant)
                db.execute("""INSERT INTO commitments
                    (id,profile,instance,spec,status,version,file_id,epoch,approved_at,operation_id,source_id)
                    VALUES(?,?,?,?,'active',1,?,?,?,?,?)""",
                    (task_id, profile_id, profile_instance, _json(spec), grant.file_id, grant.epoch,
                     requested_at if chat_turn else time.time(), operation, source))
        except Exception:
            self.policy.revoke(grant)
            raise
        return dict(spec, id=task_id, version=1, status="active", has_file=True, imported=False)

    def _import_source(self, profile_id, definition, formats):
        if self.store.migration_allowed and not self.store.migration_allowed(profile_id):
            raise WorkspaceChangedError("Workspace is busy")
        if type(definition) is not dict or definition.keys() != (_SPEC - {"fields"}) | {"path"}:
            raise ValueError("Expected a workspace file and task description")
        path = _text(definition["path"], 1024)
        target = self.store._path(profile_id, path)
        fmt = target.suffix.lower()[1:]
        if fmt not in formats:
            raise ValueError("Unsupported log format for this preview")
        inventory = self.store.inventory(profile_id)
        if inventory["truncated"] or not any(item["path"] == path for item in inventory["files"]):
            raise WorkspaceChangedError("Not an ordinary workspace file")
        raw, stamp = self.store._migration_bytes(target)
        return path, target, fmt, raw, stamp

    def text_source(self, profile_id, profile_instance, definition):
        with self.store._lock:
            with self.store._database() as db:
                self.policy.check_instance(db, profile_id, profile_instance)
            _, _, _, raw, stamp = self._import_source(profile_id, definition, _TEXT_LOGS)
            _description(definition)  # Validate the request before a billable preview.
            return (_digest(raw), stamp), raw.decode("utf-8-sig")

    def _inspect_import(self, profile_id, definition, task_id, extraction):
        path, target, fmt, raw, stamp = self._import_source(
            profile_id, definition, _TEXT_LOGS if extraction else ("csv", "json"))
        if extraction:
            source, candidate = extraction
            if source != (_digest(raw), stamp):
                raise WorkspaceChangedError("Source changed during preview")
            fields, rows = _parse_log(candidate, "json")
        else:
            fields, rows = _parse_log(raw, fmt)
        spec = _spec({**{k: definition[k] for k in _SPEC - {"fields"}}, "fields": fields})
        columns = _import_columns(fields, rows, task_id, raw)
        with self.store._database() as db:
            history = _versions(db, profile_id, path)
        metadata = self._catalog._read(profile_id) if self._catalog else {}
        pins = [v for k, v in metadata.items() if os.path.normcase(k) == os.path.normcase(path)]
        digest = _digest(raw)
        version = _digest(_json([path, digest, stamp, pins, [v[:-1] for v in history]]).encode())
        plan = dict(spec, path=path, format=fmt, row_count=len(rows), size=len(raw),
                    sha256=digest, version=version, versions_count=len(history),
                    pinned=any(item["pinned"] for item in pins),
                    impacts=["remove_workspace_file", "archive_versions", "end_pinned_access",
                             "protect_original", "authorize_append_and_correction"])
        if extraction:
            plan["rows"] = rows
        return plan, target, stamp, raw, history, columns

    def preview_import(self, profile_id, profile_instance, definition, *, engine_key=None, extraction=None):
        """Keep only a short-lived confirmation, never an unapproved file copy."""
        owner = validate_profile_id(profile_id), validate_profile_id(profile_instance)
        with self.store._lock:
            with self.store._database() as db:
                self.policy.check_instance(db, *owner)
            task_id = uuid.uuid4().hex
            plan, *_ = self._inspect_import(profile_id, definition, task_id, extraction)
            now = time.monotonic()
            self._previews = {k: v for k, v in self._previews.items() if v[0] > now}
            if len(self._previews) >= 128:
                del self._previews[next(iter(self._previews))]
            token = uuid.uuid4().hex
            self._previews[token] = (now + 300, owner, engine_key, task_id, dict(definition), plan["version"], extraction)
            return dict(plan, preview_token=token)

    def confirm_import(self, profile_id, profile_instance, body, *, engine_key=None):
        """Called under the runtime workspace mutation fence. No model access."""
        if type(body) is not dict or body.keys() != {"preview_token", "confirm"}:
            raise ValueError("Expected explicit confirmation")
        if body["confirm"] is not True:
            raise PermissionError("Approval required")
        with self.store._lock:
            token = _text(body["preview_token"])
            pending = self._previews.get(token)
            if not pending or pending[0] <= time.monotonic() or pending[2] != engine_key:
                raise WorkspaceChangedError("Refresh import preview")
            _, owner, _, task_id, definition, version, extraction = pending
            if owner != (profile_id, profile_instance):
                raise PermissionError("Wrong import owner")
            del self._previews[token]
            with self.store._database() as db:
                self.policy.check_instance(db, *owner)
            try:
                plan, target, stamp, raw, history, columns = self._inspect_import(profile_id, definition, task_id, extraction)
            except (OSError, ValueError) as exc:
                raise WorkspaceChangedError("Source unavailable") from exc
            if plan["version"] != version:
                raise WorkspaceChangedError("Import preview expired")
            grant = None
            try:
                scope = [*plan["fields"], "_events"]
                grant = self.policy.create(*owner, task_id, columns, read_fields=scope, write_fields=scope)
                backups = [("", plan["path"], stamp[5] / 1e9, plan["sha256"], raw), *history]
                with self.store._database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.policy._active(db, grant)
                    db.execute("""INSERT INTO commitment_transfers
                        (task,profile,instance,file_id,identity,digest,spec,pinned,approved_at)
                        VALUES(?,?,?,?,?,?,?,?,?)""", (task_id, *owner, grant.file_id,
                        f"{stamp[0]}:{stamp[1]}", plan["sha256"], _json({k: plan[k] for k in _SPEC}),
                        plan["pinned"], time.time()))
                    db.executemany("INSERT INTO commitment_backups VALUES (?,?,?,?,?,?)",
                                   [(task_id, *item) for item in backups])
                return self._isolate(grant, plan, target, stamp, backups, columns)
            except Exception as exc:
                if grant:
                    self._discard_import(grant, target)
                raise WorkspaceChangedError("Cannot safely isolate source") from exc

    def _discard_import(self, grant, target):
        """Only retire our unpublished log. Keep all recovery material if rollback was obstructed."""
        with self.store._database() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM commitments WHERE id=?", (grant.commitment_id,)).fetchone():
                return
            row = self.policy._active(db, grant)
            sealed = self.policy._path(grant.commitment_id)
            if self.store._entry_info(sealed) is not None or self.store._entry_info(target) is None:
                # Unpublished, with no active commitment. Startup needs the
                # original grant and journal to recover a blocked rollback.
                return
            db.execute("DELETE FROM commitment_backups WHERE task=?", (grant.commitment_id,))
            db.execute("DELETE FROM commitment_transfers WHERE task=?", (grant.commitment_id,))
            self.policy.stage_retirement(db, row)
            db.execute("DELETE FROM managed_files WHERE file_id=?", (grant.file_id,))
        with self.store._database() as db:
            self.policy._retire(db, row)

    def _isolate(self, grant, plan, target, stamp, backups, columns):
        pid, task_id = grant.profile_id, grant.commitment_id
        raw, history = backups[0][-1], backups[1:]
        sealed = self.policy._path(task_id)
        pinned = plan["pinned"]
        with _directory(target.parent) as src, _directory(sealed.parent) as dst:
            if self.store._entry_info(sealed) is not None:
                raise WorkspaceChangedError("Occupied protected destination")
            moved = unpinned = False
            info = _lstat(target, src)
            _regular(info)
            if self.store._migration_stamp(info)[:-1] != stamp[:-1]:
                raise WorkspaceChangedError("Source replaced")
            try:
                with self.store._database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    # Reopen the committed backups under the publication lock.
                    saved = db.execute("""SELECT snapshot,path,modified,digest,content
                        FROM commitment_backups WHERE task=? ORDER BY snapshot,path""", (task_id,))
                    if (any(tuple(row) != item for row, item in zip(saved, backups, strict=True))
                            or self.policy._load(self.policy._active(db, grant)) != columns):
                        raise WorkspaceChangedError("Backup verification failed")
                    if _versions(db, pid, plan["path"]) != history:
                        raise WorkspaceChangedError("Snapshot set changed")
                    if self.store.migration_allowed and not self.store.migration_allowed(pid):
                        raise WorkspaceChangedError("Workspace task started")
                    if pinned:
                        self._catalog.describe(pid, plan["path"], pinned=False)
                        unpinned = True
                    if self.store._migration_bytes(target) != (raw, stamp):
                        raise WorkspaceChangedError("File changed before transfer")
                    # The byte-exact original is now in two verified stores.
                    # Keep the moved inode protected until publication commits.
                    db.execute("""INSERT INTO managed_staging(identity,target,digest,created,profile,instance)
                               VALUES(?,?,?,?,?,?)""", (self.policy.identity(info), sealed.name,
                               plan["sha256"], time.time(), pid, grant.profile_instance))
                    if src is None:
                        os.rename(target, sealed)
                    else:
                        os.rename(target.name, sealed.name, src_dir_fd=src, dst_dir_fd=dst)
                    moved = True
                    with _open_file(sealed) as (stream, current):
                        if not os.path.samestat(info, current) or stream.read(MAX_FILE_BYTES + 1) != raw:
                            raise WorkspaceChangedError("Isolated original differs")
                        if self.store._entry_info(target) is not None:
                            raise WorkspaceChangedError("Workspace target reappeared")
                        if src is not None:
                            os.fsync(src)
                            os.fsync(dst)
                        _detach_versions(db, history)
                        db.execute("""INSERT INTO commitments
                            (id,profile,instance,spec,status,version,file_id,epoch,approved_at,import_rows)
                            VALUES(?,?,?,?,'active',1,?,?,?,?)""",
                            (task_id, pid, grant.profile_instance, _json({k: plan[k] for k in _SPEC}),
                             grant.file_id, grant.epoch, time.time(), plan["row_count"]))
                        task = _task(_lookup(db, pid, grant.profile_instance, task_id))
                        db.execute("DELETE FROM commitment_transfers WHERE task=?", (task_id,))
            except BaseException:
                # Never replace a new file at the old name, even during rollback.
                if moved and self.store._entry_info(target) is None:
                    current = _lstat(sealed, dst)
                    _regular(current)
                    if not os.path.samestat(current, info):
                        raise WorkspaceChangedError("Original needs owner review")
                    if src is None:
                        os.rename(sealed, target)
                    else:
                        os.link(sealed.name, target.name, src_dir_fd=dst, dst_dir_fd=src, follow_symlinks=False)
                        os.unlink(sealed.name, dir_fd=dst)
                        os.fsync(src)
                        os.fsync(dst)
                if unpinned and os.path.samestat(_lstat(target, src), info):
                    self._catalog.describe(pid, plan["path"], pinned=True)
                raise
        # Cleanup must never undo an already published transfer.
        try:
            with self.store._database() as db:
                self.policy._retire(db, {"identity": self.policy.identity(info)})
        except (sqlite3.Error, OSError, ValueError):
            pass  # The regular workspace orphan reaper can retry this verified inode.
        return task

    def original(self, profile_id, profile_instance, task_id, *, with_format=False):
        """Original bytes, never a caller-selected file or a model read grant."""
        with self.store._database() as db:
            row = _lookup(db, profile_id, profile_instance, task_id)
            if row["import_rows"] is None:
                raise PermissionError("No imported original")
            backup = db.execute("SELECT path,digest,content FROM commitment_backups WHERE task=? AND snapshot=''",
                                (task_id,)).fetchone()
            fmt = backup["path"].rsplit(".", 1)[-1].lower() if backup else None
            if fmt not in {"csv", "json", *_TEXT_LOGS} or _digest(backup["content"]) != backup["digest"]:
                raise WorkspaceChangedError("Unverified original")
            return (fmt, backup["content"]) if with_format else backup["content"]


    def transition(self, profile_id, profile_instance, task_id, action, version):
        owner = profile_id, profile_instance
        with self.store._database() as db:
            row = _lookup(db, *owner, task_id)
        if _version(version) != row["version"]:
            raise WorkspaceChangedError("Stale task")
        status = _NEXT.get((row["status"], action))
        if status is None:
            raise PermissionError("Transition not allowed")
        grant = None
        file_id, epoch, approved = row["file_id"], row["epoch"], row["approved_at"]
        if action == "approve":
            grant = self._new_file(*owner, task_id, json.loads(row["spec"]))
            file_id, epoch, approved = grant.file_id, grant.epoch, time.time()
        try:
            with self.store._database() as db:
                db.execute("BEGIN IMMEDIATE")
                if _lookup(db, *owner, task_id)["version"] != version:
                    raise WorkspaceChangedError("Stale task")
                if row["file_id"]:
                    # Same registry CAS as policy.revoke. Even pause/resume
                    # must invalidate grants already in the staging step.
                    changed = db.execute("""UPDATE managed_files SET epoch=epoch+1, revoked=?
                        WHERE file_id=? AND profile=? AND instance=? AND commitment=?
                        AND epoch=? AND revoked=0""", (int(action == "revoke"), file_id, *owner, task_id, epoch))
                    if not changed.rowcount:
                        raise PermissionError("Inactive managed grant")
                    epoch += 1
                pauses = json.loads(row["pauses"])
                if action == "pause":
                    pauses.append([time.time(), None])
                elif action == "resume":
                    if pauses:
                        pauses[-1][1] = time.time()
                    else:
                        # Old paused logs have no recorded start of the gap.
                        approved = time.time()
                db.execute("""UPDATE commitments SET status=?, version=version+1, pauses=?,
                           file_id=?, epoch=?, approved_at=? WHERE id=?""",
                           (status, _json(pauses), file_id, epoch, approved, task_id))
                return _task(_lookup(db, *owner, task_id))
        except Exception:
            if grant:
                self.policy.revoke(grant)
            raise

    def _propose(self, owner, intent):
        spec = _json(_spec({k: intent.get(k) for k in _SPEC}))
        source, operation = intent["source_id"], intent["operation_id"]
        with self.store._database() as db:
            db.execute("BEGIN IMMEDIATE")
            self.policy.check_instance(db, *owner)
            prior = db.execute("""SELECT * FROM commitments WHERE profile=? AND instance=?
                AND (source_id=? OR operation_id=?)""", (*owner, source, operation)).fetchall()
            if prior:
                if len(prior) != 1 or prior[0]["source_id"] != source or prior[0]["spec"] != spec:
                    raise WorkspaceChangedError("Proposal conflict")
                task_id = prior[0]["id"]
            else:
                task_id = uuid.uuid4().hex
                db.execute("""INSERT INTO commitments
                    (id,profile,instance,spec,status,version,source_id,operation_id)
                    VALUES(?,?,?,?,'proposed',1,?,?)""", (task_id, *owner, spec, source, operation))
        return dict(status="proposed", id=task_id, version=1)

    def _load(self, owner, task_id, version=None, sources=()):
        with self.store._database() as db:
            row = _lookup(db, *owner, task_id)
            if (version is None and row["status"] == "revoked" and row["approved_at"] is None
                    and not row["file_id"]):
                # Declined proposals have an owner-visible decision but no log.
                return _task(row), None, [], {}, {}
            if not row["file_id"] or (version is not None and row["status"] != "active"):
                raise PermissionError("Inactive commitment")
            if version is not None and row["version"] != version:
                raise WorkspaceChangedError("Stale task")
            for ref in sources:
                if isinstance(ref, dict) and "timestamp" in ref:
                    stamp = ref["timestamp"]
                    if type(stamp) not in (int, float) or not row["approved_at"] <= stamp < float("inf"):
                        raise PermissionError("Source outside authorization")
                    if any(start <= stamp < end for start, end in json.loads(row["pauses"])):
                        raise PausedSource()
            file = self.policy._owner(db, *owner, row["file_id"])
            if file["commitment"] != task_id:
                raise PermissionError("Wrong file binding")
            grant = FileGrant(*owner, task_id, row["file_id"], file["version"], row["epoch"])
        try:
            data = (self.policy.export(*owner, grant.file_id) if version is None
                    else self.policy.read(grant))
            if row["import_rows"] is not None and version is None:
                del data["_original"]
            # WorkspacePolicy supports scalar columns. A sparse JSON column
            # per authorized field keeps both field scope and history intact.
            events = json.loads(data.pop("_events"))
            task = _task(row)
            if set(data) != set(task["fields"]) or len(events) + 1 != grant.version + (row["import_rows"] or 0):
                raise WorkspaceChangedError("Unexpected log revision")
            columns = {key: json.loads(value) for key, value in data.items()}
            rows = {}
            for event in events:
                key, entry = event["operation_id"], event["entry_id"]
                patch = {k: col[key] for k, col in columns.items() if key in col}
                item = rows.setdefault(entry, dict(entry_id=entry, values={}, version=0, history=[]))
                if not patch or item["version"] + 1 != event["entry_version"]:
                    raise WorkspaceChangedError("Unexpected row revision")
                item["values"].update(patch)
                item["version"] += 1
                item["source_id"] = event["source_id"]
                item["history"].append(dict(source_id=event["source_id"], version=item["version"],
                                            source_refs=event["source_refs"], values=patch))
            return task, grant, events, columns, rows
        except PermissionError:
            raise
        except (ValueError, OSError, KeyError, TypeError) as exc:
            raise WorkspaceChangedError("Cannot verify managed log") from exc

    def preview(self, profile_id, profile_instance, task_id, *, active_version=None):
        """Owner view by default. Chat must supply the active grant version."""
        task, _, _, _, rows = self._load((profile_id, profile_instance), task_id, active_version)
        return dict(task=task, rows=list(rows.values()))

    def apply(self, profile_id, profile_instance, intent, *, recheck=None):
        """Trusted outbox only. Host authenticates original evidence and event IDs."""
        owner = validate_profile_id(profile_id), validate_profile_id(profile_instance)
        if type(intent) is not dict or intent.get("op") not in ("record", "propose_tracking"):
            raise ValueError("Unsupported operation")
        proposal = intent["op"] == "propose_tracking"
        if intent.keys() - _COMMON - (_SPEC if proposal else _RECORD):
            raise ValueError("Unexpected operation fields")
        for k in ("operation_id", "source_id"):
            _text(intent.get(k), 1024)
        sources = intent.get("source_refs", [])
        if type(sources) is not list:
            raise ValueError("Invalid sources")
        _text(intent.get("quote"), 16384)
        refs = intent.get("evidence")
        if type(refs) is not list or not refs:
            raise ValueError("Missing evidence")
        for ref in refs:
            _text(ref, 1024)
        coordinates = []
        for ref in sources:
            if isinstance(ref, dict):
                if (ref.get("speaker_role") != "user" or ref.get("source") != "single"
                        or any(ref.get(k) for k in ("no_record", "denied", "withdrawn", "foreign_speaker"))):
                    raise PermissionError("Ineligible source")
                _version(ref.get("id"))
                if "start_char" in ref or "end_char" in ref:
                    start, end = ref.get("start_char"), ref.get("end_char")
                    if type(start) is not int or type(end) is not int or not 0 <= start < end:
                        raise ValueError("Invalid source span")
                coordinates.append({k: ref[k] for k in ("source", "id", "start_char", "end_char",
                                    "content_hash", "quote_hash", "timestamp", "turn_id", "item") if k in ref})
            else:
                coordinates.append(_text(ref, 1024))
        intent = dict(intent, source_refs=coordinates)
        if proposal:
            return self._propose(owner, intent)
        _version(intent.get("version"))
        if "entry_id" in intent or "expected_version" in intent:
            _text(intent.get("entry_id"))
            _version(intent.get("expected_version"))
        try:
            return self._record(owner, intent, recheck)
        except WorkspaceChangedError:
            # A competing publisher may already have recorded this event.
            # Re-read once, including the grant and target row revision.
            return self._record(owner, intent, recheck)

    def _record(self, owner, intent, recheck=None):
        task, grant, events, columns, rows = self._load(
            owner, intent.get("commitment_id"), intent["version"], intent["source_refs"])
        raw = intent.get("values")
        if type(raw) is not dict or not raw.keys() <= columns.keys():
            raise ValueError("Invalid field scope")
        values = {}
        for field, value in raw.items():
            if value is None or (type(value) is str and not value.strip()):
                continue
            if type(value) not in (int, float, str, bool):
                raise ValueError("Expected scalar field")
            values[field] = value
        if not values:
            raise ValueError("Nothing known")
        source, operation = intent["source_id"], intent["operation_id"]
        target = intent.get("entry_id")
        # A local evidence reference can change across pages. The stable
        # event, target and actual patch must agree, including JSON types.
        payload = [source, target, intent.get("expected_version"), intent["quote"], values]
        digest = hashlib.sha256(_json(payload).encode()).hexdigest()
        # Corrections are scoped to their target, appends to their source item.
        related = [e for e in events if not target or e["entry_version"] == 1 or e["entry_id"] == target]
        matches = [e for e in related if e["operation_id"] == operation or e["source_id"] == source]
        if matches:
            if (len(matches) != 1 or matches[0]["digest"] != digest
                    or matches[0]["version"] != task["version"]):
                raise WorkspaceChangedError("Conflicting replay")
            event = matches[0]
        else:
            if any(_overlap(e["source_refs"], intent["source_refs"]) for e in related):
                raise WorkspaceChangedError("Ambiguous source overlap")
            if target and (target not in rows or rows[target]["version"] != intent["expected_version"]):
                raise WorkspaceChangedError("Missing or stale row")
            entry_id = target or uuid.uuid5(uuid.UUID(task["id"]), source).hex
            event = dict(entry_id=entry_id, entry_version=intent.get("expected_version", 0) + 1,
                         operation_id=operation, source_id=source, digest=digest, version=task["version"],
                         source_refs=intent["source_refs"])
            changes = {"_events": _json(events + [event])}
            for name, value in values.items():
                columns[name][operation] = value
                changes[name] = _json(columns[name])
            if recheck:
                recheck()
            try:
                self.policy.update(grant, changes)
            except (PermissionError, WorkspaceLimitError):
                raise
            except (ValueError, OSError) as exc:
                raise WorkspaceChangedError("Managed file changed") from exc
        return dict(status="updated" if target else "recorded", id=task["id"], version=event["version"],
                    entry_id=event["entry_id"], entry_version=event["entry_version"])
