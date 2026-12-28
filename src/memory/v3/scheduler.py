"""Generation-local extraction windows. Caller owns the transaction and dispatch.

Only source coordinates and mandate identities survive a restart. A sealed
frontier prevents overlapping windows while the committed frontier waits for
all pages. Neither is a chat context boundary.
"""
from copy import deepcopy
from datetime import datetime
from heapq import merge
import json
from zoneinfo import ZoneInfo

from ..extraction_batches import MAX_DIALOGUE_CHARS, is_memory_turn, message_hash
from ..merged_history import memory_extraction_sources
from ..source_policy import V3Extraction
from .turns import TurnLedger


_EXPLICIT = {"manual", "remember", "forget", "correct", "commitment", "reflection"}


def _enabled(config, reason):
    return reason in _EXPLICIT or (reason in ("auto", "daily", "reset") and config.get("auto_enabled", True))


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_frontiers(
        source TEXT, instance TEXT, sealed INTEGER, committed INTEGER DEFAULT 0,
        holes TEXT, PRIMARY KEY(source,instance))""")
    db.execute("""CREATE TABLE IF NOT EXISTS v3_windows(
        id INTEGER PRIMARY KEY AUTOINCREMENT, reason TEXT, bounds TEXT, pages TEXT,
        issued TEXT, created REAL)""")
    db.execute("CREATE TABLE IF NOT EXISTS v3_daily(day TEXT PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS v3_tracking(id INTEGER PRIMARY KEY, since REAL)")


def pause_tracking(db, since):
    db.execute("INSERT INTO v3_tracking VALUES(1,?) ON CONFLICT(id) DO UPDATE "
               "SET since=excluded.since WHERE since<excluded.since", (since,))


def _day(ts, config):
    zone = config.get("timezone")
    return datetime.fromtimestamp(ts, ZoneInfo(zone) if zone else None).date().isoformat()


def due(db, *, now, count, last_at, config, reason="auto"):
    if count <= 0 or not _enabled(config, reason):
        return False
    if reason in _EXPLICIT or reason == "reset":
        return True
    if reason == "daily":
        return not db.execute("SELECT 1 FROM v3_daily WHERE day=?", (_day(now, config),)).fetchone()
    return reason == "auto" and (
        count >= config.get("force_turns", 60) or
        (count >= config.get("min_turns", 10) and now - last_at >= 60 * config.get("idle_minutes", 30))
    )


def _active(config):
    return {m["id"]: m for m in config.get("mandates", ()) if m.get("status", "active") == "active"}


def _readers(session, app, profile):
    readers = memory_extraction_sources(session, app, profile)
    for stream, reader in readers.items():
        policy, _, _ = reader._read_scope()
        readers[stream] = reader.for_source(policy, stream, V3Extraction())
    return readers


def _message(reader, mid):
    msg = reader.get_memory_source_message(mid)
    if msg:
        _, _, view = reader._read_scope()
        if mid in view.masks:
            msg["masked_spans"] = view.masks[mid]
    return msg


def _pending(db, reader, ledger, audience, source, through):
    """Read in completion order. A reset may cut across that order."""
    row = db.execute("SELECT sealed,holes FROM v3_frontiers WHERE source=? AND instance=?",
                     (source, ledger.instance)).fetchone()
    high, holes = (row[0], set(json.loads(row[1]))) if row else (0, set())
    after = min(holes, default=high + 1) - 1
    while True:
        turns = ledger.ended(audience, source, after, limit=64)
        for turn in turns:
            seq = after = turn["seq"]
            if seq <= high and seq not in holes:
                continue
            uid = turn["user_id"]
            if through is not None and uid > through:
                holes.add(seq)
                continue
            user = _message(reader, uid)
            if not user or user["role"] != "user" or not user["content"].strip():
                continue
            messages = [user]
            for attempt in turn["attempts"]:
                for reply in attempt["replies"]:
                    mid = reply["message_id"]
                    if through is not None and mid > through:
                        continue
                    item = _message(reader, mid)
                    if item and is_memory_turn(item) and item["content"].strip():
                        messages.append(dict(item, speaker=reply["speaker"]))
            for item in messages:
                item.update(source=source, turn_id=turn["turn_id"], user_id=uid)
            holes.discard(seq)
            yield messages, (source, ledger.instance, max(seq, high), sorted(holes))
        if len(turns) < 64:
            break


def _pages(messages, config, tokens):
    limit = int(config.get("page_chars", MAX_DIALOGUE_CHARS))
    if limit < 1:
        raise ValueError("Insufficient source capacity")
    sizes = {}
    for msg in messages:
        turn = msg["turn_id"]
        sizes[turn] = sizes.get(turn, 0) + len(msg["content"])
    pages = []
    for msg in messages:
        day = _day(msg["timestamp"], config)
        tracking = (config.get("tracking_enabled", True)
                    and msg["timestamp"] > config.get("tracking_since", float("-inf")))
        text = msg["content"]
        digest = message_hash(text)
        for start in range(0, len(text), limit):
            end = min(start + limit, len(text))
            if not text[start:end].strip():
                continue
            # Keep a short user turn with its replies. Oversized turns get
            # their own first page before falling back to source offsets.
            needed = sizes[msg["turn_id"]] if msg["role"] == "user" else end - start
            if (not pages or pages[-1]["day"] != day or pages[-1]["space"] < needed or start
                    or pages[-1]["tracking"] != tracking):
                pages.append(dict(day=day, space=limit, refs=[], tracking=tracking,
                                  pending=tokens if tracking else [], done=[], revoked=[]))
            ref = f"{msg['source']}:{msg['id']}"
            meta = {k: v for k, v in msg.items() if k != "content"}
            if start or end < len(text):
                ref += f"#{start}-{end}"
                meta.update(start_char=start, end_char=end)
            if config.get("timezone"):
                meta["timezone"] = config["timezone"]
            pages[-1]["refs"].append(dict(meta, reference=ref, content_hash=digest))
            pages[-1]["space"] -= end - start
    return pages


def _seal(db, readers, profile_id, config, reason, now):
    force = int(config.get("force_turns", 60))
    if not 1 <= config.get("min_turns", min(10, force)) <= force:
        raise ValueError("Invalid turn thresholds")
    explicit = reason != "auto"
    single = TurnLedger(readers["single"])
    streams = []
    for source, reader in readers.items():
        ledger = single if source == "single" else TurnLedger(reader)
        through = config.get("reset_through") if reason == "reset" and source == "single" else None
        streams.append(_pending(db, reader, ledger, single.instance, source, through))
    turns = merge(*streams, key=lambda item: item[0][0]["timestamp"])
    batch = []
    today = _day(now, config)
    for entry in turns:
        batch.append(entry)
        if not explicit and len(batch) == force:
            break
    if not batch:
        return
    last = max(m["timestamp"] for rows, _ in batch for m in rows)
    if not config.get("tracking_enabled", True):
        # Keep the boundary even when the extraction threshold is not reached.
        pause_tracking(db, max(last, config.get("tracking_since", 0)))
    if not due(db, now=now, count=len(batch), last_at=last, config=config, reason=reason):
        if reason != "auto":
            return
        # After downtime only the old prefix is due. Leave today's tail alone.
        for i, (rows, _) in enumerate(batch):
            if _day(rows[0]["timestamp"], config) >= today:
                batch = batch[:i]
                break
        if not batch:
            return
    if reason == "daily":
        db.execute("INSERT INTO v3_daily VALUES(?)", (today,))
    active = sorted(_active(config).values(), key=lambda m: not m.get("priority"))
    tokens = [[m["id"], m["version"]] for m in active]
    for start in range(0, len(batch), force):
        window = batch[start:start+force]
        bounds = {b[0]: b for _, b in window}
        for source, instance, high, holes in bounds.values():
            db.execute("""INSERT INTO v3_frontiers(source,instance,sealed,holes) VALUES(?,?,?,?)
                       ON CONFLICT(source,instance) DO UPDATE SET sealed=excluded.sealed,holes=excluded.holes""",
                       (source, instance, high, json.dumps(holes)))
        messages = [m for rows, _ in window for m in rows]
        for m in messages:
            if m["source"].startswith("group:") and m["role"] == "assistant":
                m["foreign_speaker"] = m["speaker"] != profile_id
        pages = _pages(messages, config, tokens)
        db.execute("INSERT INTO v3_windows(reason,bounds,pages,created) VALUES(?,?,?,?)",
                   (reason, json.dumps(bounds), json.dumps(pages), now))


class _ChangedText(ValueError):
    """A policy edit or source revision invalidated all slices of one message."""


def _hydrate(refs, readers):
    rows = {}
    checked = {}
    for meta in refs:
        store = readers.get(meta["source"])
        if not store:
            continue
        # Message IDs, timestamps and even content can recur in a recreated
        # store. Verify the original closed turn and its still-visible user.
        turn = meta["turn_id"]
        if turn not in checked:
            with store.model_messages() as db:
                checked[turn] = db.execute(
                    "SELECT 1 FROM v3_turns t JOIN v3_closed c USING(turn_id) "
                    "JOIN messages m ON m.id=t.user_id AND m.role='user' "
                    "WHERE t.turn_id=? AND t.source=? AND t.user_id=?",
                    (turn, meta["source"], meta["user_id"])).fetchone()
        if not checked[turn]:
            continue
        msg = _message(store, meta["id"])
        if not msg or not is_memory_turn(msg):
            continue
        if any(meta[k] != msg[k] for k in ("timestamp", "sender", "role")):
            raise ValueError("Frozen source changed")
        if (message_hash(msg["content"]) != meta["content_hash"]
                or msg.get("masked_spans") != meta.get("masked_spans")):
            raise _ChangedText(meta, msg)
        text = msg["content"][meta.get("start_char", 0):meta.get("end_char")]
        rows[meta["reference"]] = dict(meta, content=text)
    return rows


def _context(refs, readers):
    """Re-read prior dialogue for interpretation only. Never offer it as new evidence."""
    try:
        previous = _hydrate(refs, readers)
    except ValueError:
        return {}
    if not previous:
        return {}
    fields = ("source", "id", "role", "speaker", "foreign_speaker", "timestamp", "content")
    return {"previous_page": [{k: row[k] for k in fields if k in row} for row in previous.values()]}


def _key(window, rows, mandates, state):
    data = json.dumps([window, rows, mandates, state], sort_keys=True, ensure_ascii=False)
    return message_hash(data)


def valid(work, session, app, profile, *, config):
    if not _enabled(config, work["reason"]):
        return False
    if work.get("tracking_enabled") and (not config.get("tracking_enabled", True)
            or config.get("tracking_since", 0) > work.get("tracking_since", 0)):
        return False
    active = _active(config)
    if any(m != active.get(m["id"]) for m in work["mandates"]):
        return False
    readers = _readers(session, app, profile)
    refs = [{k: v for k, v in r.items() if k != "content"} for r in work["rows"].values()]
    try:
        rows = _hydrate(refs, readers)
    except ValueError:
        return False
    state = _context(work["_previous"], readers)
    return (rows == work["rows"] and state == work["state"]
            and work["key"] == _key(work["window"], rows, work["mandates"], state))


def _save(db, window, pages, issued=None):
    if pages:
        db.execute("UPDATE v3_windows SET pages=?,issued=? WHERE id=?",
                   (json.dumps(pages), issued, window))
        return
    # A later window may finish while an earlier page is blocked. Retain its
    # bounds, but do not offer it again or checkpoint across the gap.
    db.execute("UPDATE v3_windows SET pages=NULL,issued=NULL WHERE id=?", (window,))
    while head := db.execute("SELECT id,bounds,pages IS NULL FROM v3_windows ORDER BY id LIMIT 1").fetchone():
        if not head[2]:
            break
        for source, instance, high, holes in json.loads(head[1]).values():
            db.execute("UPDATE v3_frontiers SET committed=? WHERE source=? AND instance=?",
                       (min(holes) - 1 if holes else high, source, instance))
        db.execute("DELETE FROM v3_windows WHERE id=?", (head[0],))


def _remaining(pages):
    # A source page with no mandates still needs one ordinary extraction,
    # unless a previously acknowledged mandate pass already covered it.
    return sum(len(p["pending"]) or int(not p["done"]) for p in pages)


def uncovered(db, window):
    """Read the transaction's remaining combinations, including ordinary pages."""
    row = db.execute("SELECT pages FROM v3_windows WHERE id=?", (window,)).fetchone()
    return _remaining(json.loads(row[0])) if row and row[0] else 0


def prepare(db, session, app, profile, *, config, reason, now):
    if not _enabled(config, reason):
        return None
    readers = _readers(session, app, profile)
    boundary = db.execute("SELECT since FROM v3_tracking WHERE id=1").fetchone()
    if boundary:
        config = dict(config, tracking_since=max(config.get("tracking_since", 0), boundary[0]))
    target = config.get("expected_job") if reason == "manual" else None
    if target is not None:
        job = db.execute("SELECT checkpoint FROM runner_jobs WHERE page=?", (target,)).fetchone()
        retry = json.loads(job[0]).get("retry") if job else None
        if retry:
            try:
                rows = _hydrate(retry["refs"], readers)
            except _ChangedText:
                return None
            active = _active(config)
            mandates = [active[k] for k in retry.get("mandates", ()) if k in active]
            previous = retry.get("previous", [])
            state = _context(previous, readers)
            if not rows or _key(retry["window"], rows, mandates, state) != target:
                return None
            return dict(window=retry["window"], key=target, rows=rows, mandates=mandates, state=state,
                        tracking_enabled=retry.get("tracking_enabled", False),
                        tracking_since=retry.get("tracking_since", 0),
                        day=retry["day"], reason=reason, _previous=previous, retry=True, remaining=1)
    if target is None:
        _seal(db, readers, session.profile_id, config, reason, now)
    active = _active(config)
    skip = config.get("skip_pages", ()) if reason != "manual" else ()
    after = 0
    while window := db.execute("SELECT id,reason,pages,issued FROM v3_windows "
                               "WHERE id>? AND pages IS NOT NULL AND (? IS NULL OR issued=?) "
                               "ORDER BY id LIMIT 1", (after, target, target)).fetchone():
        number, trigger, data, issued = window
        if issued and issued in skip:
            after = number
            continue
        pages = json.loads(data)
        for p in pages:
            if not config.get("tracking_enabled", True) or any(
                    r["timestamp"] <= config.get("tracking_since", float("-inf")) for r in p["refs"]):
                p["tracking"] = False
            pending = []
            for token in p["pending"]:
                item = active.get(token[0])
                if p.get("tracking", True) and item and item["version"] == token[1]:
                    pending.append(token)
                else:
                    p["revoked"].append(token)
            p["pending"] = pending
        page = pages[0]
        try:
            rows = _hydrate(page["refs"], readers)
        except _ChangedText as exc:
            old, msg = exc.args
            from .operations import revalidate_source
            revalidate_source(db, old, msg)
            for p in pages:
                p["refs"] = [r for r in p["refs"] if (r["source"], r["id"]) != (old["source"], old["id"])]
            new = {k: v for k, v in old.items() if k not in ("start_char", "end_char", "masked_spans")}
            new.update(msg)
            revised = _pages([new], config, page["done"] + page["pending"])
            _save(db, number, revised + [p for p in pages if p["refs"]])
            continue
        if not rows or (page["done"] and not page["pending"]):
            # A revocation can finish this source page without another send.
            _finish_page(db, number, pages, rows)
            continue
        mandates = []
        for mid, _ in page["pending"]:
            # Live revocation must not mutate the runner's frozen fingerprint.
            candidate = mandates + [deepcopy(active[mid])]
            if (len(candidate) > config.get("mandate_page_size", 10) or
                    len(json.dumps(candidate, ensure_ascii=False)) > config.get("mandate_chars", MAX_DIALOGUE_CHARS)):
                if not mandates:
                    raise ValueError("Insufficient mandate capacity")
                break
            mandates = candidate
        sources = {r["source"] for r in rows.values()}
        previous = [r for r in page.get("previous", []) if r["source"] in sources] if mandates else []
        state = _context(previous, readers)
        key = _key(number, rows, mandates, state)
        # Filtering revoked mandates may produce a different, usable page.
        if key in config.get("revoked_pages", ()):
            after = number
            continue
        _save(db, number, pages, key)
        return dict(window=number, key=key, rows=rows, mandates=mandates,
                    tracking_enabled=page.get("tracking", True),
                    tracking_since=config.get("tracking_since", 0),
                    reason=trigger, day=page["day"], state=state, _previous=previous if state else [],
                    remaining=_remaining(pages))
    return None


def ack(db, work):
    """Consume only a complete, currently issued page. Never commit here."""
    number = work["window"]
    row = db.execute("SELECT pages FROM v3_windows WHERE id=? AND issued=?", (number, work["key"])).fetchone()
    if not row or _key(number, work["rows"], work["mandates"], work["state"]) != work["key"]:
        return False
    pages = json.loads(row[0])
    page = pages[0]
    n = len(work["mandates"])
    page["done"].extend(page["pending"][:n])
    del page["pending"][:n]
    if page["pending"]:
        _save(db, number, pages)
    else:
        _finish_page(db, number, pages, work["rows"])
    return True


def _finish_page(db, number, pages, rows):
    page = pages[0]
    if page["done"] and len(pages) > 1 and page["day"] == pages[1]["day"]:
        # Keep only coordinates of an acknowledged same-day tail, never speech.
        tail = []
        remaining = 1200
        for r in reversed(rows.values()):
            meta = {k: v for k, v in r.items() if k != "content"}
            end = r.get("end_char", len(r["content"]))
            meta.update(start_char=max(r.get("start_char", 0), end - remaining), end_char=end)
            tail.append(meta)
            remaining -= len(r["content"])
            if remaining <= 0:
                break
        pages[1]["previous"] = tail[::-1]
    _save(db, number, pages[1:])
