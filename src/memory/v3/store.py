"""Generation-local fact storage. All write helpers use the caller's transaction."""
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
import json
from pathlib import Path
import re
import sqlite3
from threading import RLock
import time
import uuid

from ..engine import EngineRegistry, EngineVersion, StaleEngine
from ..long_term_store import LongTermFact, LongTermStore, _WRITE_LOCK, _restore_fields
from ..source_guard import epoch, revoke
from .api_guard import version_key


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def load_facts(db: sqlite3.Connection) -> list[LongTermFact]:
    rows = db.execute("SELECT payload FROM v3_facts ORDER BY position")
    return [LongTermFact.from_dict(json.loads(row[0])) for row in rows]


def save_facts(db: sqlite3.Connection, facts: list[LongTermFact], *, incremental=False) -> None:
    """Default to full replacement for import, restore and legacy callers."""
    if incremental:
        return save_delta(db, facts)
    if not db.in_transaction:
        raise RuntimeError("Fact writes require a transaction")
    ids = {fact.id for fact in facts}
    if len(ids) != len(facts) or not all(isinstance(key, str) and key for key in ids):
        raise ValueError("Invalid or repeated fact ID")
    rows = [(fact.id, index, _encode(fact.to_dict())) for index, fact in enumerate(facts)]
    old = dict(db.execute("SELECT id,payload FROM v3_facts"))
    removed = [(key,) for key in old if key not in ids]
    changed = {key for key, _, payload in rows if key in old and payload != old[key]}
    _persist(db, facts, rows, changed, removed)


def load_fact(db, key):
    row = db.execute("SELECT payload FROM v3_facts WHERE id=?", (key,)).fetchone()
    if not row:
        return None
    fact = LongTermFact.from_dict(json.loads(row[0]))
    if fact.id != key:
        raise ValueError("Mismatched fact ID")
    return fact


def save_delta(db, facts, *, removed=(), positions=None):
    """Only explicit removals delete rows. Existing positions may have gaps."""
    if not db.in_transaction:
        raise RuntimeError("Fact writes require a transaction")
    removed = set(removed)
    positions = positions or {}
    ids = {f.id for f in facts}
    if (len(ids) != len(facts) or ids.intersection(removed) or positions.keys() - ids
            or any(type(pos) is not int or pos < 0 for pos in positions.values())
            or not all(isinstance(k, str) and k for k in ids.union(removed))):
        raise ValueError("Invalid or repeated fact ID")
    rows, changed = [], set()
    next_position = None
    for fact in facts:
        old = db.execute("SELECT position,payload FROM v3_facts WHERE id=?", (fact.id,)).fetchone()
        payload = _encode(fact.to_dict())
        if old:
            position = positions.get(fact.id, old[0])
            if payload != old[1]:
                changed.add(fact.id)
            elif position == old[0]:
                continue
        else:
            if next_position is None:
                last = db.execute("SELECT COALESCE(MAX(position),-1) FROM v3_facts").fetchone()[0]
                next_position = max(last, max(positions.values(), default=-1)) + 1
            position = next_position
            next_position += 1
        rows.append((fact.id, position, payload))
    if rows or removed:
        _persist(db, facts, rows, changed, [(k,) for k in removed])


def _persist(db, facts, rows, changed, removed):
    # The temporary marker follows command savepoints. Failed command groups
    # must not retire good caches or summaries.
    if (removed or changed) and db.execute(
            "SELECT 1 FROM sqlite_temp_master WHERE name='projection_changed'").fetchone():
        from . import topics
        db.execute("INSERT OR IGNORE INTO projection_changed VALUES(1)")
        # Text written from a record goes when that record is taken away, not when it is corrected.
        if removed or any(f.id in changed and f.archive_reason in ("forgotten", "source_changed") for f in facts):
            db.execute("INSERT OR IGNORE INTO projection_changed VALUES(3)")
        for key, in removed:
            topics.invalidate(db, key)
        for f in facts:
            if f.id in changed and f.archive_reason != "consolidated":
                topics.invalidate(db, f.id)
    if (removed or changed) and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_activity_span'").fetchone():
        db.executemany("DELETE FROM v3_activity_span WHERE fact_id=?",
                       [*removed, *((key,) for key in changed)])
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


def restore_metadata(db, fact):
    """Follow only recorded metadata edits. Never cross a correction or a user lock."""
    from . import topics
    if (not fact.is_active() or fact.is_manual or fact.pinned or fact.curation_protected
            or not db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_metadata'").fetchone()):
        return None
    version = fact.record_version
    while version > 1:
        row = db.execute("SELECT previous,memberships FROM v3_metadata WHERE fact_id=? AND version=?",
                         (fact.id, version)).fetchone()
        if not row or not 1 <= row[0] < version:
            return None
        version, memberships = row
        prior = fact.versions[version - 1]
        if prior.get("source_changed"):
            continue
        restored = LongTermFact.from_dict(prior)
        if (restored.id != fact.id or not restored.is_active() or not restored.evidence
                or not all(ref in fact.evidence for ref in restored.evidence)
                or restored.content != fact.content or restored.timeline.get("metrics") != fact.timeline.get("metrics")):
            return None
        restored.versions = [*fact.versions, dict(fact.snapshot(), source_changed=True)]
        restored.updated_at = time.time()
        # A later owner assignment is independent of the withdrawn model edit.
        if not topics.owner_assigned(db, fact.id):
            names = json.loads(memberships)
            if names:
                topics.assign(db, restored, names[0], names[1:], restore=True)
            else:
                db.execute("DELETE FROM topic_member WHERE fact_id=?", (fact.id,))
        # A subsequent withdrawal may also revoke an earlier metadata edit.
        db.execute("""INSERT INTO v3_metadata SELECT fact_id,?,previous,memberships
                      FROM v3_metadata WHERE fact_id=? AND version=?""",
                   (restored.record_version, fact.id, version))
        return restored
    return None


def withdraw_sources(root, stream, ids=None, *, span=None, instance="", retire=True):
    """Retire citations across live and dormant generations of this instance.

    The caller has already committed the authoritative restriction. Never
    activate a generation, create a missing database or follow a redirect.
    """
    from . import topics
    from ..source_policy import intersects_mask

    root = Path(root).resolve()
    base = root / "memory_v3"
    if not base.is_dir() or base.resolve() != base:
        return []
    marker = root / ".memory-instance"
    if marker.is_symlink() or not marker.is_file():
        return []
    current = marker.read_text("ascii")
    if not current or (instance and instance != current):
        return []

    def affected(ref):
        if not isinstance(ref, dict) or ref.get("source") != stream:
            return False
        if ids is not None and ref.get("id") not in ids:
            return False
        return span is None or intersects_mask([span], ref.get("start_char"), ref.get("end_char"))

    generations = []
    for folder in base.iterdir():
        path = folder / "memory.sqlite3"
        if not re.fullmatch("[a-f0-9]{32}", folder.name) or path.resolve() != path or not path.is_file():
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT instance,generation FROM v3_fact_state WHERE singleton=1").fetchone() != (
                    current, folder.name):
                continue
            generations.append(folder)
            # Consolidation may cite a separate instruction, independent of
            # the member facts. Its removal retires only the digest.
            for digest, refs in db.execute(
                    "SELECT result_id,evidence FROM v3_changes WHERE action='consolidate'"):
                if any(map(affected, json.loads(refs))):
                    db.execute("UPDATE topic_digest SET stale=1 WHERE id=?", (digest,))
            if not retire:
                continue
            updates = []
            for key, payload in db.execute("SELECT id,payload FROM v3_facts"):
                data = json.loads(payload)
                changed = False
                for version in data.get("versions", []):
                    if (isinstance(version, dict) and not version.get("source_changed")
                            and any(map(affected, version.get("evidence", [])))):
                        version["source_changed"] = True
                        changed = True
                if data.get("archive_reason") != "source_changed" and any(map(affected, data.get("evidence", []))):
                    topics.invalidate(db, key)
                    restored = restore_metadata(db, LongTermFact.from_dict(data))
                    if restored:
                        data = restored.to_dict()
                    else:
                        data.update(archived=True, archive_reason="source_changed", archive_note="",
                                    archive_revision=uuid.uuid4().hex, merged_into=None,
                                    merged_source_version="", merged_target_version="")
                    changed = True
                if changed:
                    updates.append((_encode(data), key))
            if updates:
                db.executemany("UPDATE v3_facts SET payload=? WHERE id=?", updates)
                db.execute("UPDATE v3_fact_state SET revision=revision+1")
            # A relation may rely on a third message cited by neither endpoint.
            for rowid, evidence in db.execute("SELECT rowid,evidence FROM topic_edge WHERE active"):
                for ref in json.loads(evidence):
                    source, _, mid = ref.partition("#")[0].rpartition(":")
                    if source == stream and (ids is None or not mid.isdecimal() or int(mid) in ids):
                        db.execute("UPDATE topic_edge SET active=0,version=version+1 WHERE rowid=?", (rowid,))
                        break
    return generations


def _init_catalog_revision(db):
    """A catalog edit invalidates projections, never a fact-only write token."""
    db.execute("""CREATE TABLE IF NOT EXISTS v3_catalog_state(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO v3_catalog_state VALUES(1,0)")
    # Derived activity annotations are scoped to a single authorized fact version.
    db.execute("""CREATE TABLE IF NOT EXISTS v3_activity_span(
        fact_id TEXT PRIMARY KEY, revision TEXT NOT NULL, first_char INTEGER NOT NULL,
        last_char INTEGER NOT NULL)""")
    existing = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    for table in ("v3_activity_span", "topic", "topic_name", "topic_member", "topic_edge", "topic_digest", "topic_coverage"):
        for event in ("INSERT", "UPDATE", "DELETE"):
            # Replace the previous experimental fences on reopen, atomically.
            old = f"fence_{table}_{event}"
            if old in existing:
                db.execute(f"DROP TRIGGER {old}")
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS catalog_{table}_{event}
                AFTER {event} ON {table} BEGIN
                UPDATE v3_catalog_state SET revision=revision+1 WHERE singleton=1;
                END""")


def projection_revisions(db):
    """Read both counters from the same SQLite snapshot."""
    row = db.execute("""SELECT f.revision,c.revision FROM v3_fact_state f
        CROSS JOIN v3_catalog_state c WHERE f.singleton=1 AND c.singleton=1""").fetchone()
    if row is None:
        raise StaleEngine("Missing projection revision")
    return tuple(row)


class _FactConnection(sqlite3.Connection):
    """Bind source checks to the open profile, including during scheduler revalidation."""
    policy = None


class V3Store(LongTermStore):
    def __init__(self, registry: EngineRegistry, version: EngineVersion):
        if version.engine != "v3":
            raise StaleEngine("V3 pointer required")
        self.registry = registry
        self.version = version
        # Keep legacy integer fact revisions. Projection tokens pair the
        # generation-bound fact revision with the independent catalog counter.
        self._revision_base = int(version_key(version), 16) << 64
        self.path = registry.root / "memory_v3" / version.generation / "memory.sqlite3"
        self._lock = RLock()
        with self._connection(create=True) as db:
            from . import operations, runner, scheduler, topics
            for module in (operations, scheduler, topics, runner):
                module.init(db)
            db.execute("CREATE INDEX IF NOT EXISTS v3_fact_position ON v3_facts(position)")
            _init_catalog_revision(db)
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
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True,
                                         factory=_FactConnection)) as db, db:
                from ..source_policy import SourcePolicy
                db.policy = SourcePolicy(self.registry.root, self.version.profile_instance,
                                         profile_id=self.version.profile_id)
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if create:
                    _init(db, self.version)
                row = db.execute("SELECT instance,generation FROM v3_fact_state WHERE singleton=1").fetchone()
                if not row or tuple(row) != (self.version.profile_instance, self.version.generation):
                    raise StaleEngine("Wrong memory database")
                if write:
                    initial_epoch = epoch(self.registry.root)
                    db.execute("CREATE TEMP TABLE projection_changed(id INTEGER PRIMARY KEY)")
                yield db
                if write and db.execute("SELECT 1 FROM projection_changed").fetchone():
                    from .owner_facts import preserve_grants
                    if not preserve_grants(self, db, initial_epoch):
                        revoke(self.registry.root)

    def transaction(self):
        """Short synchronous unit of work. Do not commit or await inside it."""
        return self._connection()

    def _load(self):
        self._refresh()

    def _refresh(self):
        with self._lock, self._connection(write=False) as db:
            fact_revision, catalog_revision = projection_revisions(db)
            revision = self._revision_base + fact_revision
            if revision == self._revision:
                return catalog_revision
            state = json.loads(db.execute("SELECT state FROM v3_fact_state").fetchone()[0])
            facts = load_facts(db)
            with _WRITE_LOCK:
                self._facts = facts
                self._cursors = state.get("cursors", {})
                self._offsets = state.get("offsets", {})
                self._curation = state.get("curation", {})
                self._revision = revision
            return catalog_revision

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
        """Raw management snapshot. Model callers must use visibility.authorized."""
        return deepcopy(super().get_all())

    def read_snapshot(self):
        with self._lock:
            catalog = self._refresh()
            return (self._revision, catalog), deepcopy(self._facts)

    def snapshot_current(self, token):
        try:
            with self._connection(write=False) as db:
                revision, catalog = projection_revisions(db)
                return token == (self._revision_base + revision, catalog)
        except (StaleEngine, sqlite3.Error, OSError):
            return False

    def restore_version(self, fact_id, version_index, expected_revision):
        # V3 archive/forget saves the pre-transition version. User restoration
        # must atomically restore visibility as well as the selected assertion.
        revision, cursors, facts, state = self.curation_snapshot()
        fact = self._fact_for_action(facts, fact_id, expected_revision)
        if not fact or fact.archive_reason not in ("archived", "forgotten"):
            return super().restore_version(fact_id, version_index, expected_revision)
        if type(version_index) is not int or not 0 <= version_index < len(fact.versions):
            return False
        selected = fact.versions[version_index]
        restored = _restore_fields(selected, fact)
        if not restored or selected.get("archived") or selected.get("merged_into"):
            return False
        fact.versions.append(fact.snapshot())
        for field, value in restored.items():
            setattr(fact, field, value)
        fact.archived, fact.archive_reason, fact.archive_revision = False, "", ""
        fact.updated_at = time.time()
        return self.apply_curation(revision, facts, cursors, state)

    def get_active(self, now=None):
        return deepcopy(super().get_active(now))

    def get_recallable(self, now=None):
        """Legacy adapters have no live group/reflect permissions."""
        from types import SimpleNamespace
        from ..source_policy import SourcePolicy
        from .visibility import authorized
        # A standalone management store may have manual diary date links
        # before there is a conversation. They are not model citations.
        root = self.registry.root
        policy = SourcePolicy(root, self.version.profile_instance, profile_id=self.version.profile_id)
        if not (root / "chat_records.db").exists() and not policy.path.exists() and policy.permits_projection():
            return [f for f in self.get_active(now) if f.is_manual and f.source == "manual"
                    and not f.versions and not f.merged_into and not f.archive_reason
                    and not f.timeline and (f.expires_at is None or f.expires_at > time.time())
                    and all(isinstance(r, dict) and r.get("source") == "single"
                            and set(r) == {"source", "id", "timestamp"} for r in f.evidence)]
        manager = SimpleNamespace(facts=self, engine_version=self.version, _storage_root=self.registry.root,
                                  _profile_id=self.version.profile_id, _cfg={"group_chat_merge_into_history": False})
        return [f for f in authorized(manager, active=True) if f.expires_at is None
                or now is None or f.expires_at > now]

    def get_by_id(self, fact_id):
        return deepcopy(super().get_by_id(fact_id))
