"""Optional event identity and read-only timeline over versioned facts."""
import hashlib
import json
import math
import os
import unicodedata
from datetime import date


def enabled():
    return os.environ.get("SHIKIGAMI_MEMORY_V2") == "1"


PROTOCOL = """
For trackable events use kind=event or experience. Include a short topic (reuse
the same umbrella label for separate events), activity (the counting unit),
and event_ref. For a NEW event use a distinct local key e.g. new:1, new:2.
Use the same key for multiple facts about ONE instance. To add a detail to
a known instance use its supplied event_id. Never combine separate occasions
just because wording or dates match. Give each explicitly completed activity
weight >= the minimum. Separate plans from completed actions. Unknown is
unconfirmed. Never infer a completed action from a plan or a related file.
Optional metrics are explicit numeric observations [{"name":"distance","value":2,"unit":"km"}].
For updates use change_type progress (next state), change (changed over time)
or correction (prior assertion was false). Keep event identity. Supply full
corrected metrics. Do not turn a different event into an update. No inferred
metrics, third-party actions as user actions, or off-record entries.
MANDATORY normalized event rows: represent EACH independent occurrence by
one separate add operation, even within one user message on the same date.
Example: "morning printed 3 sheets, evening printed another 3 sheets" ->
TWO operations with the SAME evidence ref and date but DIFFERENT content
(morning / evening), event_ref new:1 / new:2, BOTH with topic="printing",
activity="print", metrics=[{"name":"sheets","value":3,"unit":"pcs"}].
One combined operation for both is invalid. Topic/activity must NOT contain
time, distance, count, or outcome. Use the same activity for cancelled plans.
Each measurement MUST be structured. A correction affects only its own
occurrence. Additional independent detail of an existing event: use add with
that event_ref when preserving the other measurement separately. Never copy
example data. Verify the operation count before returning.
"""


def label(value):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 64:
        raise ValueError("Invalid event label")
    return unicodedata.normalize("NFKC", value).strip().casefold()


def fields(op, target, facts, allowed, evidence, batch, kind, subject):
    if not enabled():
        # A legacy edit cannot attest to V2 measurements.
        return {"timeline": {}} if target and target.timeline else {}
    previous = target.timeline if target else {}
    change = op.get("change_type", "change" if target else "")
    if change not in (("progress", "correction", "change") if target else ("",)):
        raise ValueError("Invalid change type")
    ref = op.get("event_ref") or previous.get("id")
    if not ref and op.get("topic") and op.get("activity") and isinstance(op.get("content"), str):
        ref = "new:" + hashlib.sha256(op.get("content", "").encode()).hexdigest()[:20]
    if not ref:
        return {"change_type":change} if target else {}
    if kind not in ("event", "experience") or not isinstance(ref, str):
        raise ValueError("Invalid event reference")
    if previous and ref != previous["id"]:
        raise ValueError("Cannot reassign an event")
    if not any(e["speaker_role"] == "user" for e in evidence) and subject != "self":
        raise ValueError("Missing user evidence")
    if ref.startswith("new:") and 4 < len(ref) <= 36:
        # Stable on replay of this exact input, distinct for identical words in different messages.
        seed = json.dumps([sorted((r["source"], r["id"], r.get("start_char", 0))
                                 for r in batch.values()), subject, ref], ensure_ascii=False)
        event_id = "e_" + hashlib.sha256(seed.encode()).hexdigest()[:24]
        anchor = next((f for f in facts if f.timeline.get("id") == event_id), None)
    else:
        event_id = ref
        anchor = next((f for f in facts if f.id in allowed and f.subject == subject
                       and f.timeline.get("id") == ref and f.is_active()), None)
        if anchor is None:
            raise ValueError("Unknown event")
    old = anchor.timeline if anchor else {}
    topic = label(op.get("topic", old.get("topic")))
    activity = label(op.get("activity", old.get("activity")))
    if old and (topic != old["topic"] or activity != old["activity"]):
        raise ValueError("Inconsistent event type")
    raw = op.get("metrics", [] if change == "correction" else previous.get("metrics", []))
    if not isinstance(raw, list) or len(raw) > 20:
        raise ValueError("Invalid measurements")
    metrics = []
    for item in raw:
        v = item.get("value") if isinstance(item, dict) else None
        if type(v) not in (int, float) or abs(v) > 1e15 or not math.isfinite(v):
            raise ValueError("Expected finite numeric measurement")
        metrics.append(dict(name=label(item.get("name")), unit=label(item.get("unit")), value=v))
    return {"timeline":dict(id=event_id, topic=topic, activity=activity, metrics=metrics),
            "change_type":change}


def timeline(facts, topic, activity, start="", end="", limit=10, cursor=""):
    """Aggregate over the visible snapshot before pagination. End is exclusive."""
    from src.memory.long_term_store import fact_action_revision
    topic, activity = label(topic), label(activity)
    for bound in (start, end):
        if bound and date.fromisoformat(bound).isoformat() != bound:
            raise ValueError("Invalid date")
    if start and end and start >= end:
        raise ValueError("Invalid interval")
    groups = {}
    for f in facts:
        t = f.timeline
        if not t or t["topic"] != topic or t["activity"] != activity or f.subject != "user":
            continue
        if not f.is_active() and f.archive_reason not in ("consolidated", "event_history"):
            continue
        if not f.evidence or any(e.get("source") != "single" for e in f.evidence):
            continue
        groups.setdefault(t["id"], []).append(f)
    rows, totals, uncertain = [], {}, 0
    for key, members in groups.items():
        dates = {f.event_date for f in members if f.event_date}
        states = {f.status_on() for f in members} - {"", "unconfirmed"}
        day = next(iter(dates)) if len(dates) == 1 else ""
        if day and ((start and day < start) or (end and day >= end)):
            continue
        if not day or states != {"completed"}:
            uncertain += 1
            continue
        values = {}
        for f in members:
            for m in f.timeline["metrics"]:
                values.setdefault((m["name"], m["unit"]), set()).add(m["value"])
        for pair, numbers in values.items():
            if len(numbers) == 1:
                totals[pair] = totals.get(pair, 0) + next(iter(numbers))
        rows.append(dict(event_id=key, day=day, details=[
            dict(id=f.id, content=f.content, metrics=f.timeline["metrics"]) for f in members]))
    rows.sort(key=lambda r:(r["day"], r["event_id"]))
    revisions = [fact_action_revision(f) for group in groups.values() for f in group]
    stamp = hashlib.sha256(json.dumps([topic, activity, start, end, revisions, rows]).encode()).hexdigest()
    offset = 0
    if cursor:
        token, position = cursor.split(":")
        offset = int(position)
        if token != stamp or not 0 <= offset <= len(rows):
            raise ValueError("Stale timeline cursor")
    page = rows[offset:offset+limit]
    following = offset + len(page)
    return dict(ok=True, source="event_timeline", facts=[], events=page, completed=len(rows), days=len({r["day"] for r in rows}),
                measurement_sums=[dict(name=n, unit=u, value=v) for (n,u),v in totals.items()
                                  if u in {"km","m","mi","pcs","min","s","公里","千米","米","分钟","件"}],
                excluded=uncertain, coverage="recorded events only; not all history",
                next_cursor=f"{stamp}:{following}" if following < len(rows) else "")

def expand(query, ranked, sources):
    """Direct hits remain eligible. For a topic query cover distinct events first."""
    if not query.strip():
        return ranked
    q = unicodedata.normalize("NFKC", query).strip().casefold()
    explicit = {f.timeline["topic"] for f in sources.values()
                if f.timeline and f.timeline["topic"] in q}
    if not explicit:
        return ranked
    candidates = sorted((f for f in sources.values() if f.timeline
                         and f.timeline["topic"] in explicit and f.is_active()),
                        key=lambda f:(f.event_date or "", f.id), reverse=True)
    chosen = {}
    for f in candidates:
        chosen.setdefault(f.timeline["id"], f.id)
    return list(dict.fromkeys(ranked[:1] + list(chosen.values()) + ranked))
