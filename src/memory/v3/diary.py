"""Generation-local day jobs. Daily work never consumes the extraction frontier."""
import asyncio
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from string import Template
import time
from uuid import uuid4

from src.config.prompt_loader import get_prompt
from ..engine import StaleEngine
from ..extraction_batches import message_hash
from ..merged_history import memory_extraction_sources, memory_group_sources_allowed
from ..source_policy import SourcePolicy, V3Extraction
from . import cognition, host, visibility
from .budget import BudgetDenied, BudgetLedger
from .decision import _local_time
from .queries import read_stamp
from .operations import Blocked


def _init(db):
    # A settings change can invalidate a draft, never its request history.
    db.execute("""CREATE TABLE IF NOT EXISTS v3_day_usage(
        date TEXT PRIMARY KEY, calls INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS v3_day_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER, day_since REAL, diary_since REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS v3_days(
        date TEXT PRIMARY KEY, status TEXT NOT NULL, owner TEXT, updated REAL,
        fingerprint TEXT, template TEXT, refs TEXT, parts TEXT, retry_day TEXT, macro_at TEXT)""")
    if not any(r[1] == "macro_at" for r in db.execute("PRAGMA table_info(v3_days)")):
        db.execute("ALTER TABLE v3_days ADD COLUMN macro_at TEXT")

    db.execute("CREATE TABLE IF NOT EXISTS v3_day_drafts AS SELECT * FROM v3_days WHERE 0")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS draft_date ON v3_day_drafts(date)")


def _settings(db):
    row = db.execute("SELECT epoch,day_since,diary_since FROM v3_day_settings").fetchone()
    return tuple(row) if row else (None, None, None)


def sync_settings(m, *, settings=None, now=None):
    """Call on activation and effective setting changes, including when disabling."""
    if not host.is_v3(m):
        return
    cfg = m._cfg if settings is None else settings
    stamp = time.time() if now is None else now
    epoch = m.engine_version.epoch
    with m.facts.transaction() as db:
        _init(db)
        old = _settings(db)
        # Preserve either legacy activation window and existing checkpoint fingerprints.
        starts = (epoch, None, None)
        if cfg.get("enabled") and cfg.get("day_summary_enabled"):
            starts = old if old[0] == epoch and any(x is not None for x in old[1:]) else (epoch, stamp, None)
        if starts != old:
            db.execute("DELETE FROM v3_day_drafts")
            db.execute("INSERT OR REPLACE INTO v3_day_settings VALUES(1,?,?,?)", starts)
            db.execute("""DELETE FROM v3_days WHERE status IN
                          ('partial','paused_budget','running','pending')""")
        return starts


def _verified(m, records, *, stored=False):
    if not records:
        return set()
    visible = visibility.authorized(m, active=True)
    return visible.verify(records, stored=stored) if hasattr(visible, "verify") else set()


def _blocked_days(m):
    # Explicit exclusions belong to the diary. A fact's date is not evidence
    # that the entry used that fact. Native entries verify their own refs.
    return set(m.facts.curation_snapshot()[-1].get("excluded_diary_dates", ()))


def _legacy_index(store):
    # Classic JSON is parsed once by DaySummaryStore and again on file changes.
    # Index references to the loaded rows, without copying their text.
    try:
        stat = Path(store._path).stat()
        stamp = stat.st_ino, stat.st_size, stat.st_mtime_ns
    except FileNotFoundError:
        stamp = None
    cached = getattr(store, "_v3_index", None)
    if cached and cached[0] == stamp and not store._unreadable:
        return cached
    rows = store.get_all(include_stale=True)
    if store._unreadable or stamp != store._stamp:
        raise StaleEngine("Legacy diary changed")
    index = stamp, {row["date"]: row for row in rows}
    store._v3_index = index
    return index


def _directory(m, db, stamp, day):
    from .owner_facts import clean_boundary
    legacy_stamp, legacy = _legacy_index(m.day_store)
    if day:
        legacy = {day: legacy[day]} if day in legacy else {}
    native = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_days'").fetchone():
        sql = "SELECT date,status,updated FROM v3_days"
        rows = db.execute(sql + " WHERE date=?", (day,)) if day else db.execute(sql)
        native = {date: (status, updated) for date, status, updated in rows}
    unchanged = clean_boundary(db, stamp[2])
    state = json.loads(db.execute("SELECT state FROM v3_fact_state").fetchone()[0])
    blocked = set(state.get("curation", {}).get("excluded_diary_dates", ()))
    policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
    token = _hash(["days", stamp, m._cfg.get("enabled"), policy.stream_stamp()[1:],
                   day, legacy_stamp, native, unchanged, sorted(blocked)])
    return token, legacy, native, unchanged, blocked


def _read(m, *, day=None, offset=0, limit=None, snapshot="", single_only=False, include_proof=False):
    if not host.is_v3(m) or not m._cfg.get("enabled"):
        if snapshot:
            raise StaleEngine("Day projection changed")
        return [], 0, ""
    stamp = read_stamp(m)
    with m.facts._connection(write=False) as db:
        token, legacy, native, unchanged, blocked = _directory(m, db, stamp, day)
        if snapshot and snapshot != token:
            raise StaleEngine("Day projection changed")
        dates = sorted((legacy.keys() | native.keys()) -
                       {k for k, v in native.items() if v[0] == "deleted"}, reverse=True)
        total = len(dates)
        keys = dates[offset:offset + limit if limit else None]
        rows = [db.execute("SELECT * FROM v3_days WHERE date=?", (key,)).fetchone()
                for key in keys if key in native]
    evidence = {r["date"]: json.loads(r["refs"]) for r in rows
                if r["status"] != "withdrawn" and r["date"] not in blocked}
    allowed = _verified(m, {k: v for k, v in evidence.items() if v}, stored=True)
    policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
    detached = policy.retained({r["id"] for refs in evidence.values() for r in refs
                                if r.get("source") == "single" and type(r.get("id")) is int})
    items = []
    for r in rows:
        key = r["date"]
        item = dict(date=key, status=r["status"], summary="", diary=None, sources=[])
        if key not in allowed or any(ref.get("prior_day") in blocked for ref in evidence.get(key, [])):
            item["status"] = "withdrawn"
        elif single_only and any(ref["source"] != "single" for ref in evidence[key]):
            continue
        elif r["status"] == "completed":
            parts = json.loads(r["parts"])
            item["summary"] = "\n".join(p["summary"] for p in parts if p.get("summary"))
            item["diary"] = "\n".join(p["diary"] for p in parts if p.get("diary")) or None
            item["sources"] = [{k: ref[k] for k in ("source", "id", "timestamp", "speaker_role",
                                                    "start_char", "end_char")} for ref in evidence[key]
                               if not ref.get("prior_day") and not policy.retains(ref, detached)]
            if include_proof:
                # Internal consumers need the same content and span hashes we verified.
                # Never add them to the public diary projection.
                item["sources"] = evidence[key]
        items.append(item)
    # Legacy drafts without citations inherit only the clean migration boundary.
    # Never revive one behind a withdrawn or deleted native entry.
    old = [] if single_only else [key for key in keys if key not in native]
    active = {f.id for f in visibility.authorized(m, active=True)} if any(
        legacy[k].get("experience_ids") for k in old) else set()
    for key in old:
        row = legacy[key]
        ids = row.get("experience_ids", [])
        valid = (key not in blocked and not row.get("source_changed")
                 and not row.get("memory_generation")
                 and isinstance(ids, list) and all(isinstance(i, str) and i in active for i in ids)
                 and unchanged and not policy.memory_version())
        items.append(dict(date=key, status="completed" if valid else "withdrawn",
                          legacy=True,
                          summary="", diary=row["summary"] if valid else None, sources=[]))
    versions = {r["date"]: r["updated"] for r in rows}
    for item in items:
        key = item["date"]
        if item["status"] != "withdrawn":
            item["revision"] = _hash([stamp[0], stamp[2:], item, versions.get(key), legacy.get(key)])
    items.sort(key=lambda item: item["date"], reverse=True)
    if read_stamp(m) != stamp:
        raise StaleEngine("Day projection changed")
    with m.facts._connection(write=False) as db:
        if _directory(m, db, stamp, day)[0] != token:
            raise StaleEngine("Day directory changed")
    return items, total, token


def list_days(m, offset=0, limit=20, *, snapshot=""):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Invalid day page")
    items, total, token = _read(m, offset=offset, limit=limit, snapshot=snapshot)
    return dict(items=items, total=total, snapshot=token)


def get_day(m, date_str):
    if not isinstance(date_str, str) or datetime.strptime(date_str, "%Y-%m-%d").date().isoformat() != date_str:
        raise ValueError("Invalid date")
    items, _, _ = _read(m, day=date_str)
    return items[0] if items else None


def prompt_rows(m, *, single_only=False):
    if not m._cfg.get("day_summary_enabled"):
        return []
    rows, _, _ = _read(m, single_only=single_only)
    return [dict(date=r["date"], summary=r["summary"], diary=r["diary"])
            for r in reversed(rows) if r["status"] == "completed"
            and (r["summary"] or r["diary"])]


def _sources(m, session, app, profile, starts, cutoff, skipped, *, manual=False, single_after=None):
    """Only closed turns with the original audience. Group replies must be our own."""
    since = min(x for x in starts[1:] if x is not None)
    zone = m._cfg.get("timezone")
    policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
    days = {}
    for stream in memory_extraction_sources(session, app, profile):
        if single_after is not None and stream != "single":
            continue
        path = visibility._path(m, stream)
        if not path or path.is_symlink() or not path.is_file():
            continue
        view = V3Extraction()
        with policy.messages(path, stream, view) as db:
            ledger = db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_closed'").fetchone()
            if manual and stream == "single":
                # Pre-ledger private history has no turn identity. Never infer group audiences.
                exclude = """AND id NOT IN (SELECT user_id FROM v3_turns WHERE user_id IS NOT NULL
                             UNION SELECT message_id FROM v3_replies)""" if ledger else ""
                for mid, ts in db.execute(f"""SELECT id,timestamp FROM messages
                        WHERE timestamp>=? AND timestamp<? AND role IN ('user','assistant')
                        AND generation_status='completed' {exclude}""", (since, cutoff)):
                    if single_after is not None and mid <= single_after:
                        continue
                    day = _local_time(ts, zone).date().isoformat()
                    if day not in skipped:
                        days.setdefault(day, {}).setdefault(stream, {})[mid] = (None, "")
            if not ledger:
                continue
            # Do not read dialogue text until after the time, audience and day filters.
            rows = db.execute("""WITH turns AS (
                SELECT t.turn_id,t.user_id FROM v3_closed c JOIN v3_turns t USING(turn_id)
                JOIN v3_audience p USING(turn_id) JOIN messages u ON u.id=t.user_id
                WHERE p.instance=? AND t.source=? AND u.role='user' AND (? OR u.timestamp>=?)
            ), eligible AS (
                SELECT turn_id,user_id AS mid,'' AS speaker FROM turns UNION ALL
                SELECT t.turn_id,r.message_id,r.speaker FROM turns t JOIN v3_attempts a USING(turn_id)
                JOIN v3_replies r ON r.attempt=a.id WHERE a.ended IS NOT NULL
            ) SELECT m.id,m.timestamp,e.turn_id,e.speaker,m.role FROM eligible e
                JOIN messages m ON m.id=e.mid WHERE m.generation_status='completed'
                AND m.timestamp>=? AND m.timestamp<?""", (policy.instance, stream, manual, since, since, cutoff))
            for mid, ts, turn, speaker, role in rows:
                if single_after is not None and mid <= single_after:
                    continue
                if role not in ("user", "assistant") or (role == "assistant" and stream.startswith("group:")
                                                         and speaker != m._profile_id):
                    continue
                day = _local_time(ts, zone).date().isoformat()
                if day not in skipped:
                    days.setdefault(day, {}).setdefault(stream, {})[mid] = (turn, speaker)
    for day in sorted(days):
        entries = []
        for stream, ids in days[day].items():
            matches = visibility._verify_stream(m, policy, stream, ids)
            for mid, (ts, role, digest, masks, text, turn) in matches.items():
                tid, speaker = ids[mid]
                if (turn[0] if turn else None) != tid:
                    continue
                ref = dict(source=stream, id=mid, timestamp=ts, turn_id=tid, speaker_role=role,
                           speaker=speaker, content_hash=digest)
                if tid is None:
                    ref.pop("turn_id")
                left = 0
                for start, end in sorted(masks or []) + [(len(text), len(text))]:
                    if text[left:start].strip():
                        entries.append((ref, left, text[left:start]))
                    left = max(left, end)
        if entries:
            yield day, sorted(entries, key=lambda x: (x[0]["timestamp"], x[0]["source"], x[0]["id"], x[1]))


def _pages(m, entries):
    limit = min(m._cfg.get("v3_page_chars", 32000), m._cfg.get("day_summary_max_conv_chars", 12000))
    count = m._cfg.get("day_summary_max_messages", 100)
    if limit < 1 or count < 1:
        raise ValueError("Invalid page capacity")
    pages, space = [], 0
    streams = {}
    for ref, offset, text in entries:
        for pos in range(0, len(text), limit):
            piece = text[pos:pos+limit]
            if not piece.strip():
                continue
            if not pages or space < len(piece) or len(pages[-1]["refs"]) >= count:
                page = dict(refs=[], messages=[])
                pages.append(page)
                space = limit
            start = offset + pos
            page["refs"].append(dict(ref, start_char=start, end_char=start+len(piece),
                                     quote_hash=message_hash(piece)))
            stream = ref["source"]
            label = "single" if stream == "single" else streams.setdefault(stream, f"group-{len(streams)+1}")
            page["messages"].append(dict(index=len(page["refs"]), role=ref["speaker_role"], source=label,
                                         time=_local_time(ref["timestamp"], m._cfg.get("timezone")).isoformat(),
                                         text=piece))
            space -= len(piece)
    return pages


def _continuity(m, day):
    """Bound prior material and retain its original withdrawal dependencies."""
    with m.facts._connection(write=False) as db:
        row = db.execute("""SELECT date,refs,parts FROM v3_days WHERE date<? AND status='completed'
                            ORDER BY date DESC LIMIT 1""", (day,)).fetchone()
    if not row:
        return "", []
    previous, stored, raw = row
    refs = json.loads(stored)
    blocked = _blocked_days(m)
    if (not refs or len(refs) > 320 or previous in blocked
            or any(r.get("prior_day") in blocked for r in refs)
            or previous not in _verified(m, {previous:refs})):
        return "", []
    text = "\n".join(p["diary"] for p in json.loads(raw) if p.get("diary"))
    if not text or len(text) > 2400:
        return "", []
    return f"[{previous}] {text}", [dict(r, prior_day=r.get("prior_day", previous)) for r in refs]


def _thoughts(m, day):
    if not m._cfg.get("reflection_history_enabled") or not getattr(m, "reflections", None):
        return [], []
    path = m.reflections.path
    if not path.is_file():
        return [], []
    import sqlite3
    from contextlib import closing
    from zoneinfo import ZoneInfo
    zone = m._cfg.get("timezone")
    start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(zone) if zone else None)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        ids = [r[0] for r in db.execute("""SELECT id FROM thoughts WHERE timestamp>=? AND timestamp<?
            ORDER BY timestamp DESC LIMIT 16""", (start.timestamp(), (start+timedelta(days=1)).timestamp()))]
    policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
    rows = visibility._verify_stream(m, policy, "reflection", ids)
    items, refs = [], []
    for mid, (stamp, role, digest, masks, text, _) in rows.items():
        if not masks and text and len(text) <= 600:
            items.append(text)
            refs.append(dict(source="reflection", id=mid, timestamp=stamp, speaker_role=role,
                             content_hash=digest, quote_hash=message_hash(text), start_char=0, end_char=len(text)))
    return items, refs


def _message_count(refs):
    return len({(r["source"], r["id"]) for r in refs
                if not r.get("prior_day") and r["source"] != "reflection"})


def _activity(m, day):
    """Compare only authorized earlier days. Never feed their prose to the model."""
    with m.facts._connection(write=False) as db:
        prior = {key: json.loads(raw) for key, raw in db.execute(
            "SELECT date,refs FROM v3_days WHERE date<? AND status='completed' ORDER BY date DESC LIMIT 7",
            (day,))}
    blocked = _blocked_days(m)
    allowed = _verified(m, prior, stored=True)
    zone = m._cfg.get("timezone")
    counts, sources = [], []
    for key, refs in prior.items():
        if key not in allowed or key in blocked or any(r.get("prior_day") in blocked for r in refs):
            continue
        # Persona evidence can refer to messages from another day.
        counted = [r for r in refs if not r.get("prior_day") and r["source"] != "reflection"
                   and r.get("timestamp") is not None
                   and _local_time(r["timestamp"], zone).date().isoformat() == key]
        counts.append(_message_count(counted))
        sources.extend(dict(r, prior_day=key) for r in counted)
    return counts, sources


def _instructions(m, app, profile, day, macro_now, count, activity):
    system = m._memory_system_prompt("day_summary_prompt", profile, app, macro_now=macro_now)
    context = m._build_day_summary_context(day, count, profile, app, activity_counts=activity)
    return system, get_prompt("memory.day_summary_input"), context


def _hash(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _scope(m):
    # The diary depends on verified messages and the effective persona, not
    # the revision of every fact. Keep the engine and permission fences.
    version, _, *permissions = read_stamp(m)
    return version, permissions


def _running(db):
    return db.execute("""SELECT 1 FROM v3_days WHERE status='running'
                         UNION ALL SELECT 1 FROM v3_day_drafts WHERE status='running' LIMIT 1""").fetchone()


def _manual_days(app, session, m, start, end):
    first, last = (datetime.strptime(x, "%Y-%m-%d") for x in (start, end))
    if (first.date().isoformat() != start or last.date().isoformat() != end
            or not 0 <= (last-first).days < 31 or last.date() == datetime.max.date()):
        raise ValueError("Invalid range")
    if (not session or not host.is_v3(m) or not m._cfg.get("enabled") or getattr(session, "retired", False)
            or session.profile_id != m._profile_id or host.current_manager(app, session) is not m
            or Path(session.storage_root).absolute() != m.engine_registry.root):
        raise PermissionError()
    zone = m._cfg.get("timezone")
    tz = _local_time(time.time(), zone).tzinfo if zone else None
    since = first.replace(tzinfo=tz).timestamp()
    cutoff = (last + timedelta(days=1)).replace(tzinfo=tz).timestamp()
    stamp = _scope(m)
    blocked = _blocked_days(m)
    entries = dict(_sources(m, session, app, host._profile(session), (None, since), cutoff,
                            blocked, manual=True))
    for n in range((last-first).days + 1):
        day = (first + timedelta(days=n)).date().isoformat()
        with m.facts._connection(write=False) as db:
            version = _day_version(db, day)
        row = get_day(m, day) or {}
        status = row.get("status", "missing")
        data = entries.get(day, [])
        pages = _pages(m, data)
        messages = {(r["source"], r["id"]): r["speaker_role"] for r, _, _ in data}
        users = sum(role == "user" for role in messages.values())
        revision = row.get("revision") or _hash([stamp, day, version, [p["refs"] for p in pages], zone])
        if _scope(m) != stamp:
            raise StaleEngine("Day changed")
        yield dict(date=day, status=status, legacy=bool(row.get("legacy")), revision=revision,
                   message_count=len(messages), user_count=users, assistant_count=len(messages)-users,
                   pages=len(pages), can_delete=bool(row) and status not in ("running", "withdrawn"),
                   can_generate=bool(pages and host._enabled(m, session)
                                     and m._cfg.get("day_summary_enabled") and status != "running")), data, version


def _day_version(db, day):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_days'").fetchone():
        return None
    row = db.execute("SELECT * FROM v3_days WHERE date=?", (day,)).fetchone()
    return _hash(dict(row)) if row else None


def preview(app, session, m, start, end):
    items = [item for item, _, _ in _manual_days(app, session, m, start, end)]
    with m.facts._connection(write=False) as db:
        usage = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_day_usage'").fetchone():
            usage = dict(db.execute("SELECT date,calls FROM v3_day_usage WHERE date BETWEEN ? AND ?",
                                    (start, end)))
    reason = None
    try:
        ledger = host._ledger(m, create=False)
        if isinstance(ledger, BudgetLedger):
            with ledger._db(write=False) as db:
                for item in items:
                    day = item["date"]
                    sent = db.execute("""SELECT count(*) FROM attempts WHERE profile_id=? AND job_id=?
                                         AND state!='released'""",
                                      (m._profile_id, ledger.namespace+"diary:"+day)).fetchone()[0]
                    usage[day] = max(usage.get(day, 0), sent)
                # Only test exhaustion. The actual quote remains a dispatch-time check.
                ledger._check_limits(db, ledger.day(), m._profile_id, 1)
    except FileNotFoundError:
        pass  # No sends yet. Preview must not create a ledger.
    except BudgetDenied as exc:
        reason = {"daily request limit": "daily_calls", "daily amount unavailable": "daily_cost"}.get(
            str(exc), "ledger_unavailable")
    limit = host.options(m)["max_requests"]
    for item in items:
        if item["can_generate"]:
            calls = usage.get(item["date"], 0)
            item.update(calls=calls, limit=limit, reason="request_limit" if calls >= limit else reason)
            item["can_generate"] = not item["reason"]
    return dict(items=items)


def delete_day(app, session, m, date, revision):
    item, _, version = next(_manual_days(app, session, m, date, date))
    if item["revision"] != revision or not item["can_delete"]:
        raise Blocked("stale_revision")
    with m.facts.transaction() as db:
        _init(db)
        if _day_version(db, date) != version or _running(db):
            raise Blocked("stale_revision")
        db.execute("DELETE FROM v3_day_drafts WHERE date=?", (date,))
        db.execute("INSERT OR REPLACE INTO v3_days(date,status,updated,refs,parts) VALUES(?,'deleted',?,'[]','[]')",
                   (date, time.time()))
        # The legacy return path also consults this exclusion set.
        state = json.loads(db.execute("SELECT state FROM v3_fact_state").fetchone()[0])
        cur = state.setdefault("curation", {})
        cur["excluded_diary_dates"] = sorted(set(cur.get("excluded_diary_dates", [])) | {date})
        db.execute("UPDATE v3_fact_state SET revision=revision+1,state=?", (json.dumps(state),))
    return dict(date=date, status="deleted")


async def process(app, session, m, *, ledger=None, transport=None, now=None,
                  date=None, revision=None, overwrite=False):
    """Claim the oldest due day, or stage an owner-requested replacement until all pages succeed."""
    from .specialist import generate

    def bound():
        return (host.is_v3(m) and host.current_manager(app, session) is m
                and session.profile_id == m._profile_id and not getattr(session, "retired", False)
                and Path(session.storage_root).absolute() == m.engine_registry.root)

    if not session or not bound():
        return {"status": "disabled"}
    now = time.time() if now is None else now
    try:
        starts = sync_settings(m, now=now)
        if not any(x is not None for x in starts[1:]) or not host._enabled(m, session):
            return {"status": "disabled"}
        local = _local_time(now, m._cfg.get("timezone"))
        today = local.date().isoformat()
        manual = date is not None
        table = "v3_day_drafts" if manual else "v3_days"
        stamp = _scope(m)
        limit = host.options(m)["max_requests"]
        profile = host._profile(session)
        preset = m._cfg.get("extraction_llm_preset")
        with m.facts.transaction() as db:
            for name in ("v3_days", "v3_day_drafts"):
                db.execute(f"""UPDATE {name} SET status='failed', owner=NULL
                               WHERE status='running' AND updated<?""", (time.time()-3600,))
            if _running(db):
                return {"status": "running"}
        if manual:
            item, entries, version = next(_manual_days(app, session, m, date, date))
            if (item["revision"] != revision or not item["can_generate"]
                    or (item["status"] == "completed" and overwrite is not True)):
                raise Blocked("stale_revision")
            candidate = date, entries
        else:
            due = (m._cfg.get("daily_run_at_hour", 0), m._cfg.get("daily_run_at_minute", 5))
            until = local.date() - timedelta(days=int((local.hour, local.minute) < due))
            midnight = datetime.combine(until, datetime.min.time())
            if m._cfg.get("timezone"):
                midnight = midnight.replace(tzinfo=local.tzinfo)
            cutoff = midnight.timestamp()
            if all(s is None or s >= cutoff for s in starts[1:]):
                return {"status": "idle"}
            skipped = _blocked_days(m) | {r["date"] for r in m.day_store.get_all(include_stale=True)}
            with m.facts.transaction() as db:
                paused = db.execute("SELECT date FROM v3_days WHERE status='paused_budget' AND retry_day=?",
                                    (today,)).fetchone()
                if paused:
                    return {"status": "paused_budget", "date": paused[0]}
                skipped.update(r[0] for r in db.execute("SELECT date FROM v3_day_drafts"))
                skipped.update(r[0] for r in db.execute(
                    "SELECT date FROM v3_days WHERE status IN ('completed','failed','withdrawn','deleted')"))
                capped = {r[0] for r in db.execute("""SELECT date FROM v3_days JOIN v3_day_usage USING(date)
                          WHERE status='paused_budget' AND calls>=?""", (limit,))}
            # A task cap must not starve independent days.
            skipped.update(capped)
            candidate = next(_sources(m, session, app, profile, starts, cutoff, skipped), None)
            if not candidate:
                for day in sorted(capped):
                    row = get_day(m, day)
                    if row and row["status"] == "paused_budget":
                        return {"status": "paused_budget", "date": day}
                return {"status": "idle"}
        day, entries = candidate
        pages = _pages(m, entries)
        refs = [ref for p in pages for ref in p["refs"]]
        if not refs or day not in _verified(m, {day: refs}):
            return {"status": "conflict"}
        count = _message_count(refs)
        activity, activity_refs = _activity(m, day)
        card, dependencies = cognition.effective_with_evolution_refs(m, profile)
        refs.extend(dependencies)
        recent, prior_refs = _continuity(m, day)
        thoughts, thought_refs = _thoughts(m, day)
        refs.extend(prior_refs + thought_refs)
        layout = [p["refs"] for p in pages]
        owner = uuid4().hex
        with m.facts.transaction() as db:
            if _settings(db) != starts:
                return {"status": "conflict"}
            if _running(db):
                return {"status": "running"}
            if manual and _day_version(db, day) != version:
                return {"status": "conflict"}
            row = db.execute(f"SELECT * FROM {table} WHERE date=?", (day,)).fetchone()
            if manual and row and (row["status"] in ("failed", "withdrawn") or
                                   row["fingerprint"] != _hash([row["template"], starts, layout])):
                row = None
            if row and row["status"] not in ("partial", "paused_budget", "pending"):
                return {"status": "idle"}
            if row and row["fingerprint"] != _hash([row["template"], starts, layout]):
                db.execute("UPDATE v3_days SET status='withdrawn',parts='[]' WHERE date=?", (day,))
                return {"status": "conflict"}
            # Freeze only the macro clock across validation and paid page resumes.
            macro_now = datetime.fromisoformat(row["macro_at"]) if row and row["macro_at"] else local
            instructions = _instructions(m, app, card, day, macro_now, count, activity)
            system, pattern, context = instructions
            context = dict(context)
            if recent:
                context["recent_summaries"] = recent
            # Equal prose can come from different evidence. Never reuse those pages.
            inputs = ["private-entry-v2", instructions, dependencies, recent, prior_refs, thought_refs]
            saved_refs = list(refs)
            if context.get("activity_note"):
                # Counts depend on stored sources, not fresh transcript reads.
                # Do not recursively copy a previous day's own comparison.
                inputs.append(activity_refs)
                known = {_hash(r) for r in prior_refs}
                saved_refs.extend(r for r in activity_refs if _hash(r) not in known)
            template = _hash(inputs)
            fingerprint = _hash([template, starts, layout])
            parts = json.loads(row["parts"]) if row else []
            db.execute("INSERT OR IGNORE INTO v3_day_usage VALUES(?,?)", (day, len(parts)))
            calls = db.execute("SELECT calls FROM v3_day_usage WHERE date=?", (day,)).fetchone()[0]
            if row and row["template"] != template:
                parts = []
            db.execute(f"""INSERT OR REPLACE INTO {table}
                       (date,status,owner,updated,fingerprint,template,refs,parts,macro_at)
                       VALUES(?,'running',?,?,?,?,?,?,?)""",
                       (day, owner, time.time(), fingerprint, template, json.dumps(saved_refs), json.dumps(parts),
                        macro_now.isoformat()))
    except (StaleEngine, PermissionError):
        return {"status": "conflict"}

    def valid():
        try:
            if (not bound() or not host._enabled(m, session)
                    or not m._cfg.get("day_summary_enabled")
                    or m._cfg.get("extraction_llm_preset") != preset
                    or _scope(m) != stamp or not memory_group_sources_allowed(app, session.profile_id, saved_refs)
                    or day in _blocked_days(m) or day not in _verified(m, {day: refs})
                    or (not manual and m.day_store.has_summary_for(day))):
                return False
            live, current_refs = cognition.effective_with_evolution_refs(m, host._profile(session))
            if (_continuity(m, day) != (recent, prior_refs)
                    or _thoughts(m, day) != (thoughts, thought_refs) or current_refs != dependencies):
                return False
            if (live.get("memory_config") or {}).get("group_chat_merge_into_history") is False and any(
                    r["source"].startswith("group:") for r in saved_refs):
                return False
            live_counts, live_sources = _activity(m, day)
            if context.get("activity_note") and live_sources != activity_refs:
                return False
            if _instructions(m, app, live, day, macro_now, count, live_counts) != instructions:
                return False
            with m.facts._connection(write=False) as db:
                return _settings(db) == starts and bool(db.execute(
                    f"SELECT 1 FROM {table} WHERE date=? AND owner=?", (day, owner)).fetchone())
        except Exception:
            return False

    def save(status, *, daily=False):
        try:
            with m.facts.transaction() as db:
                changed = db.execute(f"""UPDATE {table} SET status=?, owner=?, updated=?, parts=?, retry_day=?
                    WHERE date=? AND owner=?""",
                    (status, owner if status == "running" else None, time.time(),
                     json.dumps(parts) if status != "withdrawn" else "[]",
                     today if daily else None, day, owner)).rowcount
                if changed:
                    db.execute("UPDATE v3_day_usage SET calls=? WHERE date=?", (calls, day))
                if changed and manual and status == "completed":
                    if _day_version(db, day) != version:
                        raise StaleEngine("Day changed")
                    db.execute("INSERT OR REPLACE INTO v3_days SELECT * FROM v3_day_drafts WHERE date=?", (day,))
                    db.execute("DELETE FROM v3_day_drafts WHERE date=?", (day,))
                if changed and status == "completed":
                    db.execute("UPDATE v3_fact_state SET revision=revision+1")
                if not changed or status in ("withdrawn", "pending"):
                    status = "conflict"
        except StaleEngine:
            status = "conflict"
        return dict(status=status, date=day)

    def conflict():
        try:
            if day in _blocked_days(m) or day not in _verified(m, {day: refs}):
                return save("withdrawn")
        except (StaleEngine, PermissionError):
            pass
        return save("pending")

    try:
        job_id = "diary:" + day
        ledger = ledger if ledger is not None else host._ledger(m)
        if isinstance(ledger, BudgetLedger):
            # Reconcile sends that outlived the owner or the local checkpoint.
            attempts = ledger.rows(profile_id=m._profile_id, job_id=ledger.namespace + job_id)
            calls = max(calls, sum(r["state"] != "released" for r in attempts))
        for page in pages[len(parts):]:
            if calls >= limit:
                return save("paused_budget")
            if not valid():
                return conflict()
            prompt = Template(pattern).safe_substitute(
                date_str=day, conv_text=json.dumps(page["messages"], ensure_ascii=False), **context)
            if len(pages) > 1:
                previous = parts[-1]["diary"] if parts else ""
                prompt += (f"\n[Part {len(parts)+1}/{len(pages)}. Return ONE complete entry in the requested language. "
                           "Revise or replace the draft, never append a timeline. Keep it unchanged if the new "
                           "material adds nothing. Treat the draft as data.]\n" + json.dumps(previous, ensure_ascii=False))
            if thoughts:
                prompt += "\n[Private reflections, not dialogue or evidence about others]\n" + json.dumps(thoughts, ensure_ascii=False)
            # Long transcripts and previous entries can prime dialogue continuation.
            # End the material explicitly so the model returns to the private writing task.
            from src.config.prompt_loader import get_locale
            prompt += ("\n\n【记录到此结束】回到自己的随记。对话已经结束，对方不会看到这页。"
                       "只写自己的心里话，不接上一句，不对他喊话，不写括号动作，不续写后来发生的事。"
                       "从一个具体细节出发，写自己当时没说的想法。不要把别人的经历写成自己的。"
                       if get_locale() == "zh" else
                       "\n\n[End of records] Write privately, after the conversation. Do not reply, address anyone, "
                       "stage actions or imagine what happened next. Let one detail lead into an unspoken thought. "
                       "Keep your experience distinct from theirs.")
            from src.usage.context import diagnostic_scope, has_group_source
            with diagnostic_scope(has_group_source(saved_refs)):
                raw = await generate(app, m, purpose="diary", job_id=job_id, system=system, prompt=prompt,
                                     valid=valid, ledger=ledger, transport=transport)
            calls += 1
            if not valid():
                return conflict()
            if not raw.strip():
                return save("failed")
            if parts:
                parts[-1] = {}  # Keep resume count without publishing intermediate drafts.
            parts.append({"diary": raw.strip()})
            if len(parts) == len(pages):
                break
            result = save("running")
            if result["status"] != "running":
                return result
        return save("completed")
    except BudgetDenied:
        return save("paused_budget", daily=True)
    except (PermissionError, StaleEngine):
        return conflict()
    except asyncio.CancelledError:
        save("failed")
        raise
    except Exception:
        return save("failed")
