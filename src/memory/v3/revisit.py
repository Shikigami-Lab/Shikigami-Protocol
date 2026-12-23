"""Explicit review of surviving evidence. Never advance the extraction cursor."""
import time
import uuid

from . import diary, host, visibility
from ..engine import StaleEngine


def _background(m):
    facts = visibility.authorized(m, active=True)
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
            if kind == "portrait" and ref["speaker_role"] != "user":
                continue
            if kind == "evolution" and not ref.get("turn_id"):
                continue
            pool.append((ref, offset, text))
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


async def review(app, session, m, kind, revision, **options):
    from . import cognition
    profile = host._profile(session)
    def current():
        return cognition.history(m, profile, kind)
    state = current()
    if state["revision"] != revision or not state["editable"] or not host._enabled(m, session):
        raise StaleEngine()
    cutoff = time.time()
    rows = sample(m, session, app, profile, kind, cutoff)
    if not rows:
        return {"status": "empty"}
    background = _background(m)
    def valid():
        return (host._profile(session) == profile and host._enabled(m, session)
                and current()["revision"] == revision
                and _background(m) == background
                and sample(m, session, app, profile, kind, cutoff) == rows)
    work = dict(key="review-" + uuid.uuid4().hex, rows=rows, background=background,
                _admit_send=valid, requests_left=host.options(m)["max_requests"])
    return await cognition.process(app, session, m, work, [kind], **options)
