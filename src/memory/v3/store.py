"""Generation-local fact storage. All write helpers use the caller's transaction."""
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
import json
import sqlite3
from threading import RLock

from ..engine import EngineRegistry, EngineVersion, StaleEngine
from ..long_term_store import LongTermFact, LongTermStore, _WRITE_LOCK
from .api_guard import version_key


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def load_facts(db: sqlite3.Connection) -> list[LongTermFact]:
    rows = db.execute("SELECT payload FROM v3_facts ORDER BY position")
    return [LongTermFact.from_dict(json.loads(row[0])) for row in rows]


def save_facts(db: sqlite3.Connection, facts: list[LongTermFact]) -> None:
    """Replace the ordered snapshot, retaining unchanged rows and version history."""
    if not db.in_transaction:
        raise RuntimeError("Fact writes require a transaction")
    ids = {fact.id for fact in facts}
    if len(ids) != len(facts) or not all(isinstance(key, str) and key for key in ids):
        raise ValueError("Invalid or repeated fact ID")
    rows = [(fact.id, index, _encode(fact.to_dict())) for index, fact in enumerate(facts)]
    removed = [row for row in db.execute("SELECT id FROM v3_facts") if row[0] not in ids]
    db.executemany("DELETE FROM v3_facts WHERE id=?", removed)
    db.executemany("""INSERT INTO v3_facts(id,position,payload) VALUES(?,?,?)
        ON CONFLICT(id) DO UPDATE SET position=excluded.position,payload=excluded.payload
        WHERE position<>excluded.position OR payload<>excluded.payload""", rows)
    db.execute("UPDATE v3_fact_state SET revision=revision+1 WHERE singleton=1")


def _init(db, version):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables:
        if not {"v3_fact_state", "v3_facts"} <= tables:
            raise StaleEngine("Incomplete memory database")
        return
    db.execute("""CREATE TABLE v3_fact_state(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        instance TEXT NOT NULL, generation TEXT NOT NULL,
        revision INTEGER NOT NULL, state TEXT NOT NULL)""")
    db.execute("INSERT INTO v3_fact_state VALUES(1,?,?,1,'{}')",
               (version.profile_instance, version.generation))
    db.execute("""CREATE TABLE v3_facts(
        id TEXT PRIMARY KEY, position INTEGER NOT NULL, payload TEXT NOT NULL)""")


class V3Store(LongTermStore):
    def __init__(self, registry: EngineRegistry, version: EngineVersion):
        if version.engine != "v3":
            raise StaleEngine("V3 pointer required")
        self.registry = registry
        self.version = version
        # Keep legacy integer snapshot tokens. Only the low 64 bits are the
        # database counter, so switching away and back invalidates old tokens.
        self._revision_base = int(version_key(version), 16) << 64
        self.path = registry.root / "memory_v3" / version.generation / "memory.sqlite3"
        self._lock = RLock()
        with self._connection(create=True) as db:
            from . import operations, runner, scheduler, topics
            for module in (operations, scheduler, topics, runner):
                module.init(db)
        # Base initialization calls our _load. The legacy path only supplies
        # the profile root to source_guard during manual delete/clear.
        super().__init__(str(registry.root))

    @contextmanager
    def _guard(self):
        # A shared lock on both rollback-journal controls prevents activation
        # from committing, including inside the API's existing fact_write lock.
        with ExitStack() as stack:
            try:
                control = stack.enter_context(closing(self.registry._connect("ro")))
                control.execute("BEGIN")
                self.registry._read(control).validate(self.version)
                for schema in ("main", "barrier"):
                    if control.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0] != "delete":
                        raise StaleEngine("Engine controls require rollback journals")
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                raise StaleEngine("Cannot verify memory version") from exc
            yield

    @contextmanager
    def _connection(self, *, create=False, write=True):
        with self._guard():
            expected = self.registry.root.resolve() / "memory_v3" / self.version.generation / "memory.sqlite3"
            if self.path.resolve() != expected:
                raise StaleEngine("Indirect memory database")
            if create:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            mode = "rwc" if create else "rw"
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if create:
                    _init(db, self.version)
                row = db.execute("SELECT instance,generation FROM v3_fact_state WHERE singleton=1").fetchone()
                if not row or tuple(row) != (self.version.profile_instance, self.version.generation):
                    raise StaleEngine("Wrong memory database")
                yield db

    def transaction(self):
        """Short synchronous unit of work. Do not commit or await inside it."""
        return self._connection()

    def _load(self):
        self._refresh()

    def _refresh(self):
        with self._lock, self._connection(write=False) as db:
            revision = self._revision_base + db.execute("SELECT revision FROM v3_fact_state").fetchone()[0]
            if revision == self._revision:
                return
            state = json.loads(db.execute("SELECT state FROM v3_fact_state").fetchone()[0])
            facts = load_facts(db)
            with _WRITE_LOCK:
                self._facts = facts
                self._cursors = state.get("cursors", {})
                self._offsets = state.get("offsets", {})
                self._curation = state.get("curation", {})
                self._revision = revision

    def _commit(self, facts, cursors, *, expected_revision=None, curation=None, offsets=None):
        with self._lock, self.transaction() as db:
            expected = self._revision if expected_revision is None else expected_revision
            revision, payload = db.execute("SELECT revision,state FROM v3_fact_state").fetchone()
            if self._revision_base + revision != expected:
                return False
            state = json.loads(payload)
            state["cursors"] = cursors
            if offsets is not None:
                state["offsets"] = offsets
            if curation is not None:
                state["curation"] = curation
            save_facts(db, facts)
            db.execute("UPDATE v3_fact_state SET state=?", (_encode(state),))
        return True

    def add(self, *args, **kwargs):
        # Base add uses the cached list without an explicit snapshot token.
        with self._lock:
            return super().add(*args, **kwargs)

    def delete(self, fact_id):
        with self._guard():
            return super().delete(fact_id)

    def clear_all(self):
        with self._guard():
            return super().clear_all()

    def get_all(self):
        return deepcopy(super().get_all())

    def get_active(self, now=None):
        return deepcopy(super().get_active(now))

    def get_by_id(self, fact_id):
        return deepcopy(super().get_by_id(fact_id))
