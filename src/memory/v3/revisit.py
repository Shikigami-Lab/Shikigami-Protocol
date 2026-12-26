"""Explicit review of surviving evidence. Never advance the extraction cursor."""
import sqlite3
from contextlib import closing
from pathlib import Path
import time
import uuid

from . import diary, host, visibility
from ..engine import StaleEngine


def progress(m, profile):
    original = (profile.get("persona_evolved") or {}).get("min_interval_turns", 200)
    interval = int(m._cfg.get("v3_evolution_interval", original) or 0)
    with m.facts.transaction() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS v3_persona_review(
            id INTEGER PRIMARY KEY CHECK(id=1), through_seq INTEGER, reviewed REAL)""")
        row = db.execute("SELECT through_seq, reviewed FROM v3_persona_review").fetchone()
        db.execute("""CREATE TABLE IF NOT EXISTS v3_persona_reviews(
            id INTEGER PRIMARY KEY, reviewed REAL, through_seq INTEGER, outcome TEXT)""")
        history = [dict(r) for r in db.execute(
            "SELECT reviewed,through_seq,outcome FROM v3_persona_reviews ORDER BY id DESC LIMIT 100")]
    after, reviewed = tuple(row) if row else (0, None)
    if reviewed and not history:
        history.append(dict(reviewed=reviewed, through_seq=after, outcome="reviewed"))
    count, seq = 0, after
    path = Path(m._storage_root) / "chat_records.db"
    if path.is_file():
        from .turns import TurnLedger
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_closed'").fetchone():
                count, seq = db.execute("SELECT count(*),max(c.seq) " + TurnLedger._ELIGIBLE,
                    (m.engine_version.profile_instance, "single", after)).fetchone()
    return dict(turns=count, interval=interval, reviewed=reviewed, through=seq or after, history=history)


def _mark(m, through, outcome):
    now = time.time()
    with m.facts.transaction() as db:
        db.execute("""INSERT INTO v3_persona_reviews(reviewed,through_seq,outcome)
                      SELECT reviewed,through_seq,'reviewed' FROM v3_persona_review
                      WHERE NOT EXISTS (SELECT 1 FROM v3_persona_reviews)""")
        db.execute("INSERT INTO v3_persona_reviews(reviewed,through_seq,outcome) VALUES(?,?,?)",
                   (now, through, outcome))
        db.execute("""INSERT INTO v3_persona_review VALUES(1,?,?)
            ON CONFLICT(id) DO UPDATE SET through_seq=max(through_seq,excluded.through_seq),
            reviewed=excluded.reviewed""", (through, now))


def _background(m, profile):
    facts = visibility.authorized(m, active=True)
    if any(f.kind == "address" for f in facts):
        from src.core.user_portrait import address_facts_allowed
        from .cognition import effective
        card = effective(m, profile)
        facts = [f for f in facts if f.kind != "address" or address_facts_allowed(card, f)]
    ordered = sorted((f for f in facts if f.evidence), key=lambda f: f.weight, reverse=True)
    # These are navigation aids only. A change still requires an exact original quote.
    notes = [f.content for f in ordered[:24] if len(f.content) <= 400]
    days = []
    if m._cfg.get("day_summary_enabled") and hasattr(m, "day_store"):
        for day in diary.list_days(m, limit=5)["items"]:
            if day["status"] == "completed" and day["sources"]:
                text = day["summary"] or day["diary"]
                if text and len(text) <= 2000:
                    days.append([day["date"], text])
    return {"memory_facts": notes, "day_summaries": days}


def _sample_turns(pool, limit):
    """Keep both sides together and spread candidate turns over the time range."""
    units = {}
    for entry in pool:
        units.setdefault(entry[0]["turn_id"], []).append(entry)
    pool = list(units.values())
    selected = []
    # Visit both ends first, then bisect the remaining intervals. A full page
    # should not concentrate all evidence in the most recent conversations.
    from collections import deque
    pending = deque([(0, len(pool))])
    while pending and limit > 0 and len(selected) < 200:
        start, stop = pending.popleft()
        if start >= stop:
            continue
        i = start if start == 0 else stop - 1 if stop == len(pool) else (start + stop) // 2
        pending.extend(((start, i), (i + 1, stop)))
        unit = pool[i]
        size = sum(len(text) for _, _, text in unit)
        if len(selected) + len(unit) <= 200 and size <= limit:
            selected.extend(unit)
            limit -= size
    return selected


def sample(m, session, app, profile, kind, cutoff):
    limit = host.options(m)["page_chars"]
    # Single-chat pre-ledger utterances can support a portrait, never invented turn IDs.
    groups = list(diary._sources(m, session, app, profile, (0, cutoff - 90 * 86400),
                                 cutoff, set(), manual=True))
    pool = []
    for _, entries in reversed(groups):
        for ref, offset, text in reversed(entries):
            if ref["source"] != "single" or not text.strip():
                continue
            if kind == "evolution" and not ref.get("turn_id"):
                continue
            pool.append((ref, offset, text))
    if kind == "evolution":
        selected = _sample_turns(pool, limit)
    else:
        # Distribute the input budget across dates instead of filling it with the last evening.
        selected = []
        while pool and limit > 0:
            step = max(1, len(pool) // 120)
            for ref, offset, text in pool[::step]:
                if len(selected) >= 200:
                    pool = []
                    break
                if len(text) <= limit:
                    selected.append((ref, offset, text))
                    limit -= len(text)
            pool = [row for i, row in enumerate(pool) if i % step]
    rows = {}
    for ref, offset, text in sorted(selected, key=lambda x: (x[0]["timestamp"], x[1])):
        key = f"single:{ref['id']}#{offset}-{offset+len(text)}"
        rows[f"r{len(rows)+1}"] = dict(ref, reference=key, role=ref["speaker_role"], content=text,
                         start_char=offset, end_char=offset+len(text))
    return rows


def resolve_quotes(data, rows):
    """Restore exact source typography, never substitute words or infer references."""
    import unicodedata
    ids = data.get("evidence")
    extra = data.get("quotes", {})
    if not isinstance(ids, list) or not isinstance(extra, dict):
        return

    def fold(text):
        return "".join(unicodedata.normalize("NFKC", ch)
                       if unicodedata.category(ch).startswith("P")
                       and unicodedata.east_asian_width(ch) == "F" else ch for ch in text)

    for i, label in enumerate(ids):
        if not isinstance(label, str) or label not in rows:
            continue
        field, key = (extra, label) if i else (data, "quote")
        quote = field.get(key)
        source = rows[label]["content"]
        if not isinstance(quote, str) or not quote.strip() or quote in source:
            continue
        needle, haystack = fold(quote), fold(source)
        start = haystack.find(needle)
        if (len(haystack) == len(source) and start >= 0
                and haystack.find(needle, start + 1) < 0):
            field[key] = source[start:start + len(needle)]


def _add_reflections(m, rows, cutoff):
    if not m._cfg.get("reflection_history_enabled") or not getattr(m, "reflections", None):
        return
    path = visibility._path(m, "reflection")
    if not path or not path.is_file() or path.is_symlink():
        return
    from ..source_policy import SourcePolicy
    policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        ids = [r[0] for r in db.execute(
            "SELECT id FROM thoughts WHERE timestamp<? ORDER BY id DESC LIMIT 12", (cutoff,))]
    for mid, (stamp, role, digest, masks, text, _) in visibility._verify_stream(
            m, policy, "reflection", ids).items():
        if not masks and text:
            rows[f"r{len(rows)+1}"] = dict(source="reflection", id=mid, timestamp=stamp,
                reference=f"reflection:{mid}", role=role, speaker_role=role,
                content=text, content_hash=digest, start_char=0, end_char=len(text))


async def review(app, session, m, kind, revision, *, anchor_only=False, limit=None, **options):
    from . import cognition
    profile = host._profile(session)
    def current():
        return cognition.history(m, profile, kind)
    state = current()
    if state["revision"] != revision or not state["editable"] or not host._enabled(m, session):
        raise StaleEngine()
    cutoff = time.time()
    rows = {} if anchor_only else sample(m, session, app, profile, kind, cutoff)
    if not rows and not anchor_only:
        return {"status": "empty"}
    def context():
        if anchor_only:
            return {}
        data = _background(m, profile)
        if kind == "evolution":
            data["prior_revisions"] = [e["reason"] for e in current()["entries"]
                                       if e.get("status") == "applied" and e.get("reason")][:5]
        return data
    if kind == "evolution" and not anchor_only:
        _add_reflections(m, rows, cutoff)
    # A turn in flight at cutoff may close while the model is working. Revalidate
    # the exact visible spans sent, not a new sample of every now-closed turn.
    from ..extraction_batches import message_hash
    supplied = [{k: row[k] for k in ("source", "id", "speaker_role", "timestamp",
                                      "start_char", "end_char", "content_hash", "turn_id") if k in row}
                | {"quote_hash": message_hash(row["content"])} for row in rows.values()]
    background = context()
    job = "review-" + uuid.uuid4().hex
    own_anchor = False

    def saved(_):
        nonlocal own_anchor
        own_anchor = True

    def matching():
        if not own_anchor:
            return current()["revision"] == revision
        with m.facts.transaction() as db:
            latest = db.execute("SELECT job_id FROM v3_cognition WHERE kind=? ORDER BY version DESC LIMIT 1", (kind,)).fetchone()
            return latest and latest[0] == job

    def valid():
        return (host._profile(session) == profile and host._enabled(m, session)
                and matching() and context() == background
                and (anchor_only or 0 in cognition._verify(m)({0:supplied})))
    work = dict(key=job, rows=rows, background=background, anchor_only=anchor_only, _anchor_saved=saved,
                _admit_send=valid, requests_left=host.options(m)["max_requests"] if limit is None else limit)
    result = await cognition.process(app, session, m, work, [kind], **options)
    if kind == "evolution" and result["status"] == "completed" and result["results"].get(kind) in ("applied","unchanged"):
        _mark(m, state["progress"]["through"], result["results"][kind])
    return result


async def initialize_anchor(app, session, m, **options):
    """Seed from the current card only. Never overwrite an existing self, even after reset."""
    from . import cognition, evolve
    from src.utils.persona_context import authored_persona
    if not host._enabled(m, session):
        return
    profile = host._profile(session)
    if not profile.get("base_prompt") or not cognition._enabled(m, profile, "evolution"):
        return
    own = evolve.state(app, m, profile)
    if own["entries"]:
        return
    requests = 0
    state = cognition.history(m, profile, "evolution")
    if not state["editable"]:
        return
    if not state["current"].get("core_anchor"):
        result = await review(app, session, m, "evolution", state["revision"],
                              anchor_only=True, limit=1, **options)
        requests = result.get("requests", 0)
        if result["status"] != "completed" or host._profile(session) != profile:
            return requests
        state = cognition.history(m, profile, "evolution")
    anchor = state["current"].get("core_anchor")
    if anchor and own["enabled"] and host.current_manager(app, session) is m:
        evolve.edit(m, profile, {"anchor":anchor,"self":authored_persona(profile)},
                    expected_revision=own["revision"])
    return requests


def schedule_anchor(app, session):
    """New/imported characters do not need a conversation to get an anchor."""
    import asyncio
    import logging
    from src.api.memory import get_or_create_manager_for_session
    if not session or not getattr(app.state, "config", None):
        return
    if getattr(session, "_anchor_task", None) is not None:
        return
    async def prepare():
        try:
            if getattr(session, "retired", False):
                return
            manager = get_or_create_manager_for_session(app, session)
            if host.is_v3(manager):
                await initialize_anchor(app, session, manager)
        except Exception as exc:
            logging.getLogger(__name__).warning("Anchor initialization failed (%s)", type(exc).__name__)
        finally:
            session._anchor_task = None
    session._anchor_task = asyncio.create_task(prepare())


async def periodic(app, session, m, result, **options):
    """One optional review after a settled automatic page, within the remaining task budget."""
    from . import cognition
    remaining = host.options(m)["max_requests"] - result["requests"]
    profile = host._profile(session)
    if remaining <= 0 or not profile.get("base_prompt") or not cognition._enabled(m, profile, "evolution"):
        return
    from . import evolve
    if evolve.active(m, profile):
        info = progress(m, profile)
        if info["interval"] > 0 and info["turns"] >= info["interval"]:
            if evolve.start_review(app, session, "periodic", limit=remaining, **options):
                result["persona_review"] = "running"
        return
    if m._cfg.get("v3_self_evolution_enabled"):
        result["requests"] += await initialize_anchor(app, session, m, **options) or 0
        return
    state = cognition.history(m, profile, "evolution")
    info = state["progress"]
    if result.get("cognition_results", {}).get("evolution") in ("applied", "unchanged"):
        _mark(m, info["through"], result["cognition_results"]["evolution"])
        return
    if not state["editable"] or not info["turns"]:
        return
    due = info["interval"] > 0 and info["turns"] >= info["interval"]
    if not due and state["current"].get("core_anchor"):
        return
    extra = await review(app, session, m, "evolution", state["revision"], anchor_only=not due,
                         limit=remaining, **options)
    result["persona_review"] = extra["status"]
    result["requests"] += extra.get("requests", 0)
