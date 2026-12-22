"""Source-local request receipts. No second copy of speech or tool output.

The caller supplies currently authorized sources and profile instance. Cursors
are per (store, source, instance), ordered by *completion*, not message ID.
Only R07 identity and coverage live here. Recheck policy before reading IDs.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4


class TurnConflict(ValueError):
    pass


class _RetiredConversation(TurnConflict):
    """The original database disappeared or this path now belongs to another instance."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS v3_identity (singleton INTEGER PRIMARY KEY, instance TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS v3_turns (
    turn_id TEXT PRIMARY KEY, source TEXT NOT NULL, user_id INTEGER UNIQUE
);
CREATE TABLE IF NOT EXISTS v3_audience (
    instance TEXT, turn_id TEXT, PRIMARY KEY(instance, turn_id)
);
CREATE TABLE IF NOT EXISTS v3_attempts (
    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, source TEXT NOT NULL,
    request_id TEXT NOT NULL, digest TEXT NOT NULL, turn_id TEXT NOT NULL,
    owner INTEGER NOT NULL, status TEXT NOT NULL, received REAL NOT NULL, ended REAL,
    UNIQUE(scope, source, request_id)
);
CREATE INDEX IF NOT EXISTS v3_by_turn ON v3_attempts(turn_id);
CREATE INDEX IF NOT EXISTS v3_open ON v3_attempts(owner) WHERE ended IS NULL;
CREATE TABLE IF NOT EXISTS v3_replies (
    message_id INTEGER PRIMARY KEY, attempt INTEGER NOT NULL, speaker TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS v3_by_attempt ON v3_replies(attempt);
CREATE TABLE IF NOT EXISTS v3_closed (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS v3_batches (
    instance TEXT, source TEXT, after_seq INTEGER, through_seq INTEGER NOT NULL,
    PRIMARY KEY(instance, source, after_seq)
);
"""


def _engine_instance(root):
    path = Path(root).resolve() / "memory_control.sqlite3"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='engine_pointer'").fetchone():
            return None
        row = db.execute("SELECT profile_instance FROM engine_pointer LIMIT 1").fetchone()
        return row[0] if row else None


def _alive(pid):
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # os.kill(pid, 0) terminates a process on Windows.
        import _winapi
        try:
            handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        except OSError as exc:
            return exc.winerror != 87  # ERROR_INVALID_PARAMETER: PID does not exist
        try:
            return _winapi.WaitForSingleObject(handle, 0) != 0
        finally:
            _winapi.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _end(db, attempt, turn_id, status):
    row = db.execute(
        "UPDATE v3_attempts SET status=?,ended=? WHERE id=? AND turn_id=? AND ended IS NULL RETURNING turn_id",
        (status, time.time(), attempt, turn_id)).fetchone()
    if row:
        db.execute("INSERT OR IGNORE INTO v3_closed(turn_id) SELECT turn_id FROM v3_turns "
                   "WHERE turn_id=? AND user_id IS NOT NULL", (row[0],))


@dataclass(frozen=True)
class Attempt:
    ledger: "TurnLedger"
    id: int
    request_id: str
    turn_id: str
    user_id: int | None
    status: str
    replay: bool

    @property
    def identity(self):
        return {"request_id": self.request_id, "turn_id": self.turn_id}

    def finish(self, status):
        if self.replay or status not in ("completed", "failed", "cancelled"):
            raise ValueError("Invalid attempt transition")
        try:
            with self.ledger.transaction() as db:
                _end(db, self.id, self.turn_id, status)
        except _RetiredConversation:
            # Stream cleanup may run after retirement. Never bootstrap the replacement.
            return

    def link(self, db, role, message_id, speaker, final_status):
        """Called inside the same transaction as the message INSERT."""
        active = db.execute("UPDATE v3_attempts SET status='generating' "
                            "WHERE id=? AND turn_id=? AND ended IS NULL",
                            (self.id, self.turn_id))
        if self.replay or active.rowcount != 1:
            raise TurnConflict("Attempt is no longer active")
        if role == "user":
            saved = db.execute("UPDATE v3_turns SET user_id=? WHERE turn_id=? AND user_id IS NULL",
                               (message_id, self.turn_id))
            if saved.rowcount != 1:
                raise TurnConflict("Turn already has a user message")
        else:
            linked = db.execute(
                "INSERT INTO v3_replies SELECT ?,?,? FROM v3_turns t "
                "JOIN messages m ON m.id=t.user_id AND m.role='user' WHERE t.turn_id=?",
                (message_id, self.id, speaker, self.turn_id))
            if linked.rowcount != 1:
                raise TurnConflict("Original user message unavailable")
            if final_status:
                _end(db, self.id, self.turn_id, final_status)


class GroupContinuation:
    """Append to a closed reply without reopening or rescheduling its user turn."""

    def __init__(self, store, stream, target, speaker, members):
        self.ledger = TurnLedger(store)
        self.stream = stream
        self.target = target
        self.speaker = speaker
        self.members = members
        with self.ledger.transaction(write=False) as db:
            self.origin = self._origin(db)

    def _origin(self, db):
        row = db.execute("""
            SELECT a.id,t.turn_id FROM messages m JOIN v3_replies r ON r.message_id=m.id
            JOIN v3_attempts a ON a.id=r.attempt JOIN v3_turns t USING(turn_id)
            JOIN v3_closed c USING(turn_id) JOIN messages u ON u.id=t.user_id
            WHERE m.id=? AND m.role='assistant' AND m.content=? AND r.speaker=?
            AND a.source=? AND t.source=? AND a.scope=? AND a.ended IS NOT NULL
            AND u.role='user' AND NOT EXISTS (SELECT 1 FROM v3_attempts WHERE ended IS NULL)
            """, (self.target["id"], self.target["content"], self.speaker,
                  self.stream, self.stream, self.ledger.instance)).fetchone()
        if not row or self.speaker not in self.members:
            raise TurnConflict("Missing group reply")
        audience = {r[0] for r in db.execute("SELECT instance FROM v3_audience WHERE turn_id=?", (row[1],))}
        if audience != {ledger.instance for ledger, _ in self.members.values()}:
            raise TurnConflict("Group audience changed")
        for ledger, snapshot in self.members.values():
            with ledger.transaction(write=False):
                if not snapshot.current():
                    raise TurnConflict("Group access changed")
        return tuple(row)

    def link(self, db, role, message_id, speaker, final_status):
        if (role != "assistant" or speaker != self.speaker or final_status is not None
                or self._origin(db) != self.origin
                or db.execute("SELECT max(id) FROM messages WHERE id<?", (message_id,)).fetchone()[0]
                != self.target["id"]):
            raise TurnConflict("Group reply changed")
        db.execute("INSERT INTO v3_replies VALUES(?,?,?)", (message_id, self.origin[0], speaker))


def profile_instance(session):
    return TurnLedger(session.conversation_store).instance


class TurnLedger:
    def __init__(self, store):
        self.store = store
        self.path = Path(store._db_path).resolve()
        self.uri = self.path.as_uri() + "?mode=rw"
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            row = db.execute("SELECT instance FROM v3_identity WHERE singleton=1").fetchone()
            if row:
                self.instance = row[0]
            else:
                self.instance = _engine_instance(store.storage_root) or uuid4().hex
                db.execute("INSERT INTO v3_identity VALUES(1,?)", (self.instance,))
        self.recover()

    @contextmanager
    def transaction(self, *, write=True):
        # Never share a transaction with another thread using ConversationStore._conn.
        try:
            conn = sqlite3.connect(self.uri, uri=True)
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_CANTOPEN and not self.path.exists():
                raise _RetiredConversation("Conversation removed") from exc
            raise
        with closing(conn) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_identity'").fetchone():
                raise _RetiredConversation("Conversation identity unavailable")
            row = db.execute("SELECT instance FROM v3_identity WHERE singleton=1").fetchone()
            if not row or row[0] != self.instance:
                raise _RetiredConversation("Conversation instance changed")
            yield db

    def recover(self):
        with self.transaction(write=False) as db:
            owners = db.execute("SELECT DISTINCT owner FROM v3_attempts WHERE ended IS NULL").fetchall()
        for (owner,) in owners:
            if not _alive(owner):
                with self.transaction() as db:
                    rows = db.execute("SELECT id,turn_id FROM v3_attempts WHERE owner=? AND ended IS NULL",
                                      (owner,)).fetchall()
                    for attempt, turn_id in rows:
                        _end(db, attempt, turn_id, "interrupted")

    def accept(self, source, instances, request_id, payload, *, regenerate_turn_id="", replay_only=False):
        audience = sorted(set(instances))
        if not audience or not all(audience):
            raise TurnConflict("Missing audience")
        # Group identity belongs to the group DB; its original audience stays frozen.
        scope = self.instance if source.startswith("group:") else audience[0]
        request_id = request_id or uuid4().hex
        encoded = json.dumps([payload, regenerate_turn_id], ensure_ascii=False,
                             sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        with self.transaction() as db:
            row = db.execute(
                "SELECT a.*,t.user_id FROM v3_attempts a JOIN v3_turns t USING(turn_id) "
                "WHERE a.scope=? AND a.source=? AND a.request_id=?", (scope, source, request_id)).fetchone()
            if row:
                if row["digest"] != digest:
                    raise TurnConflict("Request ID reused with a different payload")
                return Attempt(self, row["id"], request_id, row["turn_id"],
                               row["user_id"], row["status"], True)
            if replay_only:
                raise TurnConflict("Request was not received")
            group = source.startswith("group:") and self.path.parent.parent.name == "groups"
            if group:
                from ..source_policy import SourcePolicy, group_legacy_end
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_group_boundary'").fetchone():
                    end = group_legacy_end(db)
                    if end is None:
                        end = db.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0]
                    db.execute("CREATE TABLE v3_group_boundary(singleton INTEGER PRIMARY KEY, legacy_end INTEGER NOT NULL)")
                    db.execute("INSERT INTO v3_group_boundary VALUES(1,?)", (end,))
            user_id = None
            turn_id = regenerate_turn_id or uuid4().hex
            status = "received"
            if regenerate_turn_id:
                original = db.execute(
                    "SELECT t.user_id,m.content FROM v3_turns t JOIN messages m ON m.id=t.user_id "
                    "JOIN v3_closed c USING(turn_id) WHERE t.turn_id=? AND t.source=? AND m.role='user' "
                    "AND NOT EXISTS (SELECT 1 FROM v3_attempts a WHERE a.turn_id=t.turn_id AND ended IS NULL) "
                    "AND NOT EXISTS (SELECT 1 FROM messages WHERE role='user' AND id>t.user_id)",
                    (turn_id, source)).fetchone()
                previous = [r[0] for r in db.execute(
                    "SELECT instance FROM v3_audience WHERE turn_id=? ORDER BY instance", (turn_id,))]
                if not original or original["content"] != payload["message"] or previous != audience:
                    raise TurnConflict("Cannot regenerate this turn")
                user_id, status = original["user_id"], "generating"
            else:
                db.execute("INSERT INTO v3_turns(turn_id,source) VALUES(?,?)", (turn_id, source))
                db.executemany("INSERT INTO v3_audience VALUES(?,?)", [(i, turn_id) for i in audience])
            if group:
                SourcePolicy(self.path.parent).remember_group(source, self.instance, audience)
            cursor = db.execute(
                "INSERT INTO v3_attempts(scope,source,request_id,digest,turn_id,owner,status,received) "
                "VALUES(?,?,?,?,?,?,?,?)", (scope, source, request_id, digest, turn_id,
                                            os.getpid(), status, time.time()))
            return Attempt(self, cursor.lastrowid, request_id, turn_id, user_id, status, False)

    _ELIGIBLE = """
        FROM v3_closed c JOIN v3_turns t USING(turn_id) JOIN v3_audience p USING(turn_id)
        JOIN messages m ON m.id=t.user_id
        WHERE p.instance=? AND t.source=? AND c.seq>? AND m.role='user'
        AND length(trim(m.content, char(9,10,13,32)))>0
    """

    def count(self, instance, source, after=0):
        with self.transaction(write=False) as db:
            return db.execute("SELECT COUNT(*) " + self._ELIGIBLE, (instance, source, after)).fetchone()[0]

    def seal_batch(self, instance, source, after=0, size=60):
        """Idempotently freeze a source upper bound; caller commits its cursor after processing."""
        if size < 1:
            raise ValueError("Expected a positive batch size")
        key = (instance, source, after)
        with self.transaction() as db:
            sealed = db.execute("SELECT through_seq FROM v3_batches WHERE instance=? AND source=? "
                                "AND after_seq=?", key).fetchone()
            if sealed:
                return sealed[0]
            upper = db.execute("SELECT c.seq " + self._ELIGIBLE + " ORDER BY c.seq LIMIT 1 OFFSET ?",
                               (*key, size - 1)).fetchone()
            if upper:
                db.execute("INSERT INTO v3_batches VALUES(?,?,?,?)", (*key, upper[0]))
                return upper[0]

    def ended(self, instance, source, after=0, *, through=None, limit=60):
        """Return IDs only. Resolve messages and tool links under live source policy."""
        with self.transaction(write=False) as db:
            rows = db.execute(
                "SELECT c.seq,t.turn_id,t.user_id,m.timestamp,m.agent_run_id " + self._ELIGIBLE +
                " AND (? IS NULL OR c.seq<=?) ORDER BY c.seq LIMIT ?",
                (instance, source, after, through, through, limit))
            result = []
            for row in rows:
                attempts = []
                for attempt in db.execute(
                        "SELECT id,request_id,status,received,ended FROM v3_attempts "
                        "WHERE turn_id=? AND ended IS NOT NULL ORDER BY id", (row["turn_id"],)):
                    replies = db.execute(
                        "SELECT r.message_id,r.speaker,m.agent_run_id,m.generation_status "
                        "FROM v3_replies r JOIN messages m ON m.id=r.message_id "
                        "WHERE attempt=? AND m.role='assistant' ORDER BY r.message_id", (attempt["id"],))
                    attempts.append(dict(attempt, replies=[dict(reply) for reply in replies]))
                result.append(dict(row, attempts=attempts))
            return result
