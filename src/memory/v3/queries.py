"""Exact, version-bound reads. Only ranked search may limit candidates up front."""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import unicodedata

from ..engine import StaleEngine
from ..extraction_batches import message_hash
from ..source_guard import epoch
from ..source_policy import SourcePolicy
from . import topics, visibility
from .host import is_v3


def read_stamp(manager):
    """Also fence changes between projection, page assembly and tool delivery."""
    if not is_v3(manager):
        raise ValueError("Not a V3 manager")
    version, store = manager.engine_version, manager.facts
    root = Path(manager._storage_root).absolute()
    generation = epoch(root)
    if (generation is None or manager._profile_id != version.profile_id
            or store.version != version or store.registry.root != root):
        raise ValueError("Invalid memory binding")
    policy = SourcePolicy(root, version.profile_instance, profile_id=version.profile_id)
    if not policy.permits_projection():
        raise ValueError("Wrong memory audience")
    try:
        with store._connection(write=False) as db:
            revision = db.execute("SELECT revision FROM v3_fact_state").fetchone()[0]
    except StaleEngine as exc:
        raise ValueError("Stale memory version") from exc
    return (version.token(), revision, generation, policy.version(),
            manager._cfg.get("group_chat_merge_into_history"), manager._cfg.get("reflection_history_enabled"))


def ranked_items(manager, facts):
    """Resolve redirects against all visible active members, even outside the page."""
    if not facts:
        return []
    visible = visibility.authorized(manager, active=True)
    with manager.facts._connection(write=False) as db:
        primary = topics.primary_names(db, visible)
    return [item(f, topic=primary[f.id]) for f in facts if f.id in primary]


def item(f, *, topic=""):
    """Only current assertion and authorized citations. Never serialize versions."""
    refs = [{k: r[k] for k in ("source", "id", "timestamp", "speaker_role", "start_char", "end_char")
             if k in r} for r in f.evidence]
    return dict(id=f.id, revision=visibility.revision(f), content=f.content[:1200],
                legacy_uncited=not f.evidence and not f.is_manual,
                truncated=len(f.content) > 1200, subject=f.subject, kind=f.kind, category=f.category,
                event_id=topics._event(f) or f.id, topic=topic,
                activity=f.timeline.get("activity", ""), date=f.event_date, event_date=f.event_date,
                occurred_from=f.occurred_from, occurred_to=f.occurred_to, date_basis=f.date_basis,
                event_status=f.status_on(), change_type=f.change_type, archive_reason=f.archive_reason,
                evidence=refs, source_message_ids=list(dict.fromkeys(
                    r["id"] for r in refs if r["source"] == "single")))


def history_filter(manager):
    """Raw search has no grant to read archived facts, even via adjacent messages."""
    spans = defaultdict(list)
    with manager.facts._connection(write=False) as db:
        for payload, in db.execute("""SELECT payload FROM v3_facts
                WHERE json_extract(payload,'$.archive_reason') IN ('archived','forgotten')"""):
            fact = json.loads(payload)
            for version in [fact, *fact.get("versions", [])]:
                for ref in version.get("evidence", []):
                    if ref.get("source") == "single":
                        spans[ref["id"]].append(ref)

    def redact(mid, text):
        if not text or mid not in spans:
            return text
        chars = list(text)
        for ref in spans[mid]:
            a, b = ref.get("start_char"), ref.get("end_char")
            if (type(a) is not int or type(b) is not int or not 0 <= a < b <= len(text)
                    or message_hash(text[a:b]) != ref.get("quote_hash")):
                return None
            chars[a:b] = " " * (b - a)
        result = "".join(chars)
        return result if result.strip() else None
    return redact


def _key(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _topic_ids(db, facts, query):
    """A redirect or alias must not make a hidden topic discoverable."""
    visible = {f.id for f in facts}
    members = defaultdict(set)
    for fid, tid in db.execute("SELECT fact_id,topic_id FROM topic_member"):
        if fid in visible:
            members[tid].add(fid)
    roots = {tid: root if root in members else tid for tid, root in topics._roots(db).items()
             if tid in members}
    targets = {roots[tid] for tid, key in db.execute("SELECT topic_id,key FROM topic_name")
               if tid in roots and query in (key, tid)}
    return {fid for tid, root in roots.items() if root in targets for fid in members[tid]}


def _measurements(group):
    # Duplicate reports of one measurement count once. Conflicts are not additive.
    values = defaultdict(set)
    for f in group:
        for metric in f.timeline.get("metrics", []):
            if not isinstance(metric, dict):
                continue
            name, unit, value = (metric.get(k) for k in ("name", "unit", "value"))
            if (all(isinstance(x, str) and x.strip() for x in (name, unit))
                    and type(value) in (float, int) and abs(value) <= 1e15 and math.isfinite(value)):
                values[name, unit].add(Decimal(str(value)))
    return {key: next(iter(v)) for key, v in values.items() if len(v) == 1}


def _metrics(values):
    return [dict(name=n, unit=u, value=int(v) if v == int(v) else float(v))
            for (n, u), v in sorted(values.items())]


def timeline(manager, query, *, start="", end="", limit=10, cursor="", history=False,
             activity="", kind=""):
    """Read recorded events in [start,end). history is a host grant, never inferred from text."""
    if (not all(isinstance(x, str) for x in (query, start, end, cursor, activity, kind))
            or not 0 < len(query.strip()) <= 500 or type(history) is not bool
            or type(limit) is not int or not 1 <= limit <= 50 or len(cursor) > 100
            or not manager._cfg.get("enabled")):
        raise ValueError("Invalid or disabled timeline")
    for bound in (start, end):
        if bound and date.fromisoformat(bound).isoformat() != bound:
            raise ValueError("Invalid date")
    if start and end and start >= end:
        raise ValueError("Invalid interval")
    stamp = read_stamp(manager)
    facts = visibility.authorized(manager, history=history)
    q, activity, kind = map(_key, (query, activity, kind))
    with manager.facts._connection(write=False) as db:
        matches = _topic_ids(db, facts, q)
        primary = topics.primary_names(db, facts)
    date_query = re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){0,2}", q)
    groups = defaultdict(list)
    for f in facts:
        if (kind and f.kind != kind) or (activity and _key(f.timeline.get("activity", "")) != activity):
            continue
        key = topics._event(f) or f.id
        if matches:
            hit = f.id in matches
        elif date_query:
            hit = (f.event_date or "").startswith(q)
        else:
            hit = (q in (key.casefold(), f.id.casefold(), _key(primary[f.id]))
                   or q in f.content.casefold())
        if hit:
            groups[key].append(f)

    rows, days = [], set()
    sums = defaultdict(Decimal)
    kinds, months = Counter(), Counter()
    completed = undated = excluded = 0
    for key, group in groups.items():
        dates = {f.event_date for f in group if f.event_date}
        day = next(iter(dates)) if len(dates) == 1 else ""
        if not day:
            undated += 1
        if (start or end) and (not day or day < start or end and day >= end):
            continue
        group.sort(key=lambda f: f.id)
        done = bool(day) and all(
            f.subject == "user" and f.status_on() == "completed" and not f.timeline.get("legacy")
            and any(r.get("speaker_role") == "user" for r in f.evidence) for f in group)
        if activity and not done:
            excluded += 1
            continue  # Existing activity contract counts only confirmed user completions.
        values = _measurements(group) if done else {}
        if done:
            completed += 1
            days.add(day)
            months[day[:7]] += 1
            for pair, value in values.items():
                sums[pair] += value
        kinds[group[0].kind] += 1
        rows.append((day, key, group, values, done))
    rows.sort(key=lambda r: (not r[0], r[0], r[1]))
    signature = [stamp, sorted(primary.items()), q, activity, kind, start, end, history,
                 [[day, key, done, [f.id for f in group]] for day, key, group, _, done in rows]]
    token = sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()
    offset = 0
    if cursor:
        prefix, _, position = cursor.partition(":")
        if prefix != token or not re.fullmatch("[1-9][0-9]*", position) or int(position) >= len(rows):
            raise ValueError("Stale timeline cursor")
        offset = int(position)
    items = [dict(item(group[0], topic=primary[group[0].id]), date=day or None,
                  metrics=_metrics(values), completed=done,
                  detail_count=len(group)) for day, _, group, values, done in rows[offset:offset+limit]]
    following = offset + len(items)
    if read_stamp(manager) != stamp or not manager._cfg.get("enabled"):
        raise ValueError("Timeline changed")
    return dict(items=items, visible_ids=[r["id"] for r in items], total=len(rows),
                completed=completed, days=len(days), by_kind=dict(kinds), completed_by_month=dict(months),
                measurement_sums=_metrics(sums), excluded=excluded, undated=undated,
                coverage="Authorized records only. Undated records excluded from date ranges.",
                cursor=f"{token}:{following}" if following < len(rows) else "")
