"""Atomic per-source receipts and deferred changes. Never inject failed proposals into chat."""

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Callable

from src.memory.extraction_batches import MAX_DIALOGUE_CHARS, plan_batch
from src.memory.fact_operations import (
    EXTRACTION_CANDIDATE_LIMIT, apply_operations, rank_related, writable_target,
)
from src.memory.merged_history import memory_group_sources_allowed
from src.utils.memory_time import source_time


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
    pending = audit.setdefault("pending", {})
    if key in pending:
        return
    pending[key] = {
        "sources": sources, "operations": operations, "reason": reason,
        "attempts": attempts, "at": time.time(), "status": "pending",
    }


# A review rides one normal extraction. It never expands the new-message
# cursor range or starts a separate provider call.
_MAX_RECENT = EXTRACTION_CANDIDATE_LIMIT // 2
_MAX_REVIEW_CHARS = 6000


@dataclass
class Review:
    key: str
    proposal: dict
    rows: list
    current: Callable[[], bool]

    @property
    def token(self):
        # Only one proposal per request. Do not ask the model to copy a hash.
        return "R1"

    def payload(self):
        return {
            "retry_id": self.token,
            "reason": self.proposal["reason"],
            "proposal": self.proposal["operations"][0],
            "sources": [{"reference": r["reference"], "role": r["role"],
                         "speaker": r.get("sender", ""), "time": source_time(r["timestamp"]),
                         "content": r["content"]} for r in self.rows],
        }


def _review_rows(rows, op):
    """Prefer originally cited lines, then retrieval hits. Keep source spans intact."""
    refs = op.get("evidence")
    cited = {ref for ref in refs if isinstance(ref, str)} if isinstance(refs, list) else set()
    preferred = [r for r in rows if r["reference"] in cited]
    if isinstance(op.get("content"), str):
        hits = rank_related([SimpleNamespace(content=r["content"], tags=[], weight=0,
                                             updated_at=r["timestamp"], row=r) for r in rows],
                            op["content"], len(rows))
        preferred.extend(hit.row for hit in hits)
    picked = set()
    remaining = _MAX_REVIEW_CHARS
    for row in [*preferred, *rows]:
        if row.get("foreign_speaker") or row["reference"] in picked:
            continue
        cost = len(row["content"]) + 96
        if cost <= remaining:
            remaining -= cost
            picked.add(row["reference"])
    return [row for row in rows if row["reference"] in picked]


def _next_review(audit, app, profile_id, profile, stores, ranked, by_id):
    ranked_ids = {fact.id for fact in ranked}
    choices = []
    for key, item in audit.get("pending", {}).items():
        ops = item.get("operations", [])
        if item.get("attempts") != 1 or len(ops) != 1 or not isinstance(ops[0], dict):
            continue
        op = ops[0]
        if (op.get("op") not in ("add", "update", "confirm") or op.get("retry_id")
                or len(json.dumps(op, ensure_ascii=False)) > 2400):
            continue
        target = op.get("fact_id")
        if op.get("op") != "add" and (not isinstance(target, str) or target not in by_id):
            continue
        if any(ref["source"] not in stores for ref in item["sources"]):
            continue
        choices.append((not (isinstance(target, str) and target in ranked_ids), item["at"], key))
    for _, _, key in sorted(choices):
        item = audit["pending"][key]

        def read_current(item=item):
            groups = [ref for ref in item["sources"] if ref["source"].startswith("group:")]
            if groups and (getattr(app.state, "group_manager", None) is None or
                           not memory_group_sources_allowed(app, profile_id, groups)):
                return []
            return recover_sources(item, stores, profile)
        try:
            original = read_current()
            rows = _review_rows(original, item["operations"][0])
        except (OSError, ValueError, TypeError, AttributeError, KeyError, sqlite3.Error):
            continue
        if rows:
            return Review(key, item, rows, lambda: original == read_current())
    return None


def extraction_context(facts, ranked, state, stores, profile, app, profile_id):
    """Bind the previous batch and one authorized review to the same candidate budget."""
    audit = state.get("extraction", {})
    now = time.time()
    by_id = {f.id: f for f in facts if writable_target(f, now)}
    recent = [by_id[k] for k in audit.get("recent_ids", []) if k in by_id
              and all(e.get("source") in stores for e in by_id[k].evidence)]
    review = _next_review(audit, app, profile_id, profile, stores, ranked, by_id)
    target_id = review.proposal["operations"][0].get("fact_id") if review else None
    targets = [by_id[target_id]] if isinstance(target_id, str) and target_id in by_id else []
    # Preserve the best current matches. Only re-order lower ranked matches
    # when competing for space, using the latest actual citation (confirmations
    # do not update the fact creation or edit timestamp).
    reserved = {f.id: f for f in [*targets, *recent]}
    reserved = list(reserved.values())[:_MAX_RECENT]
    split = EXTRACTION_CANDIDATE_LIMIT - _MAX_RECENT
    rest = ranked[split:]
    if len({f.id for f in [*reserved, *ranked]}) > EXTRACTION_CANDIDATE_LIMIT:
        def last_citation(f):
            return max((r["timestamp"] for r in f.evidence if isinstance(r, dict)
                        and r.get("source") in stores and type(r.get("timestamp")) in (int, float)), default=0)
        rest = sorted(rest, key=last_citation, reverse=True)
    combined = {f.id: f for f in [*reserved, *ranked[:split], *rest, *recent]}
    return list(combined.values())[:EXTRACTION_CANDIDATE_LIMIT], review


def _apply_review(review, replies, facts, candidates, references, threshold, audit, report):
    """Only a fresh, explicitly linked answer may retire the original proposal."""
    if not review or review.key not in audit.get("pending", {}):
        return set()
    item = audit["pending"][review.key]
    item["attempts"] += 1
    item["auto_reviewed_at"] = time.time()
    report["review"] = "pending"
    if len(replies) != 1:
        return set()
    decision = replies[0]
    if decision.get("retry_id") != review.token or decision.get("op") not in ("add", "confirm", "update"):
        return set()
    old = item["operations"][0]
    if old.get("op") in ("update", "confirm") and (
        decision["op"] == "add" or decision.get("fact_id") != old.get("fact_id")
    ):
        return set()
    prior = {r["reference"]: r for r in review.rows}
    evidence = decision.get("evidence")
    if not isinstance(evidence, list) or not any(isinstance(k, str) and k in prior for k in evidence):
        return set()
    try:
        if not review.current():
            return set()
    except Exception:
        return set()
    result = {}
    changed = apply_operations(facts, [decision], {**prior, **references}, candidates, threshold, report=result)
    if result.get("rejected") or result.get("skipped"):
        return set()
    del audit["pending"][review.key]
    report["review"] = "resolved"
    for key in ("added", "updated", "confirmed", "duplicate"):
        if result.get(key):
            report[key] = report.get(key, 0) + result[key]
    if result.get("repairs"):
        report.setdefault("repairs", []).extend(result["repairs"])
    return changed


def reconcile(facts, operations, rows, candidates, threshold, state, *, review=None, manual=False):
    audit = state.setdefault("extraction", {})
    report = {}
    references = {r["reference"]: r for r in rows}
    ordinary, replies = [], []
    for op in operations:
        if isinstance(op, dict) and op.get("retry_id") not in (None, ""):
            if review and op["retry_id"] == review.token:
                replies.append(op)
            else:
                report.setdefault("rejected", []).append({"operations": [op], "reason": "Unknown retry_id"})
        else:
            ordinary.append(op)
    changed = apply_operations(facts, ordinary, references, candidates, threshold, report=report)
    if review and any(str(reply.get("fact_id")) in changed for reply in replies):
        replies = []  # Do not overwrite a current-turn correction with an older proposal.
    changed |= _apply_review(review, replies, facts, candidates, references, threshold, audit, report)
    if not manual:
        audit["recent_ids"] = [f.id for f in sorted(
            (f for f in facts if f.id in changed), key=lambda f: f.updated_at, reverse=True
        )[:EXTRACTION_CANDIDATE_LIMIT]]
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
