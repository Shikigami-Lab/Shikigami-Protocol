"""Host-only visibility rules outside engine generations and group directories.

storage_root is the profile directory. Profiles share a ledger under profiles/
so group removal never depends on opening each engine or the deleted store.
Standalone stores keep their ledger locally. No dialogue is persisted here.
"""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3


_SCHEMA = """
CREATE TABLE IF NOT EXISTS rules (
    version INTEGER PRIMARY KEY, profile TEXT, instance TEXT, stream TEXT NOT NULL,
    mid INTEGER, intent TEXT NOT NULL, digest TEXT, start INTEGER, end INTEGER
);
CREATE INDEX IF NOT EXISTS rules_source ON rules(stream, profile, instance, mid);
CREATE TABLE IF NOT EXISTS evidence (
    profile TEXT, instance TEXT, generation TEXT, object_id TEXT, stream TEXT, mid INTEGER,
    independent INTEGER, revoked INTEGER, cleaned INTEGER DEFAULT 0,
    PRIMARY KEY(profile, instance, generation, object_id, stream, mid)
);
CREATE INDEX IF NOT EXISTS by_source ON evidence(stream, mid, profile);
"""

# Unknown uses never inherit explicit-history or current-turn privileges.
_EXCEPTIONS = {
    "archive": {"explicit"}, "forgotten": {"explicit"}, "no_proactive": {"explicit"},
    "no_record": set(), "no_record_current_ok": {"current"},
    "deny_model": set(), "deleted": set(),
}


def group_legacy_end(db):
    """Last group message predating the first audience-bearing request."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "v3_group_boundary" in tables:
        row = db.execute("SELECT legacy_end FROM v3_group_boundary WHERE singleton=1").fetchone()
        if not row or type(row[0]) is not int or row[0] < 0 or "v3_turns" not in tables:
            raise ValueError("Incomplete group ledger")
        return row[0]
    if "v3_turns" not in tables:
        if tables.intersection({"v3_attempts", "v3_replies", "v3_audience", "v3_closed"}):
            raise ValueError("Incomplete group ledger")
        return None
    # Older ledgers have no explicit boundary. Only a prefix preceding
    # the first recorded request in both ID and time can be legacy.
    first = db.execute("""SELECT t.user_id,a.received,t.turn_id,a.status,a.ended FROM v3_attempts a
        LEFT JOIN v3_turns t USING(turn_id) ORDER BY a.id LIMIT 1""").fetchone()
    if not first:
        for table in ("v3_turns", "v3_replies", "v3_audience", "v3_closed"):
            if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                return 0
        return None
    upper = first[0]
    if not upper:
        # A cancelled request may have ended before inserting any speech.
        # A missing turn or an unexplained missing user link is not proof.
        if (not first[2] or first[3] not in ("cancelled", "failed", "interrupted")
                or first[4] is None or db.execute("""
                    SELECT 1 FROM v3_closed WHERE turn_id=?
                    UNION ALL SELECT 1 FROM v3_replies r JOIN v3_attempts a ON a.id=r.attempt
                    WHERE a.turn_id=?""", (first[2], first[2])).fetchone()):
            return 0
        upper = db.execute("""SELECT coalesce(min(user_id),
            (SELECT coalesce(max(id),0)+1 FROM messages)) FROM v3_turns""").fetchone()[0]
    return db.execute("""SELECT coalesce(min(id)-1, ?) FROM messages
                         WHERE id < ? AND timestamp >= ?""",
                      (upper-1, upper, first[1])).fetchone()[0]


def _digest(content):
    return sha256(content.encode("utf-8")).hexdigest()


_prompt_sources = ContextVar("prompt_sources", default=None)
_prompt_audiences = ContextVar("prompt_audiences", default=())


class V3Extraction:
    """One reader's mask intervals, from the very rules used to filter its text."""
    def __init__(self):
        self.masks = {}


def intersects_mask(masks, start, end):
    return bool(masks) and (type(start) is not int or type(end) is not int
                            or any(start < right and left < end for left, right in masks))


class SourceVersions:
    """Hold the primary stream and selected inputs of a prompt."""

    def __init__(self, policy, primary):
        self.policy = policy
        self.merge_version = None
        self.projection_epoch = None
        self.primary = primary
        if primary:
            # Freeze before the pipeline loads the profile's merge setting.
            self.versions = policy.stream_versions((primary, "@merge"))
            self.merge_version = self.versions.pop("@merge")
        else:
            self.versions = {}

    @contextmanager
    def capture(self):
        # The pipeline creates fresh readers. Keep their dependencies local
        # to this synchronous build, never on a shared session or group store.
        audience = _prompt_audiences.set((*_prompt_audiences.get(), self))
        token = _prompt_sources.set(self)
        try:
            yield
        finally:
            _prompt_sources.reset(token)
            _prompt_audiences.reset(audience)

    def current(self):
        if self.projection_epoch is not None:
            from .source_guard import epoch
            if epoch(self.policy.root) != self.projection_epoch:
                return False
        if len(self.versions) == 1:
            stream, version = next(iter(self.versions.items()))
            return self.policy.version(stream) == version
        return self.policy.stream_versions(self.versions) == self.versions


class SourcePolicy:
    _change_token = object()

    def __init__(self, storage_root, profile_instance="", *, profile_id=None):
        root = Path(storage_root).resolve()
        self.root = root
        shared = root.parent.name in ("profiles", "groups")
        base = root.parent.parent / "profiles" if shared else root
        self.path = base / ".source-policy.sqlite3"
        self.profile = profile_id if profile_id is not None else root.name
        self.instance = profile_instance or ""

    @classmethod
    def for_session(cls, session):
        root = getattr(session, "storage_root", None)
        if not isinstance(root, (str, Path)):
            root = getattr(getattr(session, "_store", None), "storage_root", None)
        if not isinstance(root, (str, Path)):
            return None
        return cls(root, getattr(session, "profile_instance", "") or "")

    @contextmanager
    def _write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            yield db
        SourcePolicy._change_token = object()

    def stream_stamp(self):
        """Cheap between chunks. Revalidate the scoped SQL version after any write."""
        try:
            info = self.path.stat()
        except FileNotFoundError:
            return self._change_token, None
        return self._change_token, info.st_ino, info.st_size, info.st_mtime_ns

    @contextmanager
    def _read(self):
        try:
            self.path.stat()
        except FileNotFoundError:
            yield None
            return
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            yield db

    def _scope(self):
        # Unbound legacy readers conservatively respect all instance restrictions.
        return ("(profile IS NULL OR profile=?) AND (instance IS NULL OR instance='' OR ?='' OR instance=?)",
                (self.profile, self.instance, self.instance))

    def version(self, stream=None):
        """Profile rules by default. Shared tombstones apply only to their stream."""
        with self._read() as db:
            if db is None:
                return 0
            scope, args = self._scope()
            if stream is None:
                return db.execute(f"SELECT coalesce(max(version),0) FROM rules WHERE {scope} "
                                  "AND profile IS NOT NULL", args).fetchone()[0]
            return db.execute(f"SELECT coalesce(max(version),0) FROM rules WHERE {scope} "
                              "AND stream=?", (*args, stream)).fetchone()[0]

    def memory_version(self):
        """Ordinary transcript edits fence raw reads, not already stored memories."""
        with self._read() as db:
            if db is None:
                return 0
            scope, args = self._scope()
            return db.execute(f"SELECT coalesce(max(version),0) FROM rules WHERE {scope} "
                              "AND profile IS NOT NULL AND intent NOT IN ('chat_deleted','chat_edited')",
                              args).fetchone()[0]

    @staticmethod
    def retains(ref, origins):
        return (ref.get("source") == "single" and
                (ref.get("id"), ref.get("content_hash"), ref.get("timestamp"),
                 ref.get("speaker_role", ref.get("role"))) in origins)

    def retained(self, ids):
        """Proof of a completed single-chat source before its text changed. No text is retained."""
        keys = sorted(ids)
        matches = set()
        if not keys:
            return matches
        scope, args = self._scope()
        with self._read() as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                             "AND name='chat_origins'").fetchone():
                return matches
            for offset in range(0, len(keys), 400):
                chunk = keys[offset:offset+400]
                placeholders = ",".join("?" for _ in chunk)
                # Never reinterpret a deny, partial mask or explicit withdrawal as a chat edit.
                rows = db.execute(f"""SELECT r.mid,o.hash,o.at,o.role
                    FROM rules r JOIN chat_origins o USING(version)
                    WHERE {scope} AND stream='single' AND r.mid IN ({placeholders})
                      AND intent IN ('chat_edited','chat_deleted')
                      AND NOT EXISTS (SELECT 1 FROM rules s WHERE {scope} AND stream='single'
                                      AND (s.mid=r.mid OR s.mid IS NULL)
                                      AND s.intent NOT IN ('chat_edited','chat_deleted'))""",
                                  (*args, *chunk, *args))
                matches.update(rows)
        return matches

    def stream_versions(self, streams):
        """One ledger snapshot for all streams, including those with no rules."""
        versions = dict.fromkeys(streams, 0)
        with self._read() as db:
            if db is not None and versions:
                scope, args = self._scope()
                slots = ",".join("?" for _ in versions)
                versions.update(db.execute(
                    f"SELECT stream,max(version) FROM rules WHERE {scope} "
                    f"AND stream IN ({slots}) GROUP BY stream", (*args, *versions)))
        return versions

    def snapshot(self, primary):
        return SourceVersions(self, primary)

    def permits_projection(self):
        """Nested private reads cannot widen a calling prompt's audience."""
        for prompt in _prompt_audiences.get():
            caller = prompt.policy
            if (prompt.primary not in ("single", "reflection", None)
                    or caller.root != self.root or caller.profile != self.profile
                    or (caller.instance and caller.instance != self.instance)):
                return False
        return True

    def track(self, versions, streams, stamp):
        """Bind projected facts (including reflections) to the enclosing request."""
        prompt = _prompt_sources.get()
        if prompt is None or prompt.policy.root != self.root:
            return
        if prompt.projection_epoch is None:
            prompt.projection_epoch = stamp
        for stream in streams:
            prompt.versions.setdefault(stream, versions[stream])
            if stream.startswith("group:") and "@merge" in versions:
                prompt.versions.setdefault("@merge", versions["@merge"])

    @staticmethod
    @contextmanager
    def select_merged_sources():
        """Promote only selected streams, with their original read-time versions."""
        selected = set()
        prompt = _prompt_sources.get()
        if prompt is None:
            yield selected
            return
        candidates = SourceVersions(prompt.policy, None)
        with candidates.capture():
            yield selected
        for stream in selected:
            if stream in candidates.versions:
                prompt.versions.setdefault(stream, candidates.versions[stream])
        if prompt.merge_version is not None and selected.difference({prompt.primary}):
            prompt.versions.setdefault("@merge", prompt.merge_version)

    def check(self, version, stream=None):
        """Call again before returning, sending or committing prepared work."""
        if self.version(stream) != version:
            raise sqlite3.OperationalError("source policy changed")

    def merge_changed(self):
        """Invalidate in-flight merged material without erasing group history."""
        with self._write() as db:
            db.execute("INSERT INTO rules(profile,instance,stream,intent) VALUES(?,NULL,'@merge','change')",
                       (self.profile,))
        if self.root.is_dir():
            from .source_guard import revoke
            revoke(self.root)

    def restrict(self, stream, message_id, intent, *, content=None, start=None, end=None):
        """Offsets are half-open Unicode character positions in the full original."""
        if intent not in _EXCEPTIONS or not stream or type(message_id) is not int or message_id <= 0:
            raise ValueError("invalid source restriction")
        digest = None
        if start is not None or end is not None:
            if not (isinstance(content, str) and type(start) is int and type(end) is int
                    and 0 <= start < end <= len(content)):
                raise ValueError("invalid source span")
            digest = _digest(content)
        with self._write() as db:
            version = self._record(db, self.profile, self.instance, stream, message_id, intent, digest, start, end)
        self._withdraw(self.root, stream, {message_id}, span=(start, end) if digest else None,
                       instance=self.instance, retire=intent not in ("archive", "no_proactive"))
        return version

    def _group_dir(self, stream):
        gid = stream[6:]
        if not gid or gid in (".", "..") or any(c in gid for c in "/\\:\0"):
            return None
        folder = self.path.parent.parent / "groups" / gid
        return folder if folder.resolve() == folder else None

    def _withdraw(self, root, stream, ids, *, span=None, instance="", retire=True, dates=None):
        """Only after the policy commit. A failed cleanup cannot undo the denial."""
        from .source_guard import revoke
        from .day_store import DaySummaryStore
        from .v3.store import withdraw_sources
        if not root.is_dir() or root.resolve() != root:
            return
        marker = root / ".memory-instance"
        if instance and marker.is_file() and (marker.is_symlink() or marker.read_text("ascii") != instance):
            return
        from .engine import projection_root
        selected = projection_root(root)
        revoke(root)
        generations = withdraw_sources(root, stream, ids, span=span, instance=instance, retire=retire)
        legacy = selected == root or selected.parent.name == "memory_legacy"
        if legacy and (selected / "long_term_facts.json").is_file():
            from .long_term_store import LongTermStore
            LongTermStore(selected, profile_root=root).invalidate_sources(
                stream, ids, preserve_manual=dates is not None and selected == root)
        if legacy:
            generations.append(selected)
        for folder in generations:
            file = folder / "day_summaries.json"
            if not file.is_file() or file.is_symlink():
                continue
            diary = DaySummaryStore(folder)
            if dates is None:
                source = self._group_dir(stream) if stream.startswith("group:") else root
                path = source / "chat_records.db" if source and stream != "reflection" else None
                if path and path.is_file() and not path.is_symlink():
                    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                        dates = {datetime.fromtimestamp(ts).date().isoformat()
                                 for mid, ts in db.execute("SELECT id,timestamp FROM messages")
                                 if ids is None or mid in ids}
            diary.invalidate(dates or {item["date"] for item in diary.get_all()})

    def _withdraw_group(self, stream, ids, *, profiles=None, dates=None):
        if profiles is None:
            with self._read() as db:
                profiles = {r[0] for r in db.execute(
                    "SELECT DISTINCT profile FROM evidence WHERE stream=?", (stream,))}
            folder = self._group_dir(stream)
            card = folder / "group_config.json" if folder else None
            if card and card.is_file() and not card.is_symlink():
                data = json.loads(card.read_text("utf-8"))
                profiles.update(p.get("profile_id") for p in data.get("participants", []))
        for pid in profiles:
            if isinstance(pid, str) and pid and pid not in (".", "..") and not any(c in pid for c in "/\\:\0"):
                self._withdraw(self.path.parent / pid, stream, ids, dates=dates)

    def changed(self, stream, ids, edits, dates, *, originals=None):
        """Bind edited IDs to the replacement text and tombstone deleted IDs."""
        group = stream.startswith("group:")
        marker = self.root / ".memory-instance"
        instance = None if group or not marker.is_file() or marker.is_symlink() else marker.read_text("ascii")
        with self._write() as db:
            previous = self.version(stream)
            history_only = stream == "single" and originals is not None
            if history_only:
                db.execute("CREATE TABLE IF NOT EXISTS chat_origins("
                           "version INTEGER PRIMARY KEY, hash TEXT NOT NULL, at REAL, role TEXT)")
            for mid in ids:
                digest = _digest(edits[mid]) if mid in edits else None
                intent = "edited" if digest else "deleted"
                if history_only:
                    intent = "chat_" + intent
                current = self._record(db, None if group else self.profile, instance, stream, mid, intent, digest)
                if history_only:
                    role, text, stamp, _, _, status = originals[mid]
                    if status == "completed" and role in ("user", "assistant"):
                        db.execute("INSERT INTO chat_origins VALUES(?,?,?,?)",
                                   (current, _digest(text), stamp, role))
        if history_only:
            return previous, current
        if group:
            self._withdraw_group(stream, ids, dates=dates)
        else:
            self._withdraw(self.root, stream, ids, instance=instance, dates=dates)
        return previous, current

    @staticmethod
    def _record(db, profile, instance, stream, mid, intent, digest=None, start=None, end=None):
        version = db.execute("INSERT INTO rules(profile,instance,stream,mid,intent,digest,start,end) "
                             "VALUES(?,?,?,?,?,?,?,?)",
                             (profile, instance, stream, mid, intent, digest, start, end)).lastrowid
        if intent != "join":
            from src.utils.debug_logger import withdraw_diagnostics, withdraw_stream_diagnostics
            if profile:
                withdraw_diagnostics(profile)
            else:
                withdraw_stream_diagnostics(stream)
            # A derived object without precise spans cannot safely keep this citation.
            db.execute("UPDATE evidence SET revoked=? WHERE stream=? AND revoked IS NULL "
                       "AND (? IS NULL OR profile=?) AND (? IS NULL OR ?='' OR instance=? OR instance='') "
                       "AND (? IS NULL OR mid=?)",
                       (version, stream, profile, profile, instance, instance, instance, mid, mid))
        return version

    def remember_group(self, stream, origin, audience):
        # Write ahead of accepting speech. An interrupted admission can leave
        # an empty source, never an unregistered conversation containing speech.
        with self._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS group_sources(
                instance TEXT NOT NULL, stream TEXT NOT NULL, origin TEXT NOT NULL,
                PRIMARY KEY(instance,stream,origin))""")
            db.executemany("INSERT OR IGNORE INTO group_sources VALUES(?,?,?)",
                           [(instance, stream, origin) for instance in audience])

    def group_origins(self, db):
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='group_sources'").fetchone():
            return []
        return db.execute("SELECT stream,origin FROM group_sources WHERE instance=?",
                          (self.instance,)).fetchall()

    def membership(self, group_id, leaving, joining, tail):
        stream = "group:" + group_id
        with self._write() as db:
            for pid in leaving:
                self._record(db, pid, None, stream, None, "leave")
            for pid in joining:
                self._record(db, pid, None, stream, None, "join", start=tail)
        self._withdraw_group(stream, None, profiles=leaving)

    def revoke_group(self, group_id, message_ids=None):
        """None permanently revokes the whole stream, including restored copies."""
        ids = None if message_ids is None else set(message_ids)
        if ids == set():
            return
        with self._write() as db:
            for mid in ([None] if ids is None else ids):
                self._record(db, None, None, "group:" + group_id, mid, "deleted")
        self._withdraw_group("group:" + group_id, ids)

    def _rules(self, db, stream, purpose):
        if isinstance(purpose, V3Extraction):
            purpose = "extract"
        scope, args = self._scope()
        cutoff, denied, spans, edits = 0, False, {}, {}
        if db is not None:
            for mid, intent, digest, start, end in db.execute(
                f"SELECT mid,intent,digest,start,end FROM rules WHERE {scope} AND stream=? ORDER BY version",
                (*args, stream),
            ):
                if intent == "join":
                    cutoff = max(cutoff, start)
                    denied = False
                elif intent == "leave":
                    denied = True
                elif mid is None:
                    return None
                elif intent in ("edited", "chat_edited"):
                    edits[mid] = digest
                elif purpose not in _EXCEPTIONS.get(intent, ()):
                    spans.setdefault(mid, []).append((digest, start, end))
        return None if denied else (cutoff, spans, edits)

    @staticmethod
    def _filter(rules, mid, content, purpose=None):
        if rules is None or mid <= rules[0]:
            return None
        if mid in rules[2] and rules[2][mid] != _digest(content):
            return None
        spans = rules[1].get(mid)
        if not spans:
            return content
        digest = _digest(content)
        chars = list(content)
        preserve = isinstance(purpose, V3Extraction)
        for expected, start, end in spans:
            if not expected or expected != digest:
                return None
            chars[start:end] = [" " if preserve else ""] * (end - start)
        if preserve:
            purpose.masks[mid] = [[start, end] for _, start, end in spans]
        result = "".join(chars)
        return result if result.strip() else None

    def filter_content(self, stream, message_id, content, *, purpose, merge_enabled=True):
        if purpose == "merge" and stream.startswith("group:") and not merge_enabled:
            return None
        with self._read() as db:
            rules = self._rules(db, stream, purpose)
        return self._filter(rules, message_id, content, purpose)

    @contextmanager
    def messages(self, path, stream, purpose, *, existing=None):
        """Private read snapshot. Filter before SQL LIKE, ranking, offset or LIMIT.

        Never install a view on the shared writer or change user-facing history.
        """
        version = self.version(stream)
        snapshot = _prompt_sources.get()
        if snapshot is not None and self.path == snapshot.policy.path and self.profile == snapshot.policy.profile:
            # A second read after a change must not supersede the earlier input.
            snapshot.versions.setdefault(stream, version)
        # The shared group handle is also used for UI and administrative reads.
        # Only a participant reader may use its own turn audience.
        participant = stream.startswith("group:") and self.root.parent.name != "groups"
        if not version and not participant and existing is not None:
            yield existing
        else:
            with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                db.execute("BEGIN")
                audience = ""
                boundary = group_legacy_end(db) if participant else None
                if boundary is not None:
                    db.create_function("legacy_end", 0, lambda: boundary)
                    db.create_function("reader_instance", 0, lambda: self.instance)
                    db.create_function("reader_stream", 0, lambda: stream)
                    audience = """
                        AND (m.id <= legacy_end() OR
                            (m.role='user' AND EXISTS (SELECT 1 FROM v3_turns WHERE user_id=m.id)) OR
                            (m.role='assistant' AND EXISTS (SELECT 1 FROM v3_replies WHERE message_id=m.id)))
                        AND NOT EXISTS (
                            SELECT 1 FROM v3_turns t
                            LEFT JOIN v3_audience a ON a.turn_id=t.turn_id AND a.instance=reader_instance()
                            WHERE t.user_id=m.id AND (t.source<>reader_stream() OR a.instance IS NULL))
                        AND NOT EXISTS (
                            SELECT 1 FROM v3_replies r
                            LEFT JOIN v3_attempts x ON x.id=r.attempt
                            LEFT JOIN v3_turns t ON t.turn_id=x.turn_id
                            LEFT JOIN v3_audience a ON a.turn_id=t.turn_id AND a.instance=reader_instance()
                            WHERE r.message_id=m.id AND (t.source<>reader_stream() OR a.instance IS NULL))
                    """
                if version or audience:
                    with self._read() as ledger:
                        rules = self._rules(ledger, stream, purpose)
                    db.create_function("visible_text", 2, lambda mid, text: self._filter(rules, mid, text, purpose))
                    columns = [r[1] for r in db.execute("PRAGMA main.table_info(messages)")]
                    fields = ", ".join("visible_text(id,content) AS content" if c == "content"
                                       else '"' + c.replace('"', '""') + '"' for c in columns)
                    db.execute(f"CREATE TEMP VIEW messages AS SELECT {fields} FROM main.messages m "
                               "WHERE visible_text(id,content) IS NOT NULL" + audience)
                yield db
        self.check(version, stream)

    def register_evidence(self, generation, object_id, stream, message_id, *, independent=False):
        """Register one citation. Only individually sufficient evidence survives a partial loss."""
        with self._write() as db:
            rules = self._rules(db, stream, "extract")
            if not rules or message_id <= rules[0] or message_id in rules[1]:
                raise ValueError("restricted evidence")
            db.execute("INSERT OR IGNORE INTO evidence(profile,instance,generation,object_id,stream,mid,independent) "
                       "VALUES(?,?,?,?,?,?,?)",
                       (self.profile, self.instance, generation, object_id, stream, message_id, int(independent)))

    def visible_evidence(self, generation, object_id, *, merge_enabled=True):
        with self._read() as db:
            if db is None:
                return []
            rows = db.execute("SELECT stream,mid,independent,revoked FROM evidence WHERE profile=? "
                              "AND instance=? AND generation=? AND object_id=? ORDER BY stream,mid",
                              (self.profile, self.instance, generation, object_id)).fetchall()
        valid = [(s, m, i) for s, m, i, revoked in rows
                 if not revoked and (merge_enabled or not s.startswith("group:"))]
        return [(s, m) for s, m, independent in valid if independent or len(valid) == len(rows)]

    def resume_cleanup(self, stream=None, cleanup=None):
        """Acknowledge per-profile projection invalidation after an idempotent hook succeeds.

        The ledger itself is the P0A projection. Never remove revocation receipts.
        """
        with self._read() as db:
            if db is None:
                return 0
            pending = db.execute("SELECT profile,instance,generation,object_id,stream,mid,revoked FROM evidence "
                                 "WHERE (? IS NULL OR stream=?) AND revoked IS NOT NULL AND cleaned=0 ORDER BY profile",
                                 (stream, stream)).fetchall()
        for profile, instance, generation, obj, source, mid, version in pending:
            if cleanup:
                cleanup(profile, instance, generation, obj, source, mid)
            with self._write() as db:
                db.execute("UPDATE evidence SET cleaned=1 WHERE profile=? AND instance=? AND generation=? "
                           "AND object_id=? AND stream=? AND mid=? AND revoked=?",
                           (profile, instance, generation, obj, source, mid, version))
        return len(pending)
