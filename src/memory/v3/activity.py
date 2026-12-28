"""Local, reversible links to owner records. No prompt text or file contents in the index."""
from hashlib import sha256
import json
import sqlite3
import time

from src.memory.engine import StaleEngine
from . import topics


def _owner(manager, session, app):
    pid = session.profile_id
    version = getattr(manager, "engine_version", None)
    rt = getattr(app.state, "agent_runtime", None)
    if (not rt or getattr(rt, "_closed", True) or getattr(session, "retired", False) or session.id != pid
            or not version or version.engine != "v3" or not version.profile_instance
            or version.profile_id != pid or manager._profile_id != pid or not manager._cfg.get("enabled")
            or getattr(app.state, "memory_managers", {}).get(pid) is not manager
            or not rt.autonomy.enabled(session) or manager.engine_registry.inspect() != version):
        return None
    return rt


def _live(rt, session, instance):
    """Re-read originals, including for validation. Never call Projects.list (restart repair)."""
    pid = session.profile_id
    access = rt.access_for(pid)
    skills = rt.skills.db.items(pid) if access.get("skills_enabled") else []
    projects = rt.projects.db.items(pid) if access.get("projects_enabled") else []
    runs = {s["source_run"] for s in skills}
    runs.update(s["applied_run"] for s in skills if s.get("applied_run"))
    hidden = rt.store.hidden_project_runs(pid, runs)
    runs.update(p["last_run"] for p in projects if p["last_run"])
    sources = rt.store.activity_sources(pid, instance, runs)
    revision = rt.store.revision(pid)
    for s in skills:
        if s.get("profile_instance") != instance or s["source_run"] not in sources:
            continue
        event = s.get("event_kind", "proposed")
        run = s["applied_run"] if event == "applied" else s["source_run"]
        if (run in hidden or s["source_run"] in hidden or run not in sources or sources[run]["state"] != "completed"
                or sources[s["source_run"]]["state"] != "completed"):
            continue
        yield "skill", s, event, run, "visible" if s["state"] in ("candidate","verified") else "hidden"
    for p in projects:
        if (p.get("profile_instance") != instance or p["revision"] != revision
                or p["origin"] != "reflection" or (p["last_run"] and p["last_run"] not in sources)):
            continue
        # Only the project identity and phase. No unshared results, goals, paths or next steps.
        event = p["state"]
        visibility = "visible"
        if not p["share"] or p.get("inflight"):
            visibility = "hidden"
        elif p["last_run"] and p.get("shared") != p["last_run"]:
            visibility = "internal"
        if event == "active":
            event = "progress" if p["last_run"] else "started"
        yield "project", p, event, p["last_run"], visibility
    if not access.get("web_enabled") or not rt.autonomy.research_enabled(session):
        return
    from src.agent.public_topics import public_subject
    for run, source in sources.items():
        expires = source["expires"]
        catalog = rt.autonomy.public_topics
        title = public_subject(source["public_topic_id"], catalog) if catalog is not None else "Public research"
        if catalog is None and source["pending"]:
            evidence = rt.store.pending_discovery(session.profile_id, run)
            if evidence and evidence.get("sources"):
                title = evidence["sources"][0].get("title") or title
        if not title or not expires or expires <= time.time():
            continue
        shared = bool(source["assistant_message_id"])
        # Sharing is tied to this exact public research run.
        if shared or source["pending"]:
            row = dict(id=run, version=2 if shared else 1, updated=expires-86400, title=title,
                       state="shared" if shared else "curious", expires=expires)
            yield "discovery", row, row["state"], run, "visible" if shared else "internal"


def _ref(kind, row, event, run, visibility, instance, tid):
    ref = dict(object_type=kind, object_id=row["id"], object_revision=row.get("event_revision", row["version"]),
               title=row["title"], topic_id=tid, state=row["state"], event_kind=event,
               occurred_at=row.get("occurred_at", row["updated"]), visibility=visibility)
    if kind == "skill":
        ref["method_revision"] = row["method_revision"]
    if kind == "discovery":
        ref["expires"] = row["expires"]
    ref["notification_id"] = sha256(json.dumps(
        [instance, run, ref], sort_keys=True).encode()).hexdigest()
    return ref


def check(manager, session, app, items):
    """No facts connection, owner writes or message lookups inside runner.validate."""
    if not isinstance(items, list) or len(items) > 8:
        return False
    if not items:
        return True
    try:
        rt = _owner(manager, session, app)
        if not rt:
            return False
        instance = manager.engine_version.profile_instance
        live = {(kind, row["id"]): (kind, row, event, run, visibility)
                for kind, row, event, run, visibility in _live(rt, session, instance)
                if visibility != "hidden"}
        for item in items:
            record = live.get((item["object_type"], item["object_id"]))
            if not record or _ref(*record, instance, item["topic_id"]) != item:
                return False
        return True
    except (StaleEngine, KeyError, TypeError, AttributeError, OSError, ValueError, sqlite3.Error, RuntimeError):
        return False


def _index(db, pid, instance, records, query):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_activity(
        profile_id TEXT, profile_instance TEXT, object_type TEXT, object_id TEXT,
        object_revision INTEGER, notification_id TEXT UNIQUE, event_kind TEXT, occurred_at REAL,
        source_run TEXT, visibility TEXT, topic_id TEXT, method_revision INTEGER,
        PRIMARY KEY(profile_instance,object_type,object_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS activity_topic ON v3_activity(topic_id)")
    roots = topics._roots(db)
    names = {key: roots[tid] for key, tid in db.execute("SELECT key,topic_id FROM topic_name")}
    matched = set()
    result = []
    latest = {}
    for record in records:
        kind, row = record[:2]
        key = kind, row["id"]
        if key not in latest or row["version"] > latest[key][1]["version"]:
            latest[key] = record
    for kind, row, event, run, visibility in latest.values():
        label = topics._clean(row.get("topic") or row["title"]).casefold()
        tid = names.get(label) or "t_" + topics._hash(label)[:32]
        ref = _ref(kind, row, event, run, visibility, instance, tid)
        db.execute("""INSERT INTO v3_activity VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(profile_instance,object_type,object_id) DO UPDATE SET
                object_revision=excluded.object_revision,notification_id=excluded.notification_id,
                event_kind=excluded.event_kind,occurred_at=excluded.occurred_at,
                source_run=excluded.source_run,visibility=excluded.visibility,
                topic_id=excluded.topic_id,method_revision=excluded.method_revision
            WHERE excluded.object_revision>=object_revision AND notification_id<>excluded.notification_id""",
            (pid, instance, kind, row["id"], ref["object_revision"], ref["notification_id"], event,
             ref["occurred_at"], run, visibility, tid, ref.get("method_revision")))
        if visibility == "hidden" or (query and visibility != "visible"):
            continue
        if not db.execute("SELECT 1 FROM v3_activity WHERE notification_id=?",
                          (ref["notification_id"],)).fetchone():
            continue
        if query and (query == label or names.get(query) == tid or roots.get(query, query) == tid):
            matched.add(tid)
        result.append(ref)
    if query:
        result = [r for r in result if r["topic_id"] in matched or r["object_id"] == query]
    return sorted(result, key=lambda r: (-r["occurred_at"], r["notification_id"]))[:8]


def _collect(manager, session, app, query):
    try:
        rt = _owner(manager, session, app)
        if not rt:
            return []
        instance = manager.engine_version.profile_instance
        records = list(_live(rt, session, instance))
        if not records:
            return []
        with manager.facts.transaction() as db:
            return _index(db, session.profile_id, instance, records, query)
    except (StaleEngine, OSError, ValueError, sqlite3.Error, RuntimeError):
        return []


def ingest(manager, session, app):
    """Call only for an already admitted page. Repeated reads do not consume evidence."""
    return _collect(manager, session, app, "")


def related(manager, session, app, query):
    """Resolve only an exact topic address or object ID."""
    if not isinstance(query, str) or not query.strip():
        return []
    return _collect(manager, session, app, topics._clean(query[-2000:]).casefold())
