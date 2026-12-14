"""Atomic per-source receipts and deferred changes. Never inject failed proposals into chat."""

import hashlib
import json
import time

from src.memory.extraction_batches import MAX_DIALOGUE_CHARS, plan_batch
from src.memory.fact_operations import apply_operations


class InvalidExtraction(ValueError):
    """A complete response which could not be decoded as an operation list."""


def parse_operations(raw):
    raw = raw.strip()
    if raw.startswith("```"):
        raw = "\n".join(raw.splitlines()[1:]).removesuffix("```").strip()
    try:
        value = json.loads(raw, parse_constant=lambda _: None)
    except (ValueError, RecursionError) as exc:
        raise InvalidExtraction("Invalid response JSON") from exc
    if isinstance(value, dict):
        value = value.get("operations")
    if not isinstance(value, list) or len(value) > 256:
        raise InvalidExtraction("Expected a bounded list of operations")
    return value


def plan_pending(streams, cursors, offsets, state, profile):
    failure = state.get("extraction", {}).get("retry", {})
    limit = MAX_DIALOGUE_CHARS
    if failure.get("count"):
        limit //= 2 ** min(2, failure["count"])
    rows, originals, ends, spans = plan_batch(streams, cursors, offsets, limit=limit)
    for row in rows:
        if row["source"].startswith("group:") and row["role"] == "assistant":
            row["foreign_speaker"] = not row.get("sender") or row["sender"] not in (
                profile.get("display_name"), profile.get("name"))
    return rows, originals, ends, spans


def _sources(rows):
    return [{k: r[k] for k in ("source", "id", "timestamp", "role", "content_hash", "start_char", "end_char")
             if k in r} for r in rows]


def _signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def record_failure(state, rows, error):
    audit = state.setdefault("extraction", {})
    audit["last_attempt"] = time.time()
    audit["error"] = type(error).__name__
    if not isinstance(error, InvalidExtraction) or not rows:
        return False
    # Only count malformed generations at the same position. A service outage
    # must never advance past unread messages.
    head = _sources(rows[:1])[0]
    head.pop("end_char", None)
    head.setdefault("start_char", 0)
    retry = audit.get("retry", {})
    count = retry["count"] + 1 if retry.get("head") == head else 1
    if count < 3:
        audit["retry"] = {"head": head, "count": count}
        return False
    audit.pop("retry", None)
    _defer(audit, rows, [], "Unparseable model output", count)
    return True


def _defer(audit, rows, operations, reason, attempts=1):
    cited = {ref for op in operations if isinstance(op, dict) and isinstance(op.get("evidence"), list)
             for ref in op["evidence"] if isinstance(ref, str)}
    filtered = [r for r in rows if r["reference"] in cited]
    sources = _sources(filtered or rows)
    key = _signature([sources, operations])
    audit.setdefault("pending", {})[key] = {
        "sources": sources, "operations": operations, "reason": reason,
        "attempts": attempts, "at": time.time(), "status": "pending",
    }


def reconcile(facts, operations, rows, candidates, threshold, state):
    audit = state.setdefault("extraction", {})
    report = {}
    changed = apply_operations(facts, operations, {r["reference"]: r for r in rows},
                               candidates, threshold, report=report)
    rejected = report.pop("rejected", [])
    for item in rejected:
        _defer(audit, rows, item["operations"], item["reason"])
    stamp = time.time()
    report.update(failed=len(rejected), messages=len({(r["source"], r["id"]) for r in rows}),
                  batch=_signature(_sources(rows)), at=stamp)
    audit.update(last_attempt=stamp, latest=report)
    if not rejected or any(report.get(k) for k in ("added", "updated", "confirmed", "duplicate")):
        audit["last_success"] = stamp
    audit.pop("retry", None)
    audit.pop("error", None)
    return changed


def recover_sources(proposal, stores, profile):
    """A replay may use only still-authorized, unchanged source spans."""
    from src.memory.extraction_batches import memory_source_excerpt
    rows = []
    for ref in proposal["sources"]:
        source = ref["source"]
        store = stores.get(source)
        if not store:
            return []
        row = store.get_memory_source_message(ref["id"])
        span = memory_source_excerpt(row, ref)
        if not span:
            return []
        content, start, end = span
        key = f"{source}:{ref['id']}"
        if "start_char" in ref:
            key += f"#{start}-{end}"
        current = dict(row, **ref, reference=key)
        current["content"] = content[start:end]
        if source.startswith("group:") and row["role"] == "assistant":
            current["foreign_speaker"] = not row.get("sender") or row["sender"] not in (
                profile.get("display_name"), profile.get("name"))
        rows.append(current)
    return rows
