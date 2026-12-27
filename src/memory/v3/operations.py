"""Generation-local commands. Host checks visibility/policy and owns the transaction."""
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
import json
import sqlite3
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import fact_operations as legacy
from ..extraction_batches import message_hash
from ..long_term_store import LongTermFact, fact_action_revision
from ..recall import semantic_version
from ..source_policy import intersects_mask
from .identity import Anchor, EventMap
from . import maintenance


class Blocked(ValueError):
    pass


class Invalid(ValueError):
    pass


_COMMON = {"op", "group", "evidence", "quote", "quotes", "quote_start", "subject", "reason", "resolves", "protect"}
_TARGET = {"id", "expected_revision"}
_PAIR = _TARGET | {"target_id", "target_revision"}
_CONTENT = {"content", "kind", "category", "topic", "activity", "related_topics", "weight", "keywords",
            "emotional_note", "retention_reason", "event_status", "event_date", "date_basis",
            "occurred_from", "occurred_to", "expires_on", "metrics"}
_FIELDS = {
    "add": _CONTENT, "update": _CONTENT | _TARGET, "reinforce": _TARGET,
    "archive": _TARGET, "forget": _TARGET, "keep": _TARGET,
    "link": _PAIR | {"relation"}, "merge": _PAIR | {"content"},
    "consolidate": {"member_ids", "member_revisions", "content", "keep_ids", "previous_digest"},
}


def init(db):
    from . import undo as reversals
    reversals.init(db)
    EventMap(db)
    maintenance.init(db)
    db.execute("""CREATE TABLE IF NOT EXISTS v3_metadata(
        fact_id TEXT, version INTEGER, previous INTEGER NOT NULL, memberships TEXT NOT NULL,
        PRIMARY KEY(fact_id,version))""")
    db.execute("""CREATE TABLE IF NOT EXISTS v3_review_undo(
        change_id TEXT PRIMARY KEY, revisions TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS v3_changes(
        operation_id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, result_id TEXT NOT NULL,
        action TEXT NOT NULL, targets TEXT NOT NULL, evidence TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS v3_link_source ON v3_changes(result_id) WHERE action='link'")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def bind_message(op, rows, subject="user"):
    """A single available speaker turn needs no selector. Never guess between turns."""
    if op.get("evidence") not in (None, []):
        return op
    if isinstance(op.get("quotes"), dict) and op["quotes"]:
        return dict(op, evidence=list(op["quotes"]))
    role = "assistant" if op.get("subject", subject) == "self" else "user"
    keys = [key for key, row in rows.items()
            if row.get("role") == role and not row.get("foreign_speaker")]
    return dict(op, evidence=keys) if len(keys) == 1 else op


def _evidence(op, rows):
    refs, quotes = op.get("evidence"), op.get("quotes", {})
    if not isinstance(refs, list) or not refs or not isinstance(quotes, dict):
        raise ValueError("missing_evidence")
    evidence = []
    for index, ref in enumerate(refs):
        row = rows.get(ref) if _text(ref) else None
        if not row:
            raise ValueError("unknown_reference")
        if row.get("no_record") or row.get("denied") or row.get("withdrawn"):
            raise Blocked("source_denied")
        source = row.get("source")
        if source not in ("single", "reflection") and not (
                _text(source) and source.startswith("group:") and source[6:].strip()):
            raise ValueError("invalid_source")
        # Model references are page-local. Validate the host's original key separately.
        base = key = f"{source}:{row.get('id')}"
        if "start_char" in row:
            key += f"#{row['start_char']}-{row.get('end_char')}"
        original = row.get("reference")
        full = original == base and row.get("start_char", 0) == 0
        if original != key and not full and (
                original != ref or ref.startswith(("single:", "group:", "reflection:"))):
            raise ValueError("mismatched_reference")
        item, = legacy._supported_evidence({"evidence": [key]}, {key: dict(row, reference=key)})
        text = row.get("content")
        # A row key selects the complete authorized slice. An explicit excerpt
        # from a legacy client can still narrow it.
        quote = quotes.get(ref, text)
        if not index and "quote" in op:
            if ref in quotes and quote != op["quote"]:
                raise ValueError("conflicting primary evidence")
            quote = op["quote"]
        # An unchanged passage already locates itself. For paraphrases the selected
        # row is the evidence, with no guessed offsets or keyword matching.
        passage = op.get("content")
        if (not index and "quote" not in op and ref not in quotes and op.get("op") in ("add", "update")
                and _text(passage) and _text(text) and text.count(passage) == 1):
            quote = passage
        if not _text(quote) or not _text(text) or quote not in text:
            raise ValueError("missing_exact_quote")
        start = text.index(quote)
        if not index and "quote_start" in op:
            start = op["quote_start"]
            if type(start) is not int or not text.startswith(quote, start):
                raise ValueError("invalid_quote_start")
        elif text.find(quote, start + 1) >= 0:
            raise ValueError("ambiguous_quote")
        if (full or "start_char" not in row) and row.get("content_hash") != message_hash(text):
            raise Blocked("source_changed")
        anchor = Anchor.at(row, start, start + len(quote))
        if intersects_mask(row.get("masked_spans"), anchor.start, anchor.end):
            raise Blocked("source_denied")
        try:
            zone = ZoneInfo(row["timezone"]) if row.get("timezone") else None
            local = datetime.fromtimestamp(item["timestamp"], zone)
            if zone is None:
                local = local.astimezone()
        except (OverflowError, OSError, ZoneInfoNotFoundError) as exc:
            raise ValueError("invalid_source_time") from exc
        item.update(start_char=anchor.start, end_char=anchor.end,
                    local_date=local.date().isoformat(), timezone=str(local.tzinfo),
                    quote_hash=message_hash(quote), turn_id=row.get("turn_id"))
        if _text(row.get("speaker")):
            item["speaker"] = row["speaker"]
        if not index:
            primary = anchor
        evidence.append(item)
    return primary, evidence


def review_citation(op, rows):
    """Validate a page-only no-change receipt without granting a fact action."""
    if (op.keys() - {"op", "resolves", "reason", "evidence", "quote", "quotes", "quote_start"}
            or op.get("op") != "keep" or not _text(op.get("reason"))):
        raise ValueError("invalid_review")
    _, evidence = _evidence(op, rows)
    return [{k: item[k] for k in ("source", "id", "start_char", "end_char", "quote_hash")}
            for item in evidence]


def _measurements(raw):
    """Only validate the shape of model-supplied readings. Evidence is verified separately."""
    from ..timeline_query import label
    if not isinstance(raw, list) or len(raw) > 20:
        raise ValueError("invalid_metrics")
    values = []
    for item in raw:
        value = item.get("value") if isinstance(item, dict) else None
        if type(value) not in (int, float) or not abs(value) <= 1e15:
            raise ValueError("invalid_metrics")
        unit = item.get("unit")
        label(unit)
        values.append(dict(name=label(item.get("name")), value=value, unit=unit.strip()))
    return values


def _numeric_slot(text, start, end):
    """Expand a changed range to a whole numeric token, including shared digits."""
    def part(ch):
        return ch.isnumeric() or ch in ".+-"
    while start and part(text[start - 1]):
        start -= 1
    while end < len(text) and part(text[end]):
        end += 1
    return text[:start], text[start:end], text[end:]


def _metric_delta(fact, op):
    """Compatibility for a model replacing exactly one reading in its own prior text.

    No interpretation of the conversation. Bind the model-selected new value to
    a single existing unit, and only when the cited source contains that value.
    """
    metrics = fact.timeline.get("metrics")
    if (not metrics or not fact.evidence or fact.kind not in ("event", "experience")
            or any(k in op and op[k] != getattr(fact, k) for k in (
                "kind", "subject", "event_date", "occurred_from", "occurred_to", "event_status"))
            or op.get("activity", fact.timeline.get("activity")) != fact.timeline.get("activity")):
        return None
    old, new = fact.content, op["content"].strip()
    if old == new:
        return None
    start = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b), min(len(old), len(new)))
    tail = 0
    while tail < min(len(old), len(new)) - start and old[-1-tail] == new[-1-tail]:
        tail += 1
    left, prior, right = _numeric_slot(old, start, len(old) - tail)
    prefix, value, suffix = _numeric_slot(new, start, len(new) - tail)
    if not prior or not value or (left, right) != (prefix, suffix):
        return None
    matches = [i for i, m in enumerate(metrics) if isinstance(m, dict) and _text(m.get("unit"))
               and suffix.lstrip().startswith(m["unit"])]
    if len(matches) != 1:
        return None
    index, = matches
    unit = metrics[index]["unit"]
    # Repeated units cannot identify a unique position in the statement.
    if old.count(unit) != 1 or new.count(unit) != 1:
        return None
    # Non-decimal numerals are opaque. The prior value came from the model;
    # do not translate a numeral or infer the unit from the language.
    if not prior.isnumeric() or prior.isdecimal():
        try:
            if float(prior) != metrics[index]["value"]:
                return None
        except ValueError:
            return None
    try:
        number = float(value) if "." in value else int(value)
    except ValueError:
        return None
    if not abs(number) <= 1e15:
        return None
    quoted = value + suffix[:len(suffix) - len(suffix.lstrip())] + unit
    quote = op["quote"]
    pos = quote.find(quoted)
    if pos < 0 or quote.count(quoted) != 1 or (pos and (
            quote[pos - 1].isnumeric() or quote[pos - 1] in ".+-")):
        return None
    end = pos + len(quoted)
    if end < len(quote) and (quote[end].isalnum() or quote[end] == "/"):
        return None
    return [dict(m, value=number) if i == index else dict(m) for i, m in enumerate(metrics)]


def _kind(fact):
    """Records from before types existed carry none. A dated one described an event."""
    return fact.kind or ("event" if fact.event_date else "stable")


def _fields(op, fact, by_id):
    kind = op.get("kind", _kind(fact) if fact else "stable")
    if not isinstance(kind, str) or kind not in legacy._KINDS:
        raise ValueError("invalid_kind")
    if "weight" in op and type(op["weight"]) not in (int, float):
        raise ValueError("invalid_weight")
    try:
        fields = legacy._fields(op, fact, by_id, by_id)
    except (TypeError, OverflowError, OSError) as exc:
        raise ValueError("invalid_fields") from exc
    if fields["event_date"] and any(fields[k] and fields[k] != fields["event_date"]
                                    for k in ("occurred_from", "occurred_to")):
        raise ValueError("date_conflict")
    if (fact and fact.event_status in ("planned", "postponed")
            and fields["event_status"] == "completed"
            and not op.keys() & {"event_date", "occurred_from", "occurred_to"}):
        fields.update(event_date=None, occurred_from=None, occurred_to=None, date_basis="unknown")
    return fields


def _targets(op):
    action = op["op"]
    if action == "consolidate":
        ids, revisions = op.get("member_ids"), op.get("member_revisions")
        if (not isinstance(ids, list) or len(ids) < (1 if op.get("previous_digest") else 2) or not all(map(_text, ids))
                or len(set(ids)) != len(ids) or not isinstance(revisions, dict)
                or set(ids) != set(revisions)):
            raise ValueError("invalid_members_or_revisions")
        pairs = sorted(revisions.items())
    else:
        pairs = [] if action == "add" else [(op.get("id"), op.get("expected_revision"))]
        if action in ("link", "merge"):
            pairs.append((op.get("target_id"), op.get("target_revision")))
            if pairs[0][0] == pairs[1][0]:
                raise ValueError("same_target")
    if any(not _text(key) or not _text(rev) for key, rev in pairs):
        raise ValueError("missing_target_or_revision")
    return pairs


def _check(fact, revision, action):
    if fact is None:
        raise ValueError("unknown_target")
    if fact_action_revision(fact) != revision:
        raise Blocked("stale_revision")
    if legacy._protected(fact):
        raise Blocked("protected")
    if fact.archived and not (fact.archive_reason == "consolidated" and action in ("update", "forget")):
        raise Blocked("inactive_target")


def _snapshot(fact):
    fact.versions.append(fact.snapshot())
    fact.updated_at = time.time()


def _archive(fact, reason):
    _snapshot(fact)
    fact.archived, fact.archive_reason = True, reason


def _assign(db, fact, op, by_id):
    """Resolve aliases through the directory before deciding whether to version the fact."""
    from . import topics
    names = topics.for_fact(db, fact.id, by_id=by_id)
    name = op.get("topic", names[0] if names else fact.category)
    related = op.get("related_topics", names[1:])
    if not _text(name) or not isinstance(related, list) or not all(map(_text, related)):
        raise ValueError("invalid_topics")
    db.execute("SAVEPOINT v3_assignment")
    topics.assign(db, fact, name, related, by_id=by_id)
    assigned = topics.for_fact(db, fact.id, by_id=by_id)
    # Only the primary position matters. Preserve ordering and directory revisions
    # when the model merely shuffled the same secondary topics.
    changed = assigned[:1] != names[:1] or set(assigned[1:]) != set(names[1:])
    if not changed and assigned != names:
        db.execute("ROLLBACK TO v3_assignment")
    db.execute("RELEASE v3_assignment")
    return assigned[0], changed


def _source_key(row):
    return row.get("source"), row.get("id"), row.get("turn_id")


def _revalidate(db, sources):
    """Withdraw unsupported spans independently of any operation savepoint."""
    from . import topics
    from .store import load_facts, restore_metadata, save_delta

    policy = getattr(db, "policy", None)
    retained = policy.retained({k[1] for k in sources if k[0] == "single"}) if policy else set()

    def invalid(refs):
        nonlocal changed
        for e in refs:
            key = _source_key(e)
            if key not in sources:
                continue
            row = sources[key]
            if policy and policy.retains(e, retained):
                continue
            if row is None or intersects_mask(row.get("masked_spans"), e.get("start_char"), e.get("end_char")):
                return True
            if e.get("content_hash") == row["content_hash"]:
                continue
            start, end = e.get("start_char", 0), e.get("end_char", 0)
            if (not 0 <= start < end <= len(row["content"])
                    or row.get("timestamp") != e.get("timestamp") or row.get("role") != e.get("speaker_role")
                    or message_hash(row["content"][start:end]) != e.get("quote_hash")):
                return True
            e["content_hash"] = row["content_hash"]
            changed = True
        return False

    facts = load_facts(db)
    dirty = []
    for index, fact in enumerate(facts):
        changed = False
        for version in fact.versions:
            if not version.get("source_changed") and invalid(version.get("evidence", [])):
                version["source_changed"] = True
                changed = True
        if fact.archive_reason != "source_changed" and invalid(fact.evidence):
            topics.invalidate(db, fact.id)
            restored = restore_metadata(db, fact)
            if restored:
                facts[index] = restored
            else:
                fact.archived, fact.archive_reason = True, "source_changed"
                fact.merged_into = None
            changed = True
        if changed:
            dirty.append(facts[index])
    if dirty:
        if db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='projection_changed'").fetchone():
            db.execute("INSERT OR IGNORE INTO projection_changed VALUES(2)")
        save_delta(db, dirty)
    return facts


def revalidate_source(db, old, msg):
    """Scheduler hook. msg is the complete newly authorized view or None."""
    if msg is not None and ("start_char" in msg or "end_char" in msg):
        raise ValueError("full_source_required")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_facts'").fetchone():
        current = dict(msg, content_hash=message_hash(msg["content"])) if msg else None
        _revalidate(db, {_source_key(old): current})


def _check_archived_spans(facts, evidence):
    """A shorter quotation must not reintroduce a retired record."""
    for fact in facts:
        if not fact.archived:
            continue
        for version in [*fact.versions, {"evidence": fact.evidence}]:
            for old in version.get("evidence", []):
                for ref in evidence:
                    if (_source_key(old) == _source_key(ref)
                            and old.get("content_hash") == ref["content_hash"]
                            and old.get("start_char", 0) < ref["end_char"]
                            and ref["start_char"] < old.get("end_char", ref["end_char"])):
                        raise Blocked("inactive_target")


def _has_user(evidence):
    return any(e.get("speaker_role") == "user" and e.get("source") != "reflection" for e in evidence)


def _write(db, op, by_id, targets, evidence, anchor, *, lock):
    from . import topics
    action = op["op"]
    members = []
    for key, rev in targets:
        _check(by_id.get(key), rev, action)
        members.append(by_id[key])
    fact = members[0] if members else None
    subject = op.get("subject", fact.subject if fact else "user")
    if subject not in ("user", "shared", "self", "third_party"):
        raise ValueError("invalid_subject")
    if fact and action != "update" and subject != fact.subject:
        raise Blocked("subject_mismatch")
    if not evidence:
        if any(not f.is_active() or f.timeline.get("hidden")
               or (not f.evidence and action not in ("archive", "merge", "link")) for f in members):
            raise Blocked("ineligible_review")
    elif (subject != "self" or any(f.subject != "self" for f in members)
          or action in ("reinforce", "keep")) and not _has_user(evidence):
        raise Blocked("missing_user_evidence")

    if action == "update" and anchor is None and evidence:
        # Reviewed stable assertions keep their identity and both sets of citations.
        content = legacy._fields({"content": op["content"]}, fact, by_id, by_id)["content"]
        if content == fact.content:
            return fact.id, False
        _snapshot(fact)
        fact.content = content
        legacy._merge_evidence(fact, evidence)
        fact.change_type = "change"
        return fact.id, True
    if action in ("add", "update"):
        rewrite = fact and _text(op.get("content")) and op["content"].strip() != fact.content
        base = fact
        timeline = dict(fact.timeline) if fact else {}
        inherited_topics = False
        inherited_time = False
        delta = _metric_delta(fact, op) if rewrite else None
        if delta is not None:
            # Keep the original operation digest stable across retries. An
            # explicit metrics list (including an empty list) takes precedence.
            op = {"metrics": _measurements(delta), **op}
        if rewrite:
            base = replace(fact, category="other", weight=1.0, tags=[], related_ids=[],
                           retention_reason="", emotional_note=fact.emotional_note if delta is not None else "", event_date=None,
                           occurred_from=None, occurred_to=None, date_basis="unknown")
            timeline = {"id": fact.timeline.get("id") or fact.id}
            if delta is not None and fact.timeline.get("activity"):
                timeline["activity"] = fact.timeline["activity"]
            prior = topics.for_fact(db, fact.id, by_id=by_id)
            inherited_topics = bool(prior and ("topic" not in op or
                                                (prior[1:] and "related_topics" not in op)))
            if not fact.kind:
                # Decide from the stored date before the rewrite below clears it.
                op = {"kind": _kind(fact), **op}
            kind = op.get("kind", fact.kind)
            inherited_time = kind == "temporary" and fact.expires_at is not None and "expires_on" not in op
            status = "unconfirmed" if kind == "event" else ""
            if kind == _kind(fact) and kind in ("event", "experience"):
                status = fact.event_status
                if not op.keys() & {"event_date", "occurred_from", "occurred_to"} and not (
                        status in ("planned", "postponed") and op.get("event_status") == "completed"):
                    base = replace(base, event_date=fact.event_date, date_basis=fact.date_basis,
                                   occurred_from=fact.occurred_from, occurred_to=fact.occurred_to)
                    inherited_time |= bool(fact.event_date or fact.occurred_from or fact.occurred_to)
                inherited_time |= bool(status and "event_status" not in op)
            op = {"event_status": status,
                  "topic": prior[0] if inherited_topics else op.get("category") or "other",
                  "related_topics": prior[1:] if inherited_topics else [], **op}
        fields = _fields(op, base, by_id)
        if fields["event_status"] == "completed" and (
                not fact or fact.event_status != "completed"
                or op.keys() & {"event_date", "occurred_from", "occurred_to"}):
            # Compare structured local dates only, never parse the wording.
            latest = max(ref["local_date"] for ref in evidence)
            if any(fields[key] and fields[key] > latest
                   for key in ("event_date", "occurred_from", "occurred_to")):
                raise ValueError("future_completion")
        if lock:
            fields["curation_protected"] = True
        if "metrics" in op:
            if fields["kind"] not in ("event", "experience"):
                raise ValueError("metrics_require_occurrence")
            timeline["metrics"] = op["metrics"]
            timeline.pop("invalid_metrics", None)
        if "activity" in op:
            from ..timeline_query import label
            timeline["activity"] = label(op["activity"])
        events = EventMap(db)
        if fact is None:
            _check_archived_spans(by_id.values(), evidence)
            event_id = events.resolve(anchor, "e_" + EventMap.operation_id("event", "", 0, anchor)[:32])
            source = "reflection" if anchor.stream == "reflection" else "auto"
            fact = LongTermFact(**fields, id="f_" + event_id[2:], source=source, is_manual=False,
                                recorded_at=time.time(), timeline=dict(timeline, id=event_id), evidence=evidence)
            fact.timeline["topic"], _ = _assign(db, fact, op, by_id)
            if fact.id in by_id:
                raise Blocked("existing_event")
            by_id[fact.id] = fact
        else:
            reassigned = False
            memberships = topics.original_names(db, fact.id)
            if memberships and topics.owner_assigned(db, fact.id):
                # Routing belongs to the user. A content edit must not move
                # their record, regardless of the proposed replacement label.
                timeline["topic"] = memberships[0]
            elif "topic" in op or "related_topics" in op:
                primary, reassigned = _assign(db, fact, op, by_id)
                if reassigned or rewrite:
                    timeline["topic"] = primary
            fields["timeline"] = timeline
            changed = {k for k, v in fields.items() if getattr(fact, k) != v}
            if not changed and not reassigned:
                return fact.id, False
            correction = bool(changed & {"content", "subject", "kind", "event_date", "event_status",
                                         "occurred_from", "occurred_to", "expires_at"})
            if correction and "metrics" not in op:
                timeline.pop("metrics", None)
                timeline.pop("invalid_metrics", None)
            if "metrics" in op and timeline["metrics"] != fact.timeline.get("metrics", []):
                correction = True
            topics.invalidate(db, fact.id)
            _snapshot(fact)
            for key, value in fields.items():
                setattr(fact, key, value)
            if correction:
                fact.timeline["id"] = events.resolve(anchor, fact.timeline.get("id") or fact.id)
                previous = fact.evidence
                fact.evidence = evidence
                if not rewrite or delta is not None or inherited_topics or inherited_time or topics.owner_assigned(db, fact.id):
                    # Both partial edits and carried topic assignments depend on prior evidence.
                    legacy._merge_evidence(fact, previous)
            else:
                # Topic membership, tags and notes also depend on their cited
                # source. Keep the assertion first and append the new spans.
                legacy._merge_evidence(fact, evidence)
                if not fact.archived and "metrics" not in op:
                    db.execute("INSERT INTO v3_metadata VALUES(?,?,?,?)",
                               (fact.id, fact.record_version, fact.record_version - 1, json.dumps(memberships)))
            fact.change_type = "correction" if correction else "change"
            fact.archived, fact.archive_reason = False, ""
    elif action in ("reinforce", "keep"):
        previous = {(e["source"], e["id"]) for version in [*fact.versions, {"evidence": fact.evidence}]
                    for e in version.get("evidence", [])}
        fresh = [e for e in evidence if (e["source"], e["id"]) not in previous]
        if not _has_user(fresh) and not lock:
            return fact.id, False
        _snapshot(fact)
        legacy._merge_evidence(fact, fresh)
        if lock:
            fact.curation_protected = True
    elif action == "link":
        if not evidence:
            if op.get("relation", "related_to") != "related_to":
                raise Blocked("ineligible_review")
            return fact.id, topics.reviewed_link(db, fact, members[1])
        refs = [f"{e['source']}:{e['id']}#{e['start_char']}-{e['end_char']}" for e in evidence]
        changed = topics.link(db, fact.id, members[1].id, op.get("relation", "related_to"), evidence=refs)
        return fact.id, changed
    elif action == "merge":
        dest = members[1]
        # The destination owns the resulting subject, schema and lifetime.
        if dest.subject != "self" and fact.subject != dest.subject and not _has_user(
                dest.evidence + fact.evidence + evidence):
            raise Blocked("missing_user_evidence")
        if not fact.evidence or not dest.evidence:
            # A citation cannot stand in for a revocable import grant.
            if evidence or fact.evidence or dest.evidence or fact.source != dest.source:
                raise Blocked("incompatible_provenance")
        content = legacy._fields({"content": op.get("content", dest.content)}, dest, by_id, by_id)["content"]
        for f in members:
            topics.invalidate(db, f.id)
        _snapshot(dest)
        dest.content = content
        legacy._merge_evidence(dest, fact.evidence + evidence)
        if not dest.evidence:
            # Carry only the reviewed revision, never create or renew a grant.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_legacy_inheritance'").fetchone():
                changed = db.execute("""UPDATE v3_legacy_inheritance SET revision=?
                    WHERE fact_id=? AND revision=?""",
                    (fact_action_revision(dest), dest.id, targets[1][1]))
                if changed.rowcount != 1:
                    raise Blocked("source_denied")
        _archive(fact, "merged")
        fact.merged_into = dest.id
        fact.merged_source_version = semantic_version(fact)
        fact.merged_target_version = semantic_version(dest)
        return dest.id, True
    elif action == "consolidate":
        if not _text(op.get("content")):
            raise ValueError("missing_summary")
        keep = op.get("keep_ids", [])
        if (not isinstance(keep, list) or not all(map(_text, keep))
                or not set(keep) <= {f.id for f in members}):
            raise ValueError("invalid_keep_ids")
        digest = topics.consolidate(db, by_id.values(), [f.id for f in members], op["content"],
                                    previous=op.get("previous_digest"))
        for f in members:
            if f.id not in keep:
                _archive(f, "consolidated")
        return digest, True
    else:
        if action == "forget":
            topics.invalidate(db, fact.id)
        _archive(fact, "forgotten" if action == "forget" else "archived")
    return fact.id, True


def _one(db, op, rows, allow_forget, facts, job_id, originals):
    from copy import deepcopy
    from . import undo as reversals
    op = dict(op)
    review = op.pop("_review", None)
    support = op.pop("_support", None)
    action = op.get("op")
    if support is not None and (review is None or action not in ("update", "reinforce")):
        raise ValueError("invalid_support")
    if "previous_digest" in op:
        prior = op["previous_digest"]
        if not _text(prior) or not isinstance(review, dict) or review.get(prior) != prior:
            raise Blocked("outside_review")
    if "group" in op and not _text(op["group"]):
        raise ValueError("invalid_group")
    if not _text(action) or action not in _FIELDS:
        raise ValueError("unknown_operation")
    if op.keys() - _COMMON - _FIELDS[action]:
        raise ValueError("unexpected_fields")
    if action == "forget" and allow_forget is not True:
        raise Blocked("forget_disabled")
    if review is not None and ((not support and action not in ("archive", "merge", "consolidate", "link"))
                               or not isinstance(review, dict)
                               or op.keys() & {"evidence", "quotes", "quote", "quote_start"}):
        raise ValueError("invalid_review")
    lock = op.get("protect", False)
    if type(lock) is not bool or (lock and action not in ("add", "update", "keep", "reinforce")):
        raise ValueError("invalid_protection")
    if review is None and (action != "keep" or "evidence" in op or lock):
        if action in ("add", "update", "reinforce"):
            target = facts.get(op["id"]) if _text(op.get("id")) else None
            op = bind_message(op, rows, target.subject if target else "user")
        anchor, evidence = _evidence(op, rows)
        if lock and not _has_user(evidence):
            raise Blocked("missing_user_evidence")
    if action == "keep" and not (lock and "id" in op):
        if "id" in op:
            key, rev = _targets(op)[0]
            _check(facts.get(key), rev, action)
        return dict(op=action, id=op.get("id", ""), status="unchanged", reason="keep")
    targets = _targets(op)
    old_key = None
    if review is not None:
        if any(review.get(fid) != rev for fid, rev in targets):
            raise Blocked("outside_review")
        anchor, evidence, spans = None, [], []
        identity = ["review", action, targets]
        if support:
            _check(facts.get(support), review.get(support), action)
            source = facts[support]
            dest = facts.get(op["id"])
            if (not dest or dest.kind != "stable" or not dest.evidence or support == dest.id
                    or source.subject != dest.subject or not source.is_active() or not dest.is_active()
                    or not _has_user(source.evidence) or source.timeline.get("hidden") or dest.timeline.get("hidden")):
                raise Blocked("invalid_support")
            evidence = source.evidence
            identity.append([support, review[support]])
        if op.get("previous_digest"):
            identity.append(op["previous_digest"])
        key = sha256(json.dumps(identity).encode()).hexdigest()
    else:
        if "metrics" in op:
            op["metrics"] = _measurements(op["metrics"])
        # A policy edit elsewhere can change the full-message hash and page key.
        # Use the verified quote at this exact position within this closed turn.
        spans = [{k: v for k, v in e.items() if k != "content_hash"} for e in evidence]
        anchor = replace(anchor, fingerprint=message_hash(json.dumps(spans[0], sort_keys=True)))
        key = EventMap.operation_id(action, targets, op.get("relation", "related_to") if action == "link" else "", anchor)
        if action in ("add", "update"):
            source = rows[op["evidence"][0]]
            start = anchor.start - source.get("start_char", 0)
            op.setdefault("quote", source["content"][start:start + anchor.end - anchor.start])
            # An explicit span already identifies the event. A complete row can
            # describe multiple events and needs the assertion or target as well.
            if evidence[0]["quote_hash"] == source["content_hash"]:
                old_key = key
                identity = (op.get("subject", "user"), op.get("content")) if action == "add" else op["id"]
                anchor = replace(anchor, fingerprint=message_hash(json.dumps([spans[0], identity], sort_keys=True)))
                key = EventMap.operation_id(action, targets, "", anchor)
    # Exclude transport-only fields: page numbers and group order do not identify an event.
    payload = {k: v for k, v in op.items() if k not in (
        "evidence", "quote", "quotes", "quote_start", "resolves", "group", "member_ids", "reason")}
    digest = sha256(json.dumps([payload, spans], sort_keys=True, allow_nan=False).encode()).hexdigest()
    previous = db.execute("SELECT payload_hash,result_id FROM v3_changes WHERE operation_id=?", (key,)).fetchone()
    if not previous and old_key is not None:
        previous = db.execute("SELECT payload_hash,result_id FROM v3_changes WHERE operation_id=? AND payload_hash=?",
                              (old_key, digest)).fetchone()
    if previous:
        if previous[0] != digest:
            raise Blocked("operation_conflict")
        return dict(op=action, id=previous[1], status="unchanged", reason="replay")
    before = reversals.capture(db, op, targets)
    # Journal only touched objects. A later command may edit the same ID again.
    if action != "link":
        for fid, _ in targets:
            if fid in facts and fid not in originals:
                originals[fid] = deepcopy(facts[fid])
    result, changed = _write(db, op, facts, targets, evidence, anchor, lock=lock)
    if action == "add":
        originals[result] = None
    if changed:
        db.execute("INSERT INTO v3_changes VALUES(?,?,?,?,?,?)",
                   (key, digest, result, action, json.dumps(targets), json.dumps(evidence)))
        ids = [fid for fid, _ in targets] or [result]
        after = {fid: fact_action_revision(facts[fid]) for fid in ids}
        if review is not None:
            db.execute("INSERT INTO v3_review_undo VALUES(?,?)", (key, json.dumps(after)))
        reversals.record(db, job_id, key, before, after)
        return dict(op=action, id=result, status="applied", reason="", change_id=key, changed_ids=ids)
    return dict(op=action, id=result, status="unchanged", reason="no_change")


def undo(db, change_id, *, allowed):
    """Explicit user reversal only. Supply fresh authorized(history=True)."""
    from .undo import undo_change
    return undo_change(db, change_id, allowed=allowed)


def apply(db: sqlite3.Connection, operations: list[dict], rows: dict[str, dict],
          *, allow_forget: bool = False, job_id: str | None = None) -> list[dict]:
    """One savepoint per independent item or explicit atomic group. Never commit."""
    from .store import load_facts, save_facts
    if not db.in_transaction:
        raise RuntimeError("Fact operations require a transaction")
    if job_id is not None and not _text(job_id):
        raise ValueError("invalid_job_id")
    # Slices cannot prove withdrawal outside their bounds. The scheduler checks
    # the entire authorized message before repaging it via revalidate_source.
    sources = {_source_key(r): r for r in rows.values()
               if "start_char" not in r and "end_char" not in r and _text(r.get("content"))
               and message_hash(r["content"]) == r.get("content_hash")}
    snapshot = _revalidate(db, sources) if sources else load_facts(db)
    facts = {f.id: f for f in snapshot}
    results = [None] * len(operations)
    groups = {}
    coverage = {}
    for i, raw in enumerate(operations):
        op = raw if isinstance(raw, dict) else {}
        if op.get("op") == "keep" and set(op) == {"op", "_coverage"}:
            coverage = op["_coverage"]
            results[i] = dict(op="keep", id="", status="unchanged", reason="review")
            continue
        group = op.get("group")
        groups.setdefault(group if _text(group) else i, []).append((i, op))
    for group in groups.values():
        originals = {}
        dirty = {}
        db.execute("SAVEPOINT v3_command")
        try:
            for index, op in group:
                # Persist earlier invalidations before publishing a new link or
                # summary. Both writes remain inside this group's savepoint.
                if dirty and op.get("op") in ("link", "consolidate"):
                    save_facts(db, list(dirty.values()), incremental=True)
                    dirty.clear()
                try:
                    result = _one(db, op, rows, allow_forget, facts, job_id, originals)
                except Blocked:
                    raise
                except ValueError as exc:
                    raise Invalid(str(exc)) from exc
                if result["status"] == "applied" and result["op"] != "link":
                    for fid in result["changed_ids"]:
                        dirty[fid] = facts[fid]
                results[index] = result
            if dirty:
                save_facts(db, list(dirty.values()), incremental=True)
        except (Invalid, Blocked) as error:
            db.execute("ROLLBACK TO v3_command")
            for fid, original in originals.items():
                if original is None:
                    del facts[fid]
                else:
                    facts[fid] = original
            for i, item in group:
                failed = i == index
                status = "invalid" if failed and not isinstance(error, Blocked) else "blocked"
                results[i] = dict(op=item.get("op", ""), id=item.get("id", ""), status=status,
                                  reason=str(error) if failed else "group_rolled_back")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK TO v3_command")
            raise
        finally:
            if db.in_transaction:
                db.execute("RELEASE v3_command")
    if coverage and all(r["status"] in ("applied", "unchanged") for r in results):
        maintenance.acknowledge(db, coverage)
    return results
