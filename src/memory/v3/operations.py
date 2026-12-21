"""Generation-local commands. Host checks visibility/policy and owns the transaction."""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import re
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


_COMMON = {"op", "group", "evidence", "quote", "quotes", "quote_start", "subject", "reason", "resolves"}
_TARGET = {"id", "expected_revision"}
_PAIR = _TARGET | {"target_id", "target_revision"}
_CONTENT = {"content", "kind", "category", "topic", "activity", "related_topics", "weight", "keywords",
            "emotional_note", "retention_reason", "event_status", "event_date", "date_basis",
            "occurred_from", "occurred_to", "expires_on", "metrics"}
_FIELDS = {
    "add": _CONTENT, "update": _CONTENT | _TARGET, "reinforce": _TARGET,
    "archive": _TARGET, "forget": _TARGET, "keep": _TARGET,
    "link": _PAIR | {"relation"}, "merge": _PAIR | {"content"},
    "consolidate": {"member_ids", "member_revisions", "content"},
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


def _text(value):
    return isinstance(value, str) and bool(value.strip())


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
        quote = op.get("quote") if not index else quotes.get(ref)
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


_DAYS = {"前天": -2, "昨天": -1, "昨晚": -1, "今天": 0, "今晚": 0, "明天": 1, "后天": 2,
         "yesterday": -1, "today": 0, "tomorrow": 1}


def _dated(op, day, fact, *, quote):
    """Resolve unambiguous dates relative to speech, never the worker clock."""
    quote = quote.casefold()
    dates = {day + timedelta(days=n) for marker, n in _DAYS.items() if marker in quote}
    for week, weekday in re.findall(r"(上|本|这|下)(?:周|星期)([一二三四五六日天])", quote):
        offset = {"上": -7, "本": 0, "这": 0, "下": 7}[week]
        dates.add(day + timedelta(days=offset - day.weekday() + "一二三四五六日".index(weekday.replace("天", "日"))))
    basis = "relative" if dates else "explicit"
    for y, m, d in re.findall(r"(\d{4})[-年](\d{1,2})[-月](\d{1,2})", quote):
        dates.add(datetime(int(y), int(m), int(d)).date())
    if fact is None:
        # A message timestamp is provenance, never a default occurrence.
        supported = {d.isoformat() for d in dates}
        bounds = {op.get(k) for k in ("occurred_from", "occurred_to") if op.get(k)}
        if supported and (bounds - supported or
                          (op.get("event_date") and op["event_date"] not in supported)):
            raise ValueError("date_conflict")
        if len(dates) != 1:
            if len(bounds) == 2 and bounds == supported and not op.get("event_date"):
                return dict(op, event_date=None, date_basis=basis)
            return dict(op, event_date=None, occurred_from=None, occurred_to=None, date_basis="unknown")
    if len(dates) == 1:
        anchored = dates.pop().isoformat()
        if op.get("event_date") and op["event_date"] != anchored:
            raise ValueError("date_conflict")
        return dict(op, event_date=anchored, date_basis=basis)
    if op.get("event_date") and not (fact and op["event_date"] == fact.event_date):
        if dates or op["event_date"] != day.isoformat() or op.get("date_basis") in ("relative", "explicit"):
            raise ValueError("unverified_date")
        return dict(op, date_basis="inferred")
    return op


def _quantities(text, unit):
    pattern = (r"(?<![\dA-Za-z.+/−-])(?<!\d,)([+-]?(?:\d+(?:\.\d+)?|\.\d+))[ \t]*"
               + re.escape(unit) + r"(?![\w/²³^·])")
    for match in re.finditer(pattern, text):
        yield match.start(), match.end(), Decimal(match[1])


def _measurements(raw, row, anchor):
    """Match whole quantities inside the verified quote, including token boundaries outside it."""
    from ..timeline_query import label
    if not isinstance(raw, list):
        return [], 1
    start = anchor.start - row.get("start_char", 0)
    end = anchor.end - row.get("start_char", 0)
    valid = []
    for item in raw[:20]:
        value = item.get("value") if isinstance(item, dict) else None
        if type(value) not in (int, float) or not abs(value) <= 1e15:
            continue
        try:
            name = label(item.get("name"))
            unit = item.get("unit")
            label(unit)  # Same size bound, preserve case-sensitive unit symbols.
        except ValueError:
            continue
        unit = unit.strip()
        if not re.fullmatch(r"[^\W\d_][\w°%·/²³^-]*|[%°℃℉‰]([A-Za-z]+)?", unit):
            continue
        if any(start <= left and right <= end and quantity == Decimal(str(value))
               for left, right, quantity in _quantities(row["content"], unit)):
            valid.append(dict(name=name, value=value, unit=unit))
    return valid, len(raw) - len(valid)


def _check_metric_edit(fact, content, metrics):
    """Never publish a changed reading alongside the superseded quantity."""
    if content == fact.content and re.search(r"\d", content):
        raise Blocked("metrics_content_conflict")
    units = {m["unit"] for m in [*fact.timeline.get("metrics", []), *metrics]
             if isinstance(m, dict) and _text(m.get("unit"))}
    for unit in units:
        allowed = {Decimal(str(m["value"])) for m in metrics if m["unit"] == unit}
        if any(quantity not in allowed for _, _, quantity in _quantities(content, unit)):
            raise Blocked("metrics_content_conflict")


def _fields(op, fact, by_id, evidence):
    kind = op.get("kind", fact.kind if fact else "stable")
    if not isinstance(kind, str) or kind not in legacy._KINDS:
        raise ValueError("invalid_kind")
    day = legacy._parse_date(evidence[0]["local_date"])
    dated = kind in ("event", "experience")
    if dated and fact and any(k in op for k in ("content", "event_date", "event_status")):
        op = _dated(op, day, fact, quote=op["quote"])
    if "weight" in op and type(op["weight"]) not in (int, float):
        raise ValueError("invalid_weight")
    try:
        fields = legacy._fields(op, fact, by_id, by_id)
    except (TypeError, OverflowError, OSError) as exc:
        raise ValueError("invalid_fields") from exc
    if dated and not fact:
        # Validate calendar syntax and field compatibility before dropping guesses.
        fields = _dated(fields, day, None, quote=op["quote"])
    if fields["subject"] not in ("user", "shared", "self", "third_party"):
        raise ValueError("invalid_subject")
    if fields["event_status"] == "completed":
        if any(value and value > day.isoformat() for value in (
                fields["event_date"], fields["occurred_from"], fields["occurred_to"])):
            raise ValueError("future_completion")
        if fact and fact.event_status in ("planned", "postponed"):
            if any(e["source"] == evidence[0]["source"] and e["id"] == evidence[0]["id"]
                   for e in fact.evidence):
                raise Blocked("missing_completion_evidence")
            if not op.get("event_date"):
                fields.update(event_date=None, occurred_from=None, occurred_to=None, date_basis="unknown")
    return fields


def _targets(op):
    action = op["op"]
    if action == "consolidate":
        ids, revisions = op.get("member_ids"), op.get("member_revisions")
        if (not isinstance(ids, list) or len(ids) < 2 or not all(map(_text, ids))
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


def _assign(db, fact, op):
    """Resolve aliases through the directory before deciding whether to version the fact."""
    from . import topics
    names = topics.for_fact(db, fact.id)
    name = op.get("topic", names[0] if names else fact.category)
    related = op.get("related_topics", names[1:])
    if not _text(name) or not isinstance(related, list) or not all(map(_text, related)):
        raise ValueError("invalid_topics")
    db.execute("SAVEPOINT v3_assignment")
    topics.assign(db, fact, name, related)
    assigned = topics.for_fact(db, fact.id)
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
    from .store import load_facts, restore_metadata, save_facts

    def invalid(refs):
        nonlocal changed
        for e in refs:
            key = _source_key(e)
            if key not in sources:
                continue
            row = sources[key]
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

    changed = False
    facts = load_facts(db)
    for index, fact in enumerate(facts):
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
        if db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='projection_changed'").fetchone():
            db.execute("INSERT OR IGNORE INTO projection_changed VALUES(2)")
        save_facts(db, facts)


def revalidate_source(db, old, msg):
    """Scheduler hook. msg is the complete newly authorized view or None."""
    if msg is not None and ("start_char" in msg or "end_char" in msg):
        raise ValueError("full_source_required")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_facts'").fetchone():
        current = dict(msg, content_hash=message_hash(msg["content"])) if msg else None
        _revalidate(db, {_source_key(old): current})


def _overlaps(fact, anchor, primary):
    # A shorter re-quotation of an old version is not a new occurrence.
    for version in [*fact.versions, {"evidence": fact.evidence}]:
        for e in version.get("evidence", []):
            if (_source_key(e) == _source_key(primary)
                    and e.get("content_hash") == primary["content_hash"]
                    and e.get("start_char", 0) < anchor.end and anchor.start < e.get("end_char", anchor.end)):
                return True
    return False


def _write(db, op, facts, targets, evidence, anchor):
    from . import topics
    action = op["op"]
    by_id = {f.id: f for f in facts}
    members = []
    for key, rev in targets:
        _check(by_id.get(key), rev, action)
        members.append(by_id[key])
    fact = members[0] if members else None
    subject = op.get("subject", fact.subject if fact else "user")
    if fact and subject != fact.subject:
        raise Blocked("subject_mismatch")
    if not evidence:
        if any(not f.is_active() or not f.evidence or f.retention_reason for f in members):
            raise Blocked("ineligible_review")
    elif subject != "self" and (evidence[0]["speaker_role"] != "user"
                              or any(e["source"] == "reflection" for e in evidence)):
        raise Blocked("missing_user_evidence")

    if (subject == "user" and action in ("add", "update", "merge")
            and op.get("kind", fact.kind if fact else "stable") in ("stable", "address")
            and any(e["speaker_role"] != "user" for e in evidence)):
        raise Blocked("missing_user_evidence")

    if action in ("add", "update"):
        rewrite = fact and _text(op.get("content")) and op["content"].strip() != fact.content
        base = fact
        timeline = dict(fact.timeline) if fact else {}
        if rewrite:
            # Replacing evidence retires every derived field of that assertion.
            # Keep the identity and protection checks, never the old text labels.
            base = replace(fact, category="other", weight=1.0, tags=[], related_ids=[],
                           retention_reason="", emotional_note="", event_date=None,
                           occurred_from=None, occurred_to=None, date_basis="unknown")
            timeline = {"id": fact.timeline.get("id") or fact.id}
            op = {"event_status": "unconfirmed" if op.get("kind", fact.kind) == "event" else "",
                  "topic": op.get("category") or "other", "related_topics": [], **op}
        fields = _fields(op, base, by_id, evidence)
        if "metrics" in op:
            if fields["kind"] not in ("event", "experience"):
                raise ValueError("metrics_require_occurrence")
            timeline["metrics"] = op["metrics"]
            timeline.pop("invalid_metrics", None)
            if op["invalid_metrics"]:
                timeline["invalid_metrics"] = op["invalid_metrics"]
        if "activity" in op:
            from ..timeline_query import label
            timeline["activity"] = label(op["activity"])
        events = EventMap(db)
        if fact is None:
            if any(_overlaps(f, anchor, evidence[0]) for f in facts):
                raise Blocked("existing_event")
            event_id = events.resolve(anchor, "e_" + EventMap.operation_id("event", "", 0, anchor)[:32])
            source = "reflection" if anchor.stream == "reflection" else "auto"
            fact = LongTermFact(**fields, id="f_" + event_id[2:], source=source, is_manual=False,
                                recorded_at=time.time(), timeline=dict(timeline, id=event_id), evidence=evidence)
            fact.timeline["topic"], _ = _assign(db, fact, op)
            facts.append(fact)
        else:
            reassigned = False
            memberships = topics.for_fact(db, fact.id)
            if "topic" in op or "related_topics" in op:
                primary, reassigned = _assign(db, fact, op)
                if reassigned or rewrite:
                    timeline["topic"] = primary
            fields["timeline"] = timeline
            changed = {k for k, v in fields.items() if getattr(fact, k) != v}
            if not changed and not reassigned:
                return fact.id, False
            correction = bool(changed & {"content", "kind", "event_date", "event_status",
                                         "occurred_from", "occurred_to", "expires_at"})
            if correction and "metrics" not in op:
                timeline.pop("metrics", None)
                timeline.pop("invalid_metrics", None)
            if "metrics" in op and timeline["metrics"] != fact.timeline.get("metrics", []):
                _check_metric_edit(fact, fields["content"], timeline["metrics"])
                correction = True
            topics.invalidate(db, fact.id)
            _snapshot(fact)
            for key, value in fields.items():
                setattr(fact, key, value)
            if correction:
                fact.timeline["id"] = events.resolve(anchor, fact.timeline.get("id") or fact.id)
                previous = fact.evidence
                fact.evidence = evidence
                if not rewrite:
                    # Partial edits still rely on the former body and its citations.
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
    elif action == "reinforce":
        if any(e["speaker_role"] != "user" for e in evidence):
            raise Blocked("not_user_confirmation")
        previous = {(e["source"], e["id"]) for version in [*fact.versions, {"evidence": fact.evidence}]
                    for e in version.get("evidence", [])}
        fresh = [e for e in evidence if (e["source"], e["id"]) not in previous]
        if not fresh:
            return fact.id, False
        _snapshot(fact)
        legacy._merge_evidence(fact, fresh)
    elif action == "link":
        refs = [f"{e['source']}:{e['id']}#{e['start_char']}-{e['end_char']}" for e in evidence]
        changed = topics.link(db, fact.id, members[1].id, op.get("relation", "related_to"), evidence=refs)
        return fact.id, changed
    elif action == "merge":
        dest = members[1]
        if (fact.subject != dest.subject or fact.kind != dest.kind or fact.expires_at != dest.expires_at
                or fact.kind in ("event", "experience")):
            raise Blocked("incompatible_merge")
        if evidence:
            # Requoting either input (including an old revision) supplies no
            # independent basis for rewriting the survivor.
            cited = {(e["source"], e["id"]) for f in members
                     for version in [*f.versions, {"evidence": f.evidence}]
                     for e in version.get("evidence", [])}
            if (evidence[0]["source"], evidence[0]["id"]) in cited:
                raise Blocked("unproven_duplicate")
            content = _fields({"content": op.get("content")}, dest, by_id, evidence)["content"]
        else:
            # Duplicate-only maintenance cannot manufacture a new assertion.
            if op.get("content", dest.content) != dest.content:
                raise Blocked("review_cannot_rewrite")
            if not maintenance.duplicate(db, fact, dest):
                raise Blocked("unproven_duplicate")
            content = dest.content
        for f in members:
            topics.invalidate(db, f.id)
        _snapshot(dest)
        dest.content = content
        legacy._merge_evidence(dest, fact.evidence + evidence)
        _archive(fact, "merged")
        fact.merged_into = dest.id
        fact.merged_source_version = semantic_version(fact)
        fact.merged_target_version = semantic_version(dest)
        return dest.id, True
    elif action == "consolidate":
        if not _text(op.get("content")):
            raise ValueError("missing_summary")
        digest = topics.consolidate(db, facts, [f.id for f in members], op["content"])
        for f in members:
            _archive(f, "consolidated")
        return digest, True
    else:
        if action == "forget":
            topics.invalidate(db, fact.id)
        _archive(fact, "forgotten" if action == "forget" else "archived")
    return fact.id, True


def _one(db, op, rows, allow_forget, facts, job_id):
    from . import undo as reversals
    op = dict(op)
    review = op.pop("_review", None)
    action = op.get("op")
    if "group" in op and not _text(op["group"]):
        raise ValueError("invalid_group")
    if not _text(action) or action not in _FIELDS:
        raise ValueError("unknown_operation")
    if op.keys() - _COMMON - _FIELDS[action]:
        raise ValueError("unexpected_fields")
    if action == "forget" and allow_forget is not True:
        raise Blocked("forget_disabled")
    if review is not None and (action not in ("archive", "merge", "consolidate")
                               or not isinstance(review, dict)
                               or op.keys() & {"evidence", "quotes", "quote", "quote_start"}):
        raise ValueError("invalid_review")
    if action == "keep":
        if "id" in op:
            key, rev = _targets(op)[0]
            _check(next((f for f in facts if f.id == key), None), rev, action)
        if "evidence" in op:
            _evidence(op, rows)
        return dict(op=action, id=op.get("id", ""), status="unchanged", reason="keep")
    targets = _targets(op)
    if review is not None:
        if any(review.get(fid) != rev for fid, rev in targets):
            raise Blocked("outside_review")
        anchor, evidence, spans = None, [], []
        key = sha256(json.dumps(["review", action, targets]).encode()).hexdigest()
    else:
        anchor, evidence = _evidence(op, rows)
        if "metrics" in op:
            op["metrics"], op["invalid_metrics"] = _measurements(op["metrics"], rows[op["evidence"][0]], anchor)
        # A policy edit elsewhere can change the full-message hash and page key.
        # Use the verified quote at this exact position within this closed turn.
        spans = [{k: v for k, v in e.items() if k != "content_hash"} for e in evidence]
        anchor = replace(anchor, fingerprint=message_hash(json.dumps(spans[0], sort_keys=True)))
        key = EventMap.operation_id(action, targets, op.get("relation", "related_to") if action == "link" else "", anchor)
    # Exclude transport-only fields: page numbers and group order do not identify an event.
    payload = {k: v for k, v in op.items() if k not in (
        "evidence", "quote", "quotes", "quote_start", "resolves", "group", "member_ids", "reason")}
    digest = sha256(json.dumps([payload, spans], sort_keys=True, allow_nan=False).encode()).hexdigest()
    previous = db.execute("SELECT payload_hash,result_id FROM v3_changes WHERE operation_id=?", (key,)).fetchone()
    if previous:
        if previous[0] != digest:
            raise Blocked("operation_conflict")
        return dict(op=action, id=previous[1], status="unchanged", reason="replay")
    before = reversals.capture(db, op, targets)
    result, changed = _write(db, op, facts, targets, evidence, anchor)
    if changed:
        db.execute("INSERT INTO v3_changes VALUES(?,?,?,?,?,?)",
                   (key, digest, result, action, json.dumps(targets), json.dumps(evidence)))
        ids = [fid for fid, _ in targets] or [result]
        after = {f.id: fact_action_revision(f) for f in facts if f.id in ids}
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
    if sources:
        _revalidate(db, sources)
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
        db.execute("SAVEPOINT v3_command")
        try:
            for index, op in group:
                facts = load_facts(db)
                try:
                    result = _one(db, op, rows, allow_forget, facts, job_id)
                except Blocked:
                    raise
                except ValueError as exc:
                    raise Invalid(str(exc)) from exc
                if result["status"] == "applied" and result["op"] != "link":
                    save_facts(db, facts)
                results[index] = result
        except (Invalid, Blocked) as error:
            db.execute("ROLLBACK TO v3_command")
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
