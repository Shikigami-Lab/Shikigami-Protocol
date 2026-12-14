"""Build and validate evidence-backed fact changes for a single extraction batch."""

from datetime import date, datetime, time, timedelta
import math
import re
import time as clock
import unicodedata
import uuid

from src.memory.long_term_store import EXPERIENCE_CONTENT_LIMIT, LongTermFact, valid_category

FORMAT = """Return a JSON array of memory operations. An empty array means nothing worth remembering.
Use add for a genuinely new durable fact, confirm for an already known fact, update for an
explicit correction of the same fact or continuation of the same experience, and skip for
small talk, speculation or one-off details.
Use kind stable for durable facts, address only for the user's current preferred way to
address this AI, event for a scheduled or historical event, temporary for time-limited context,
and experience for a meaningful past episode the user actually described, whether shared
with the character or personally recounted. Preserve who was present; do not turn a story
someone told the character into an event the character witnessed.
Use subject user for the user's statements, self for the character's own expressed preferences,
intentions and actions, shared for interactions evidenced by both. Never infer a user fact from
assistant speech. Do not turn fictional scenes, jokes, conjecture or unsupported tool claims
into real events. Allow the character to remember its own chosen nicknames and commitments.
Use event_date (YYYY-MM-DD) for events, event_status planned/completed/cancelled/postponed/unconfirmed.
Time passing alone never confirms completion. Only temporary facts have expires_on (inclusive).
For experience use occurred_from and/or occurred_to and optionally retention_reason.
Resolve relative dates against the cited message times. Use date_basis explicit/relative/inferred/unknown;
omit uncertain dates. Distinguish when something happened from when it was mentioned.
Link distinct episodes with related_ids from the candidates, or update an ongoing episode.
For confirm/update copy fact_id and record_version (as expected_version). A new date can reschedule
a known event without repeating its old date. Keep identifiers and subjects stable.
For add/update give content, category (e.g. career, education, health, relationship, project;
use a concise label), weight (0-2), optional keywords and emotional_note. Include evidence,
an array of exact reference strings including any slice suffix. Use user speech for user facts,
completed character speech for self, both for shared. Use one operation per target.
Example: [{"op":"add","kind":"stable","category":"preference","content":"用户喝茶不加糖",
"weight":1.2,"evidence":["single:42"]}]. Follow this operation format even if earlier instructions describe an older format.
"""

_KINDS = {"stable", "address", "event", "temporary", "experience"}
_CJK = re.compile(r"[\u3400-\u9fff]+")
_WORD = re.compile(r"[a-z0-9]+")
EXTRACTION_CANDIDATE_LIMIT = 16
_RRF_K = 60
_STOP = {
    "用户", "喜欢", "之前", "今天", "现在", "一下", "那个", "那次", "起来", "什么", "记得", "自己", "我们", "user",
    "a", "an", "the", "this", "that", "these", "those",
    "i", "me", "my", "mine", "we", "us", "our", "ours", "you", "your", "yours",
    "he", "him", "his", "she", "her", "hers", "it", "its", "they", "them", "their", "theirs",
    "am", "is", "are", "was", "were", "be", "been", "being", "do", "does", "did", "have", "has", "had",
    "can", "could", "may", "might", "must", "shall", "should", "will", "would",
    "and", "or", "but", "if", "as", "because", "than", "not",
    "about", "after", "at", "before", "by", "for", "from", "in", "into", "of", "on", "to", "with", "without",
    "what", "when", "where", "which", "who", "whom", "whose", "why", "how",
    # The tokenizer splits English contractions at the apostrophe.
    "d", "ll", "m", "re", "s", "t", "ve",
}


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().strip().rstrip("。.!！").split())


def _terms(text):
    text = normalize(text)
    cjk = {part[i:i + 2] for part in _CJK.findall(text) for i in range(len(part) - 1)}
    return (cjk | set(_WORD.findall(text))) - _STOP


def rank_related(facts, query, limit):
    terms = _terms(query)
    scores = []
    for fact in facts:
        overlap = terms & _terms(" ".join((fact.content, *(str(tag) for tag in fact.tags or ()))))
        if overlap:
            scores.append((len(overlap), fact.weight, fact.updated_at, fact))
    scores.sort(key=lambda row: row[:3], reverse=True)
    return [row[-1] for row in scores[:limit]]


def extraction_candidate_query(rows):
    return "\n".join(row["content"] for row in rows if row["role"] == "user") or "\n".join(row["content"] for row in rows if row["role"] == "assistant")


def choose_candidates(facts, rows, *, vector_rows=(), vector_matches=None, max_distance=0.45):
    """Rank writable snapshot facts. Existing callers use the lexical path."""
    limit = EXTRACTION_CANDIDATE_LIMIT
    now = clock.time()
    query = extraction_candidate_query(rows)
    eligible = {
        fact.id: fact for fact in sorted(facts, key=lambda fact: fact.id)
        if _writable_target(fact, now)
    }
    address = next((fact for fact in eligible.values() if fact.kind == "address"), None)
    ranked_pool = {key: fact for key, fact in eligible.items() if fact.kind != "address"}
    lexical = rank_related(ranked_pool.values(), query, limit)
    semantic = _rank_vector_candidates(ranked_pool, vector_rows, vector_matches, max_distance, limit)
    direct = _direct_source_candidates(ranked_pool.values(), rows)[:limit]
    if semantic:
        scores = {}
        for ranking in ([fact.id for fact in lexical], semantic):
            for position, fact_id in enumerate(ranking, start=1):
                scores[fact_id] = scores.get(fact_id, 0.0) + 1 / (_RRF_K + position)
        ranked = [ranked_pool[fact_id] for fact_id in sorted(scores, key=lambda fid: (-scores[fid], fid))]
    else:
        ranked = lexical
    ordered = ([address] if address else []) + direct + ranked
    return list({fact.id: fact for fact in ordered}.values())[:limit]


def _rank_vector_candidates(facts, rows, matches, max_distance, limit):
    if matches is None or not isinstance(rows, (list, tuple)):
        return []
    best = {}
    for row in rows:
        metadata = row.get("metadata") if isinstance(row, dict) else None
        fact_id = metadata.get("fact_id") if isinstance(metadata, dict) else None
        fact = facts.get(fact_id) if isinstance(fact_id, str) else None
        distance = row.get("distance") if fact is not None else None
        if (type(distance) in (int, float) and 0 <= distance < max_distance
                and matches(fact, row)):
            best[fact_id] = min(distance, best.get(fact_id, math.inf))
    return sorted(best, key=lambda fid: (best[fid], fid))[:limit]


def _direct_source_key(row):
    source, message_id, timestamp = row.get("source"), row.get("id"), row.get("timestamp")
    if (not isinstance(source, str) or not source or type(message_id) is not int or message_id <= 0
            or type(timestamp) not in (int, float) or not 0 < timestamp < math.inf):
        return None
    start, end = row.get("start_char"), row.get("end_char")
    if ("start_char" in row or "end_char" in row) and (
        type(start) is not int or type(end) is not int or not 0 <= start < end
    ):
        return None
    return source, message_id, start, end, timestamp


def _direct_source_candidates(facts, rows):
    sources = {}
    for row in rows:
        key = _direct_source_key(row) if row.get("role") == "user" else None
        if key is None:
            continue
        source, message_id, start, end, _ = key
        ref = f"{source}:{message_id}" + (f"#{start}-{end}" if start is not None else "")
        digest = row.get("content_hash")
        if row.get("reference", ref) == ref and (
            "content_hash" not in row or (isinstance(digest, str) and digest)
        ):
            sources[key] = digest
    result = []
    for fact in facts:
        for ref in fact.evidence:
            if (not isinstance(ref, dict) or ref.get("speaker_role", ref.get("role")) != "user"
                    or ref.get("assertion", "self_statement") != "self_statement"):
                continue
            key = _direct_source_key(ref)
            digest = ref.get("content_hash")
            if key in sources and ("content_hash" not in ref or
                                   (isinstance(digest, str) and digest and sources[key] == digest)):
                result.append(fact)
                break
    return result


def _is_cold_experience(fact):
    return fact.kind == "experience" and fact.archived and fact.archive_reason == "cold_memory"


def _parse_date(value):
    if not isinstance(value, str):
        return None
    try:
        result = date.fromisoformat(value)
    except ValueError:
        return None
    return result if result.isoformat() == value else None


def _supported_evidence(operation, rows_by_ref, *, subject, experience):
    refs = operation.get("evidence")
    if not isinstance(refs, list) or not refs or len(refs) > len(rows_by_ref):
        raise ValueError("Operation must cite supplied messages")
    evidence = []
    for ref in refs:
        row = rows_by_ref.get(ref) if isinstance(ref, str) else None
        if not row:
            raise ValueError("Operation cites an unknown message")
        role = row.get("role")
        if role != "user" and not (
            (subject != "user" or experience) and role == "assistant" and row.get("generation_status", "completed") == "completed"
        ):
            raise ValueError("Unsupported dialogue evidence role or generation status")
        if role == "assistant" and row.get("foreign_speaker"):
            raise ValueError("Another character cannot supply this character's evidence")
        source, message_id = row.get("source"), row.get("id")
        if not isinstance(source, str) or not source or type(message_id) is not int or message_id <= 0:
            raise ValueError("Invalid evidence source or message ID")
        expected_ref = f"{source}:{message_id}"
        item = {"source": source, "id": message_id, "timestamp": row["timestamp"],
                "speaker_role": role, "assertion": "self_statement" if role == "user" else "character_context"}
        if "start_char" in row or "end_char" in row:
            start, end = row.get("start_char"), row.get("end_char")
            if type(start) is not int or type(end) is not int or not 0 <= start < end:
                raise ValueError("Invalid evidence character range")
            expected_ref += f"#{start}-{end}"
            item.update(start_char=start, end_char=end)
        if row.get("reference", expected_ref) != expected_ref or ref != expected_ref:
            raise ValueError("Evidence reference does not match its source row")
        if "content_hash" in row:
            content_hash = row["content_hash"]
            if not isinstance(content_hash, str) or not content_hash:
                raise ValueError("Invalid evidence content hash")
            item["content_hash"] = content_hash
        evidence.append(item)
    roles = {item["speaker_role"] for item in evidence}
    if subject not in ("user", "self", "shared") or (
        subject in ("user", "shared") and "user" not in roles
    ) or (subject in ("self", "shared") and "assistant" not in roles):
        raise ValueError("Missing evidence for the memory subject")
    return evidence


def _evidence_key(row):
    return row["source"], row["id"], row.get("start_char"), row.get("end_char")


def _same_experience(fact, metadata, evidence):
    dates = metadata["occurred_from"], metadata["occurred_to"]
    if fact.kind != "experience" or dates != (fact.occurred_from, fact.occurred_to):
        return False
    role = "assistant" if fact.subject == "self" else "user"
    # Even identical dated text can describe separate interactions.
    return bool(
        {_evidence_key(item) for item in evidence if item["speaker_role"] == role}
        & {_evidence_key(item) for item in fact.evidence if item.get("speaker_role", "user") == role}
    )


def _protected(fact):
    return fact.is_manual or fact.source == "manual" or fact.pinned or fact.curation_protected


def _writable_target(fact, now):
    return (not _protected(fact) and (fact.kind == "event" or fact.expires_at is None or fact.expires_at > now)
            and (fact.is_active(now) or _is_cold_experience(fact)))


def _group_changes(operations):
    """Group edits against the supplied snapshot. New records have no target ID."""
    groups = {}
    for i, op in enumerate(operations):
        key = op.get("fact_id") if isinstance(op, dict) and op.get("op") in ("confirm", "update") else None
        groups.setdefault(key if isinstance(key, str) else i, []).append(op)
    return groups.values()


def _coalesce(group, allowed):
    if len(group) == 1:
        return group[0]
    target = group[0]["fact_id"]
    merged = {"op": "confirm", "fact_id": target, "evidence": []}
    for op in group:
        version = op.get("expected_version", allowed.get(target))
        if type(version) is not int or version != allowed.get(target):
            raise ValueError("Operation targets a stale memory version")
        refs = op.get("evidence")
        if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) for ref in refs):
            raise ValueError("missing evidence")
        merged["evidence"].extend(refs)
        if op["op"] == "update":
            merged["op"] = "update"
            for field, value in op.items():
                if field in ("op", "evidence", "expected_version"):
                    continue
                if field in merged and merged[field] != value:
                    raise ValueError("conflicting updates to one record")
                merged[field] = value
    merged["evidence"] = list(dict.fromkeys(merged["evidence"]))
    return merged


def apply_operations(facts, operations, rows_by_ref, candidates, threshold, *, report=None):
    """Apply compatible changes once. Production callers persist rejects with the committed cursor."""
    changed = set()
    allowed = {fact.id: fact.record_version for fact in candidates}
    by_id = {fact.id: fact for fact in facts}
    for group in _group_changes(operations):
        try:
            for part in group:
                if not isinstance(part, dict) or part.get("op") not in ("add", "confirm", "update", "skip"):
                    raise ValueError("unknown operation")
                if part["op"] in ("confirm", "update"):
                    target = by_id.get(part.get("fact_id"))
                    if target is None or target.id not in allowed or not _writable_target(target, clock.time()):
                        raise ValueError("unknown or protected target")
                    version = part.get("expected_version", allowed[target.id])
                    if type(version) is not int or version != allowed[target.id] or target.record_version != version:
                        raise ValueError("Operation targets a stale memory version")
                    if part.get("subject", target.subject) != target.subject:
                        raise ValueError("subject mismatch")
                    _supported_evidence(part, rows_by_ref, subject=target.subject,
                                        experience=target.kind == "experience")
            op = _coalesce(group, allowed)
            if op["op"] == "skip":
                result, item = "skipped", None
            else:
                result, item = _apply_one(facts, op, rows_by_ref, allowed, by_id, threshold)
            if result in ("added", "updated"):
                changed.add(item.id)
            if report is not None:
                report[result] = report.get(result, 0) + 1
        except (ValueError, TypeError, OverflowError, OSError, KeyError) as error:
            if report is None:
                raise
            report.setdefault("rejected", []).append({"operations": group, "reason": str(error)[:160]})
    return changed


def _apply_one(facts, op, rows, allowed, by_id, threshold):
    target = by_id[op["fact_id"]] if op["op"] != "add" else None
    kind = op.get("kind") or (target.kind if target else "") or ("event" if target and target.event_date else "stable")
    subject = op.get("subject", target.subject if target else "user")
    if kind not in _KINDS or (kind == "address" and subject != "user"):
        raise ValueError("invalid type or address subject")
    evidence = _supported_evidence(op, rows, subject=subject, experience=kind == "experience")
    if op["op"] == "confirm":
        if target.kind and kind != target.kind:
            raise ValueError("confirmation type mismatch")
        for key in ("event_date", "occurred_from", "occurred_to"):
            if op.get(key) and op[key] != getattr(target, key):
                raise ValueError("confirmation cannot replace dates")
        _merge_evidence(target, evidence)
        return "confirmed", target

    if target and target.event_date and kind != "event":
        raise ValueError("dated event requires an event update")
    content = op.get("content", target.content if target else None)
    if not isinstance(content, str) or not 0 < len(content.strip()) <= EXPERIENCE_CONTENT_LIMIT:
        raise ValueError("missing or oversized content")
    content = content.strip()
    weight = float(op.get("weight", target.weight if target else 1.0))
    if not math.isfinite(weight) or not 0 <= weight <= 2:
        raise ValueError("invalid weight")
    if weight < threshold:
        return "skipped", None
    category = op.get("category") or (target.category if target else "other")
    if not valid_category(category):
        raise ValueError("invalid category format")
    if kind == "address":
        category = "preference"
        current = next((f for f in facts if f is not target and f.kind == kind and f.is_active()), None)
        if current and (target or normalize(content) != normalize(current.content)):
            raise ValueError("update the existing address")
    if target and target.kind == "address" and kind != "address":
        raise ValueError("address type conflict")
    if target and target.archived and kind != "experience":
        raise ValueError("archived target cannot change type")

    related = op.get("related_ids", target.related_ids if target else [])
    if not isinstance(related, list) or any(not isinstance(k, str) or k not in by_id or
            (target and k == target.id) or (k not in allowed and not (target and k in target.related_ids))
            for k in related):
        raise ValueError("invalid related record")
    tags = op.get("keywords", target.tags if target else [])
    if isinstance(tags, str):
        tags = tags.split()
    if not isinstance(tags, list) or not all(isinstance(k, str) for k in tags):
        raise ValueError("invalid keywords")
    note = op.get("emotional_note", target.emotional_note if target else "")
    reason = op.get("retention_reason", target.retention_reason if target else "")
    if not isinstance(note, str) or not isinstance(reason, str):
        raise ValueError("invalid metadata")

    def day(key):
        value = op.get(key, getattr(target, key, None))
        if value in (None, ""):
            return None
        if not _parse_date(value):
            raise ValueError("invalid calendar date")
        return value

    start = day("occurred_from") if kind == "experience" else None
    end = day("occurred_to") if kind == "experience" else None
    event = day("event_date") if kind == "event" else None
    status = ""
    expiry = None
    basis = op.get("date_basis", target.date_basis if target else "unknown")
    if basis not in ("explicit", "relative", "inferred", "unknown"):
        raise ValueError("invalid date basis")
    if start and end and start > end:
        raise ValueError("reversed dates")
    latest = max(datetime.fromtimestamp(e["timestamp"]).date().isoformat() for e in evidence)
    if max(start or "", end or "") > latest:
        raise ValueError("future experience")
    if kind == "event":
        status = op.get("event_status") or (target.event_status if target else "") or "planned"
        if status not in ("planned", "completed", "cancelled", "postponed", "unconfirmed"):
            raise ValueError("unknown event status")
        if target and target.event_date != event and "event_status" not in op:
            status = "planned" if event else "unconfirmed"
        if status == "completed" and event and event > latest:
            raise ValueError("future completion")
        if not event and status == "planned":
            status = "unconfirmed"
    if kind == "temporary":
        until = _parse_date(op.get("expires_on"))
        if not until or until == date.max:
            raise ValueError("invalid temporary expiry")
        expiry = datetime.combine(until + timedelta(days=1), time.min).timestamp()
    fields = dict(content=content, category=category.strip(), subject=subject, kind=kind, weight=round(weight, 2),
                  related_ids=list(dict.fromkeys(related)), event_status=status, event_date=event,
                  expires_at=expiry, occurred_from=start, occurred_to=end, date_basis=basis,
                  retention_reason=reason.strip(), tags=list(dict.fromkeys(tags)), emotional_note=note.strip())
    if target and all(getattr(target, k) == v for k, v in fields.items()):
        _merge_evidence(target, evidence)
        return "confirmed", target
    duplicate = next((f for f in facts if f is not target and (not f.archived or _is_cold_experience(f))
                      and f.subject == subject and (f.kind or "stable") == kind
                      and f.event_date == event and (kind == "event" or f.expires_at == expiry)
                      and normalize(f.content) == normalize(content)
                      and (kind != "experience" or _same_experience(f, fields, evidence))), None)
    if duplicate:
        if target or (kind == "event" and (duplicate.event_status or "planned") != status):
            raise ValueError("target conflicts with existing memory")
        if _writable_target(duplicate, clock.time()) and not duplicate.archived:
            _merge_evidence(duplicate, evidence)
        return "duplicate", duplicate
    if target is None:
        target = LongTermFact(**fields, source="auto", is_manual=False, recorded_at=clock.time())
        facts.append(target)
        result = "added"
    else:
        target.versions.append(target.snapshot())
        if target.archived:
            target.archive_revision = uuid.uuid4().hex
        for field, value in fields.items():
            setattr(target, field, value)
        target.updated_at = clock.time()
        if kind != "experience":
            target.evidence = []
        result = "updated"
    _merge_evidence(target, evidence)
    return result, target


def _merge_evidence(fact, evidence):
    unique = {_evidence_key(row): row for row in [*fact.evidence, *evidence]}
    fact.evidence = list(unique.values())
