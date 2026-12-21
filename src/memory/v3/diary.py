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
            db.execute("INSERT OR REPLACE INTO v3_day_settings VALUES(1,?,?,?)", starts)
            db.execute("""DELETE FROM v3_days WHERE status IN
                          ('partial','paused_budget','running','pending')""")
        return starts


def _verified(m, records):
    if not records:
        return set()
    visible = visibility.authorized(m, active=True)
    return visible.verify(records) if hasattr(visible, "verify") else set()


def _read(m, *, day=None, offset=0, limit=None):
    if not host.is_v3(m) or not m._cfg.get("enabled"):
        return [], 0
    stamp = read_stamp(m)
    with m.facts._connection(write=False) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_days'").fetchone():
            return [], 0
        total = db.execute("SELECT count(*) FROM v3_days").fetchone()[0]
        if day:
            rows = db.execute("SELECT * FROM v3_days WHERE date=?", (day,)).fetchall()
        else:
            rows = db.execute("SELECT * FROM v3_days ORDER BY date DESC LIMIT ? OFFSET ?",
                              (-1 if limit is None else limit, offset)).fetchall()
    blocked = m.facts.excluded_diary_dates()
    evidence = {r["date"]: json.loads(r["refs"]) for r in rows
                if r["status"] != "withdrawn" and r["date"] not in blocked}
    allowed = _verified(m, {k: v for k, v in evidence.items() if v})
    items = []
    for r in rows:
        key = r["date"]
        item = dict(date=key, status=r["status"], summary="", diary=None, sources=[])
        if key not in allowed:
            item["status"] = "withdrawn"
        elif r["status"] == "completed":
            parts = json.loads(r["parts"])
            item["summary"] = "\n".join(p["summary"] for p in parts if p.get("summary"))
            item["diary"] = "\n".join(p["diary"] for p in parts if p.get("diary")) or None
            item["sources"] = [{k: ref[k] for k in ("source", "id", "timestamp", "speaker_role",
                                                    "start_char", "end_char")} for ref in evidence[key]]
        items.append(item)
    if read_stamp(m) != stamp:
        raise StaleEngine("Day projection changed")
    return items, total


def list_days(m, offset=0, limit=20):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Invalid day page")
    items, total = _read(m, offset=offset, limit=limit)
    return dict(items=items, total=total)


def get_day(m, date_str):
    if not isinstance(date_str, str) or datetime.strptime(date_str, "%Y-%m-%d").date().isoformat() != date_str:
        raise ValueError("Invalid date")
    items, _ = _read(m, day=date_str)
    return items[0] if items else None


def prompt_rows(m):
    if not m._cfg.get("day_summary_enabled"):
        return []
    rows, _ = _read(m)
    return [dict(date=r["date"], summary=r["summary"], diary=r["diary"])
            for r in reversed(rows) if r["status"] == "completed" and (r["summary"] or r["diary"])]


def _sources(m, session, app, profile, starts, cutoff, skipped):
    """Only closed turns with the original audience. Group replies must be our own."""
    since = min(x for x in starts[1:] if x is not None)
    zone = m._cfg.get("timezone")
    policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
    days = {}
    for stream in memory_extraction_sources(session, app, profile):
        path = visibility._path(m, stream)
        if not path or path.is_symlink() or not path.is_file():
            continue
        view = V3Extraction()
        with policy.messages(path, stream, view) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_closed'").fetchone():
                continue
            # Do not read dialogue text until after the time, audience and day filters.
            rows = db.execute("""WITH turns AS (
                SELECT t.turn_id,t.user_id FROM v3_closed c JOIN v3_turns t USING(turn_id)
                JOIN v3_audience p USING(turn_id) JOIN messages u ON u.id=t.user_id
                WHERE p.instance=? AND t.source=? AND u.role='user' AND u.timestamp>=?
            ), eligible AS (
                SELECT turn_id,user_id AS mid,'' AS speaker FROM turns UNION ALL
                SELECT t.turn_id,r.message_id,r.speaker FROM turns t JOIN v3_attempts a USING(turn_id)
                JOIN v3_replies r ON r.attempt=a.id WHERE a.ended IS NOT NULL
            ) SELECT m.id,m.timestamp,e.turn_id,e.speaker,m.role FROM eligible e
                JOIN messages m ON m.id=e.mid WHERE m.generation_status='completed'
                AND m.timestamp>=? AND m.timestamp<?""", (policy.instance, stream, since, since, cutoff))
            for mid, ts, turn, speaker, role in rows:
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
                if not turn or turn[0] != tid:
                    continue
                ref = dict(source=stream, id=mid, timestamp=ts, turn_id=tid, speaker_role=role,
                           speaker=speaker, content_hash=digest)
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


def _instructions(m, app, profile, day, macro_now):
    system = m._memory_system_prompt("day_summary_prompt", profile, app, macro_now=macro_now)
    context = m._build_day_summary_context(day, 0, profile, app)
    return system, get_prompt("memory.day_summary_input"), context


def _hash(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _scope(m):
    # The diary depends on verified messages and the effective persona, not
    # the revision of every fact. Keep the engine and permission fences.
    version, _, *permissions = read_stamp(m)
    return version, permissions


async def process(app, session, m, *, ledger=None, transport=None, now=None):
    """Claim the oldest due day. Each successful page is durable before the next send."""
    from .specialist import generate

    def bound():
        return (host.is_v3(m) and host.current_manager(app, session) is m
                and session.profile_id == m._profile_id and not getattr(session, "retired", False)
                and Path(session.storage_root).absolute() == m.engine_registry.root)

    if not bound():
        return {"status": "disabled"}
    now = time.time() if now is None else now
    try:
        starts = sync_settings(m, now=now)
        if not any(x is not None for x in starts[1:]) or not host._enabled(m, session):
            return {"status": "disabled"}
        local = _local_time(now, m._cfg.get("timezone"))
        today = local.date().isoformat()
        due = (m._cfg.get("daily_run_at_hour", 0), m._cfg.get("daily_run_at_minute", 5))
        until = local.date() - timedelta(days=int((local.hour, local.minute) < due))
        midnight = datetime.combine(until, datetime.min.time())
        if m._cfg.get("timezone"):
            midnight = midnight.replace(tzinfo=local.tzinfo)
        cutoff = midnight.timestamp()
        if all(s is None or s >= cutoff for s in starts[1:]):
            return {"status": "idle"}
        stamp = _scope(m)
        limit = host.options(m)["max_requests"]
        profile = host._profile(session)
        preset = m._cfg.get("extraction_llm_preset")
        skipped = m.facts.excluded_diary_dates() | {r["date"] for r in m.day_store.get_all(include_stale=True)}
        with m.facts.transaction() as db:
            db.execute("""UPDATE v3_days SET status='failed', owner=NULL
                          WHERE status='running' AND updated<?""", (time.time()-3600,))
            if db.execute("SELECT 1 FROM v3_days WHERE status='running'").fetchone():
                return {"status": "running"}
            paused = db.execute("SELECT date FROM v3_days WHERE status='paused_budget' AND retry_day=?",
                                (today,)).fetchone()
            if paused:
                return {"status": "paused_budget", "date": paused[0]}
            skipped.update(r[0] for r in db.execute(
                "SELECT date FROM v3_days WHERE status IN ('completed','failed','withdrawn')"))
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
        card = cognition.effective(m, profile)
        layout = [p["refs"] for p in pages]
        owner = uuid4().hex
        with m.facts.transaction() as db:
            if _settings(db) != starts:
                return {"status": "conflict"}
            if db.execute("SELECT 1 FROM v3_days WHERE status='running'").fetchone():
                return {"status": "running"}
            row = db.execute("SELECT * FROM v3_days WHERE date=?", (day,)).fetchone()
            if row and row["status"] not in ("partial", "paused_budget", "pending"):
                return {"status": "idle"}
            if row and row["fingerprint"] != _hash([row["template"], starts, layout]):
                db.execute("UPDATE v3_days SET status='withdrawn',parts='[]' WHERE date=?", (day,))
                return {"status": "conflict"}
            # Freeze only the macro clock across validation and paid page resumes.
            macro_now = datetime.fromisoformat(row["macro_at"]) if row and row["macro_at"] else local
            instructions = _instructions(m, app, card, day, macro_now)
            system, pattern, context = instructions
            template = _hash(instructions)
            fingerprint = _hash([template, starts, layout])
            parts = json.loads(row["parts"]) if row else []
            db.execute("INSERT OR IGNORE INTO v3_day_usage VALUES(?,?)", (day, len(parts)))
            calls = db.execute("SELECT calls FROM v3_day_usage WHERE date=?", (day,)).fetchone()[0]
            if row and row["template"] != template:
                parts = []
            db.execute("""INSERT OR REPLACE INTO v3_days
                       (date,status,owner,updated,fingerprint,template,refs,parts,macro_at)
                       VALUES(?,'running',?,?,?,?,?,?,?)""",
                       (day, owner, time.time(), fingerprint, template, json.dumps(refs), json.dumps(parts),
                        macro_now.isoformat()))
    except (StaleEngine, PermissionError):
        return {"status": "conflict"}

    def valid():
        try:
            if (not bound() or not host._enabled(m, session)
                    or not m._cfg.get("day_summary_enabled")
                    or m._cfg.get("extraction_llm_preset") != preset
                    or _scope(m) != stamp or not memory_group_sources_allowed(app, session.profile_id, refs)
                    or day in m.facts.excluded_diary_dates() or day not in _verified(m, {day: refs})
                    or m.day_store.has_summary_for(day)):
                return False
            live = cognition.effective(m, host._profile(session))
            if (live.get("memory_config") or {}).get("group_chat_merge_into_history") is False and any(
                    r["source"].startswith("group:") for r in refs):
                return False
            if _instructions(m, app, live, day, macro_now) != instructions:
                return False
            with m.facts._connection(write=False) as db:
                return _settings(db) == starts and bool(db.execute(
                    "SELECT 1 FROM v3_days WHERE date=? AND owner=?", (day, owner)).fetchone())
        except Exception:
            return False

    def save(status, *, daily=False):
        try:
            with m.facts.transaction() as db:
                changed = db.execute("""UPDATE v3_days SET status=?, owner=?, updated=?, parts=?, retry_day=?
                    WHERE date=? AND owner=?""",
                    (status, owner if status == "running" else None, time.time(),
                     json.dumps(parts) if status != "withdrawn" else "[]",
                     today if daily else None, day, owner)).rowcount
                if changed:
                    db.execute("UPDATE v3_day_usage SET calls=? WHERE date=?", (calls, day))
                if not changed or status in ("withdrawn", "pending"):
                    status = "conflict"
        except StaleEngine:
            status = "conflict"
        return dict(status=status, date=day)

    def conflict():
        try:
            if day in m.facts.excluded_diary_dates() or day not in _verified(m, {day: refs}):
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
                prompt = (f"[Part {len(parts)+1}/{len(pages)}. Write only this part of the same day's "
                          "entry in the requested language. Do not infer missing events.]\n" + prompt)
            raw = await generate(app, m, purpose="diary", job_id=job_id, system=system, prompt=prompt,
                                 valid=valid, ledger=ledger, transport=transport)
            calls += 1
            if not valid():
                return conflict()
            if not raw.strip():
                return save("failed")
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
