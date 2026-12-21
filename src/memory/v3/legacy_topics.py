"""Offline topic coverage. Import provenance never grants access."""
from contextlib import closing
from hashlib import sha256
import hmac
import json
import sqlite3

from ..engine import EngineVersion, StaleEngine, _legacy_path
from ..long_term_store import valid_category
from . import return_path, topics, visibility
from .queries import read_stamp


def classify(fact, row):
    """Only current explicit labels, never guessed from text, tags or previous versions."""
    for basis, values in (("topic", (fact.timeline.get("topic"), row.get("topic"))),
                          ("domain", (fact.timeline.get("domain"), row.get("domain"))),
                          ("category", (fact.category,))):
        for value in values:
            if not isinstance(value, str) or not value.strip():
                continue
            name = topics._clean(value)
            if name.casefold() == "other" or (basis == "category" and not valid_category(name)):
                continue
            return fact.id, fact.record_version, basis, name
    return fact.id, fact.record_version, "pending", None


def write(db, facts, plan):
    by_id = {f.id: f for f in facts}
    db.execute("CREATE TABLE v3_legacy_ids(fact_id TEXT PRIMARY KEY)")
    db.executemany("INSERT INTO v3_legacy_ids VALUES(?)", [(key,) for key in by_id])
    db.execute("""CREATE TABLE v3_legacy_topics(
        fact_id TEXT PRIMARY KEY, version INTEGER NOT NULL, basis TEXT NOT NULL, label TEXT)""")
    db.executemany("INSERT INTO v3_legacy_topics VALUES(?,?,?,?)", plan)
    for key, _, _, name in plan:
        if name:
            topics.assign(db, by_id[key], name, [])


def verify(db, facts, plan):
    ids = db.execute("SELECT fact_id FROM v3_legacy_ids ORDER BY fact_id").fetchall()
    coverage = db.execute("SELECT * FROM v3_legacy_topics ORDER BY fact_id").fetchall()
    names = {}
    members = []
    for key, _, _, name in plan:
        if name:
            folded = name.casefold()
            tid = "t_" + topics._hash(folded)[:32]
            names.setdefault(folded, (name, tid))
            members.append((key, 0, tid))
    if (ids != sorted((f.id,) for f in facts) or coverage != sorted(plan)
            or sorted(db.execute("SELECT * FROM topic_member")) != sorted(members)
            or sorted(db.execute("SELECT * FROM topic_name")) != sorted((k, *v) for k, v in names.items())
            or sorted(db.execute("SELECT name,id,scope,redirect FROM topic")) !=
               sorted((name, tid, "", None) for name, tid in names.values())
            or any(db.execute("SELECT 1 FROM " + table + " LIMIT 1").fetchone()
                   for table in ("topic_edge", "topic_digest", "topic_coverage"))):
        raise StaleEngine("Invalid legacy topic coverage")


def _origin(app, session, m):
    """Authenticate the same origin as return_path, without preparing a replay."""
    v = m.engine_version
    _, path, key = return_path._context(app, session, m, v.generation)
    sealed = path.read_bytes()
    data = sealed[32:]
    if not hmac.compare_digest(sealed[:32], hmac.digest(key, b"return-v1" + data, "sha256")):
        raise StaleEngine("Invalid return signature")
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(data)
        (token, stamp, diary, archives), = db.execute("SELECT version,facts,diary,archives FROM origin")
    old = EngineVersion(**json.loads(token))
    if (old.profile_instance != v.profile_instance or old.profile_id != v.profile_id
            or old.epoch + 1 != m.engine_registry.generation_epoch(v) or not stamp):
        raise StaleEngine("Wrong migration origin")
    root = _legacy_path(m.engine_registry, old)
    raw = return_path._direct(root / return_path._FACTS).read_bytes()
    if (sha256(raw).hexdigest() != stamp or return_path._hash(root / return_path._DIARY) != diary
            or return_path._hash(root / "memory_changelog.json") != json.loads(archives)["log"]):
        raise StaleEngine("Legacy files changed")
    rows = json.loads(raw)["facts"]
    ids = {row["id"] for row in rows}
    if len(ids) != len(rows) or not all(isinstance(i, str) and i.strip() for i in ids):
        raise StaleEngine("Invalid migration IDs")
    return {row["id"]: row for row in rows}, json.loads(archives), sealed[:32]


def _origin_ids(app, session, m):
    rows, _, signature = _origin(app, session, m)
    return set(rows), signature


def _has_ids(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_legacy_ids'").fetchone())


def _candidates(app, session, m):
    stamp = read_stamp(m)
    with m.facts._connection(write=False) as db:
        if _has_ids(db):
            return None
    ids, signature = _origin_ids(app, session, m)
    facts = [f for f in visibility.authorized(m, active=True) if f.id in ids]
    if stamp != read_stamp(m):
        raise StaleEngine("Migration view changed")
    return facts, stamp, signature


_INVALID = (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, StaleEngine)


def can_backfill(app, session, m):
    """Read-only availability probe. A later write must independently revalidate."""
    try:
        candidate = _candidates(app, session, m)
        return bool(candidate and candidate[0])
    except _INVALID:
        return False


def backfill(app, session, m):
    """One transaction, no fact writes. Return counts for this invocation only."""
    counts = dict(total=0, assigned=0, preserved=0, pending=0)
    try:
        candidate = _candidates(app, session, m)
        if not candidate or not candidate[0]:
            return counts
        facts, stamp, signature = candidate
        with m.facts.transaction() as db:
            if _has_ids(db):
                return counts
            if stamp != read_stamp(m):
                raise StaleEngine("Migration view changed")
            db.execute("CREATE TABLE v3_legacy_ids(fact_id TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO v3_legacy_ids VALUES(?)", [(f.id,) for f in facts])
            counts["total"] = len(facts)
            assigned = {r[0] for r in db.execute("SELECT DISTINCT fact_id FROM topic_member")}
            for f in facts:
                if f.id in assigned:
                    counts["preserved"] += 1
                    continue
                name = classify(f, {})[-1]
                if name:
                    topics.assign(db, f, name, [])
                    counts["assigned"] += 1
                else:
                    counts["pending"] += 1
            ids, current_signature = _origin_ids(app, session, m)
            visible = [f for f in visibility.authorized(m, active=True) if f.id in ids]
            if current_signature != signature or visible != facts or stamp != read_stamp(m):
                raise StaleEngine("Migration view changed")
        return counts
    except _INVALID as exc:
        raise StaleEngine("Cannot verify migration baseline or current view") from exc
