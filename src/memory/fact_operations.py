"""Build and validate evidence-backed fact changes for a single extraction batch."""

from datetime import date, datetime, time, timedelta
import math
import re
import time as clock
import unicodedata
import uuid

from src.memory.long_term_store import EXPERIENCE_CONTENT_LIMIT, LongTermFact, valid_category

FORMAT = """Return a JSON array of memory operations, or [] for none. No other text.
op: add (new record), update (edit), confirm (attach evidence only), or skip.
Each write needs evidence: an array of exact references from the supplied lines, including slice suffixes.
For update/confirm copy the full fact_id and the candidate's record_version as expected_version.
Use at most one operation per target. confirm cannot change fields.
add/update fields: content, category (1-48 letters, digits, spaces, _ or -), weight (0–2), optional keywords (strings),
emotional_note, related_ids (other supplied fact IDs), retention_reason.
subject: user, self (character), or shared. kind: stable, address, experience, event, or temporary.
Dates: YYYY-MM-DD. event and experience both accept event_date, occurred_from, occurred_to
and event_status (planned/completed/cancelled/postponed/unconfirmed). Only temporary needs
expires_on (inclusive last day of use); omit it on all other kinds.
date_basis: explicit/relative/inferred/unknown. Omit missing dates.
If a pending review is provided, return at most one separate operation with its retry_id and
at least one exact reference from its sources. Omit retry_id on ordinary operations.
Example: [{"op":"add","kind":"stable","subject":"user","category":"preference","content":"用户喝茶不加糖",
"weight":1.2,"evidence":["single:42"]}]."""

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
    primary = [r["content"] for r in rows if r["role"] == "user" or r.get("source") == "reflection"]
    return "\n".join(primary) or "\n".join(r["content"] for r in rows if r["role"] == "assistant")


def _recurring_topics(facts, rows):
    """Find specific topics repeated across user turns, independent of batch length."""
    turns = [normalize(row["content"]) for row in rows if row["role"] == "user"]
    if len(turns) < 2:
        return []
    # Prefer exact keywords to incidental pairs of adjacent characters.
    topics = {}
    for fact in facts:
        # Long-running episodes compete poorly against verbose general facts.
        # Keep the usual ranking for other kinds of memory.
        if fact.kind not in ("event", "experience"):
            continue
        for tag in {normalize(tag) for tag in fact.tags or () if isinstance(tag, str)}:
            if len(tag) >= 2 and tag not in _STOP:
                topics.setdefault(tag, []).append(fact)
    hits = []
    words = [set(_WORD.findall(turn)) for turn in turns]
    for tag, matches in topics.items():
        if _WORD.fullmatch(tag):
            count = sum(tag in tokens for tokens in words)
        else:
            count = sum(tag in turn for turn in turns)
        if count >= 2:
            best = max(matches, key=lambda f: (f.weight, f.updated_at))
            hits.append((count / len(matches), best))
    hits.sort(key=lambda pair: (pair[0], pair[1].weight, pair[1].updated_at), reverse=True)
    return [f for _, f in hits[:2]]


def choose_candidates(facts, rows, *, vector_rows=(), vector_matches=None, max_distance=0.45):
    """Rank writable snapshot facts. Existing callers use the lexical path."""
    limit = EXTRACTION_CANDIDATE_LIMIT
    now = clock.time()
    query = extraction_candidate_query(rows)
    eligible = {
        fact.id: fact for fact in sorted(facts, key=lambda fact: fact.id)
        if writable_target(fact, now)
    }
    addresses = [f for f in eligible.values() if f.kind == "address"]
    lexical = rank_related(eligible.values(), query, limit)
    semantic = _rank_vector_candidates(eligible, vector_rows, vector_matches, max_distance, limit)
    direct = _direct_source_candidates(eligible.values(), rows)[:limit]
    if semantic:
        scores = {}
        for ranking in ([fact.id for fact in lexical], semantic):
            for position, fact_id in enumerate(ranking, start=1):
                scores[fact_id] = scores.get(fact_id, 0.0) + 1 / (_RRF_K + position)
        ranked = [eligible[fact_id] for fact_id in sorted(scores, key=lambda fid: (-scores[fid], fid))]
    else:
        ranked = lexical
    # Keep the original address slot but let other aliases participate in
    # both rankings. Fill spare slots with remaining known address forms.
    topics = _recurring_topics(eligible.values(), rows)
    # Protect a small share of the existing budget for the character's own
    # continuity, even when the user's conversation dominates the batch.
    own = []
    if any(r.get("source") == "reflection" for r in rows):
        choices = [f for f in eligible.values() if f.subject == "self"]
        related = rank_related(choices, query, 3)
        latest = sorted(choices, key=lambda f: f.updated_at, reverse=True)
        own = list({f.id: f for f in related + latest}.values())[:3]
    ordered = addresses[:1] + direct + ranked[:2] + own + topics + ranked[2:] + addresses[1:]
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


def _supported_evidence(operation, rows_by_ref):
    refs = operation.get("evidence")
    if not isinstance(refs, list) or not refs:
        raise ValueError("Operation must cite supplied messages")
    evidence = []
    for ref in refs:
        row = rows_by_ref.get(ref) if isinstance(ref, str) else None
        if not row:
            raise ValueError("Operation cites an unknown message")
        role = row.get("role")
        if role not in ("user", "assistant") or row.get("generation_status", "completed") != "completed":
            raise ValueError("Unsupported dialogue evidence role or generation status")
        if role == "assistant" and row.get("foreign_speaker"):
            raise ValueError("Another character cannot supply this character's evidence")
        source, message_id = row.get("source"), row.get("id")
        if not isinstance(source, str) or not source or type(message_id) is not int or message_id <= 0:
            raise ValueError("Invalid evidence source or message ID")
        stamp = row.get("timestamp")
        if type(stamp) not in (int, float) or not 0 < stamp < math.inf:
            raise ValueError("Invalid evidence timestamp")
        expected_ref = f"{source}:{message_id}"
        item = {"source": source, "id": message_id, "timestamp": row["timestamp"],
                "speaker_role": role, "assertion": "self_statement" if role == "user" else "character_context"}
        if source == "reflection":
            if role != "assistant":
                raise ValueError("Thoughts must be attributed to the character")
            item["assertion"] = "inner_thought"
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
    return evidence


def _evidence_key(row):
    return row["source"], row["id"], row.get("start_char"), row.get("end_char")


def _same_experience(fact, metadata, evidence):
    dates = metadata["occurred_from"], metadata["occurred_to"]
    if fact.kind != "experience" or dates != (fact.occurred_from, fact.occurred_to):
        return False
    # A repeated context reply alone does not identify a particular exchange.
    def anchors(refs):
        primary = [item for item in refs if item.get("speaker_role", "user") == "user"]
        return {_evidence_key(item) for item in (primary or refs)}
    return bool(anchors(evidence) & anchors(fact.evidence))


def _protected(fact):
    return fact.is_manual or fact.source == "manual" or fact.pinned or fact.curation_protected


def writable_target(fact, now):
    return (not _protected(fact) and (fact.kind == "event" or fact.expires_at is None or fact.expires_at > now)
            and (fact.is_active(now) or _is_cold_experience(fact)))


def include_retry_targets(facts, candidates, operations):
    ids = {op["fact_id"] for op in operations if isinstance(op, dict)
           and op.get("op") in ("update", "confirm") and isinstance(op.get("fact_id"), str)}
    now = clock.time()
    targets = [fact for fact in facts if fact.id in ids and writable_target(fact, now)]
    return list({fact.id: fact for fact in [*targets, *candidates]}.values())[:EXTRACTION_CANDIDATE_LIMIT]


def _normalize_operation(raw, allowed, by_id):
    """Only recover unambiguous wire-format errors. Keep the original for audit."""
    if not isinstance(raw, dict) or raw.get("op") not in ("add", "confirm", "update", "skip"):
        raise ValueError("unknown operation")
    op = dict(raw)
    repairs = []
    if op["op"] in ("update", "confirm"):
        key = op.get("fact_id")
        # Short IDs have 8 hex digits in older stores. Never select the closest
        # string, guess across profiles, bypass a full ID, or relax the version.
        if (isinstance(key, str) and key not in by_id and re.fullmatch(r"f_[0-9a-f]{8,}", key)
                and type(op.get("expected_version")) is int):
            matches = [k for k in by_id if k.startswith(key)]
            if len(matches) == 1 and matches[0] in allowed:
                op["fact_id"] = matches[0]
                repairs.append({"field": "fact_id", "before": key, "after": matches[0]})
    for field in ("occurred_from", "occurred_to", "event_date", "expires_on"):
        value = op.get(field)
        if isinstance(value, str) and len(value) > 10 and value[10] in "Tt " and _parse_date(value[:10]):
            try:
                stamp = datetime.fromisoformat(value)
            except ValueError:
                continue
            # Preserve the stated calendar day, irrespective of host timezone.
            op[field] = stamp.date().isoformat()
            repairs.append({"field": field, "before": value, "after": op[field]})
    return op, repairs


def _validate_operation(op, allowed, by_id, rows):
    if op["op"] == "skip":
        return
    if "subject" in op and op["subject"] not in ("user", "self", "shared"):
        raise ValueError("unknown subject")
    if "kind" in op and op["kind"] not in _KINDS:
        raise ValueError("unknown memory type")
    if op["op"] in ("confirm", "update"):
        target = by_id.get(op.get("fact_id"))
        if target is None or target.id not in allowed or not writable_target(target, clock.time()):
            raise ValueError("unknown or protected target")
        version = op.get("expected_version", allowed[target.id])
        if type(version) is not int or version != allowed[target.id] or target.record_version != version:
            raise ValueError("Operation targets a stale memory version")
        if op["op"] == "confirm":
            for field in ("subject", "kind", "event_date", "occurred_from", "occurred_to"):
                existing = getattr(target, field)
                if op.get(field) and existing and op[field] != existing:
                    raise ValueError("confirmation cannot change fields; use update")
    evidence = _supported_evidence(op, rows)
    if any(ref["source"] == "reflection" for ref in evidence):
        target = by_id[op["fact_id"]] if op["op"] != "add" else None
        if ((target and target.subject != "self")
                or op.get("subject", target.subject if target else None) != "self"):
            raise ValueError("Unspoken thoughts support only the character's own memories")
    # Legacy operations omit subject and default to "user". Without a user
    # reference that default has no basis. The model must specify its subject.
    if op["op"] == "add" and "subject" not in op and not any(r["speaker_role"] == "user" for r in evidence):
        raise ValueError("Missing subject; cannot default to user without a user reference")


def _coalesce(group):
    if len(group) == 1:
        return group[0]
    target = group[0]["fact_id"]
    merged = {"op": "confirm", "fact_id": target, "evidence": []}
    for op in group:
        merged["evidence"].extend(op["evidence"])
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
    groups = {}
    for i, raw in enumerate(operations):
        try:
            op, repairs = _normalize_operation(raw, allowed, by_id)
            _validate_operation(op, allowed, by_id, rows_by_ref)
            # Validate against the input snapshot before grouping. A bad field
            # in one edit must not discard an independent edit of the same ID.
            if op["op"] == "update":
                _fields(op, by_id[op["fact_id"]], allowed, by_id)
        except (ValueError, TypeError, OverflowError, OSError, KeyError) as error:
            if report is None:
                raise
            report.setdefault("rejected", []).append({"operations": [raw], "reason": str(error)[:160]})
            continue
        key = op["fact_id"] if op["op"] in ("confirm", "update") else i
        groups.setdefault(key, []).append((raw, op, repairs))
    for members in groups.values():
        try:
            op = _coalesce([part for _, part, _ in members])
            if op["op"] == "skip":
                result, item = "skipped", None
            else:
                result, item = _apply_one(facts, op, rows_by_ref, allowed, by_id, threshold)
            if result in ("added", "updated"):
                changed.add(item.id)
            if report is not None:
                report[result] = report.get(result, 0) + 1
                for _, _, repairs in members:
                    if repairs:
                        report.setdefault("repairs", []).extend(
                            dict(repair, fact_id=item.id) for repair in repairs if item is not None
                        )
        except (ValueError, TypeError, OverflowError, OSError, KeyError) as error:
            if report is None:
                raise
            report.setdefault("rejected", []).append({"operations": [raw for raw, _, _ in members],
                                                      "reason": str(error)[:160]})
    return changed


def _fields(op, target, allowed, by_id):
    """Build a validated record without mutating anything or interpreting prose."""
    kind = op.get("kind") or (target.kind if target else "") or ("event" if target and target.event_date else "stable")
    subject = op.get("subject", target.subject if target else "user")
    dated = kind in ("event", "experience")
    if kind != "temporary" and op.get("expires_on") not in ("", None):
        raise ValueError("Incompatible memory type and time fields")
    if not dated and any(op.get(k) not in ("", None) for k in ("event_date", "event_status")):
        raise ValueError("Incompatible memory type and time fields")
    content = op.get("content", target.content if target else None)
    if not isinstance(content, str) or not 0 < len(content.strip()) <= EXPERIENCE_CONTENT_LIMIT:
        raise ValueError("missing or oversized content")
    content = content.strip()
    weight = float(op.get("weight", target.weight if target else 1.0))
    if not math.isfinite(weight) or not 0 <= weight <= 2:
        raise ValueError("invalid weight")
    category = op.get("category") or (target.category if target else "other")
    if not valid_category(category):
        raise ValueError("invalid category format")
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

    start = day("occurred_from")
    end = day("occurred_to")
    event = day("event_date") if dated else None
    status = ""
    expiry = None
    basis = op.get("date_basis", target.date_basis if target else "unknown")
    if basis not in ("explicit", "relative", "inferred", "unknown"):
        raise ValueError("invalid date basis")
    if (start or end) and not dated:
        raise ValueError("Incompatible memory type and time fields")
    if start and end and start > end:
        raise ValueError("reversed dates")
    if dated:
        previous = target.event_status if target and event == target.event_date else ""
        status = op.get("event_status")
        if status in (None, ""):
            status = previous or ("unconfirmed" if kind == "event" else "")
        if status not in ("", "planned", "completed", "cancelled", "postponed", "unconfirmed"):
            raise ValueError("unknown event status")
    if (kind == "temporary" and "expires_on" not in op and target and target.kind == kind
            and target.expires_at is not None):
        expiry = target.expires_at
    elif kind == "temporary":
        until = _parse_date(op.get("expires_on"))
        if not until or until == date.max:
            raise ValueError("invalid temporary expiry")
        expiry = datetime.combine(until + timedelta(days=1), time.min).timestamp()
    return dict(content=content, category=category.strip(), subject=subject, kind=kind, weight=weight,
                  related_ids=list(dict.fromkeys(related)), event_status=status, event_date=event,
                  expires_at=expiry, occurred_from=start, occurred_to=end, date_basis=basis,
                  retention_reason=reason.strip(), tags=list(dict.fromkeys(tags)), emotional_note=note.strip())


def _apply_one(facts, op, rows, allowed, by_id, threshold):
    target = by_id[op["fact_id"]] if op["op"] != "add" else None
    evidence = _supported_evidence(op, rows)
    if op["op"] == "confirm":
        _merge_evidence(target, evidence)
        return "confirmed", target

    fields = _fields(op, target, allowed, by_id)
    if fields["subject"] != "self" and any(r["source"] == "reflection" for r in evidence):
        raise ValueError("Cannot merge reflection evidence into another subject")
    from src.memory.timeline_query import fields as event_fields
    fields.update(event_fields(op, target, facts, allowed, evidence, rows, fields["kind"], fields["subject"]))
    if (target and fields.get("timeline") and target.event_status in ("planned", "postponed")
            and fields["event_status"] == "completed" and fields["event_date"]
            and fields["event_date"] == target.event_date
            and op.get("completion_date_confirmed") is not True
            and not any(datetime.fromtimestamp(r["timestamp"]).date().isoformat() == target.event_date
                        for r in evidence)):
        # The statement confirms an outcome but not when the planned activity took place.
        fields.update(event_date=None, occurred_from=None, occurred_to=None, date_basis="unknown")
    if fields["weight"] < threshold:
        return "skipped", None
    fields["weight"] = round(fields["weight"], 2)
    kind, subject = fields["kind"], fields["subject"]
    content, event = fields["content"], fields["event_date"]
    expiry, status = fields["expires_at"], fields["event_status"]
    if target and all(getattr(target, k) == v for k, v in fields.items()):
        _merge_evidence(target, evidence)
        return "confirmed", target
    duplicate = next((f for f in facts if f is not target and (not f.archived or _is_cold_experience(f))
                      and f.timeline.get("id") == fields.get("timeline", {}).get("id")
                      and f.subject == subject and (f.kind or "stable") == kind
                      and f.event_date == event and (kind == "event" or f.expires_at == expiry)
                      and (f.occurred_from, f.occurred_to) == (fields["occurred_from"], fields["occurred_to"])
                      and normalize(f.content) == normalize(content)
                      and (kind != "experience" or _same_experience(f, fields, evidence))), None)
    if duplicate:
        prior_status = duplicate.event_status or ("planned" if kind == "event" else "")
        if target or prior_status != status:
            raise ValueError("target conflicts with existing memory")
        if writable_target(duplicate, clock.time()) and not duplicate.archived:
            _merge_evidence(duplicate, evidence)
        return "duplicate", duplicate
    if target is None:
        source = "reflection" if any(ref["source"] == "reflection" for ref in evidence) else "auto"
        target = LongTermFact(**fields, source=source, is_manual=False, recorded_at=clock.time())
        facts.append(target)
        result = "added"
    else:
        target.versions.append(target.snapshot())
        if target.archived:
            target.archive_revision = uuid.uuid4().hex
        for field, value in fields.items():
            setattr(target, field, value)
        target.updated_at = clock.time()
        if fields.get("change_type") == "correction" or kind != "experience" or target.versions[-1]["subject"] != subject:
            target.evidence = []
        result = "updated"
    _merge_evidence(target, evidence)
    return result, target


def _merge_evidence(fact, evidence):
    unique = {_evidence_key(row): row for row in [*fact.evidence, *evidence]}
    fact.evidence = list(unique.values())
