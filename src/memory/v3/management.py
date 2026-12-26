"""Owner projections and short, generation-local changes for Memory V3."""
from collections import defaultdict
from hashlib import sha256
import json
import time
from uuid import uuid4

from ..long_term_store import EXPERIENCE_CONTENT_LIMIT, LongTermFact, _restore_fields, valid_category, _is_iso_date
from . import owner_facts
from ..source_policy import SourcePolicy, intersects_mask
from . import host, operations, outbox, topics, vectors, visibility
from .operations import Blocked
from .store import load_fact, load_facts, save_delta


def digest(*parts):
    return sha256(json.dumps(parts, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def expect(actual, expected):
    if not actual or actual != expected:
        raise Blocked("stale_revision")


def sources(m, refs, *, diary=False):
    """Return only the cited interval. A coordinate alone never authorizes a chat lookup."""
    policy = SourcePolicy(m._storage_root, m.engine_version.profile_instance, profile_id=m._profile_id)
    streams = defaultdict(set)
    for r in refs:
        if visibility._valid_ref(r):
            streams[r["source"]].add(r["id"])
    matches = {s: visibility._verify_stream(m, policy, s, ids) for s, ids in streams.items()}
    result = []
    for r in refs:
        if not visibility._valid_ref(r):
            continue
        row = matches[r["source"]].get(r["id"])
        if not row or row[0] != r.get("timestamp") or row[1] != r.get("speaker_role", r.get("role")):
            continue
        if not diary and not visibility._permitted(r, matches, m._profile_id):
            continue
        text = row[4]
        start, end = r.get("start_char", 0), r.get("end_char", len(text))
        if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text)
                or intersects_mask(row[3], start, end)):
            continue
        result.append(dict(source=r["source"], id=r["id"], timestamp=row[0],
                           speaker_role=row[1], allowed=True, quote=text[start:min(end, start + 1000)]))
    return result


def days(m):
    from . import diary
    rows = []
    while True:
        page = diary.list_days(m, offset=len(rows), limit=100)
        rows.extend(page["items"])
        if len(rows) >= page["total"]:
            return rows
        if not page["items"]:
            raise Blocked("stale_revision")


def day_item(m, row):
    item = {key: row[key] for key in ("date", "summary", "diary", "status")}
    if row.get("legacy"):
        item["legacy"] = True
    if row.get("revision") and row["status"] != "withdrawn":
        item["revision"] = row["revision"]
    if row["status"] != "completed":
        return dict(item, summary="", diary=None, sources=[])
    return dict(item, sources=sources(m, row["sources"], diary=True))


def catalog(db, allowed):
    revisions = {f.id: visibility.revision(f) for f in allowed}
    entries, _, membership = topics._catalog(db, allowed)
    # Automatic topic summaries exclude archived facts. Resolve redirects again
    # over the authorized history, without making a denied destination visible.
    if any(f.archive_reason == "archived" for f in allowed):
        raw = defaultdict(set)
        for tid, fid in db.execute("SELECT topic_id,fact_id FROM topic_member"):
            if fid in revisions:
                raw[tid].add(fid)
        roots = topics._roots(db)
        membership = defaultdict(set)
        for tid, members in raw.items():
            root = roots[tid] if roots[tid] in raw else tid
            membership[root].update(members)
        for tid, name, version in db.execute("SELECT id,name,version FROM topic ORDER BY id"):
            if tid in membership and tid not in entries:
                entries[tid] = dict(id=tid, name=name, version=version, aliases=[], summary="")
        entries = {tid: item for tid, item in entries.items() if tid in membership}
        for label, tid in db.execute("SELECT label,topic_id FROM topic_name ORDER BY key"):
            if tid in raw:
                item = entries[roots[tid] if roots[tid] in raw else tid]
                if label != item["name"] and label not in item["aliases"]:
                    item["aliases"].append(label)
    by_fact = defaultdict(set)
    for tid, ids in membership.items():
        for fid in ids:
            by_fact[fid].add(tid)
    result = {}
    for key, item in entries.items():
        members = membership[key]
        others = {tid for fid in members for tid in by_fact[fid] if tid != key}
        related = [dict(id=k, name=entries[k]["name"]) for k in sorted(others)]
        revision = digest(item, sorted((fid, revisions[fid]) for fid in members))
        result[key] = dict(id=key, name=item["name"], aliases=item["aliases"],
                           summary=item["summary"], related=related, revision=revision)
    return result, membership


def fact_item(f):
    state = f.archive_reason or "active"
    return dict(id=f.id, revision=visibility.revision(f), content=f.content,
                legacy_uncited=not f.evidence and not f.is_manual,
                category=f.category, weight=f.weight, emotional_note=f.emotional_note, tags=f.tags,
                source=f.source, is_manual=f.is_manual, updated_at=f.updated_at, recorded_at=f.recorded_at,
                occurred_from=f.occurred_from, occurred_to=f.occurred_to, date_basis=f.date_basis,
                event_status=f.event_status, expires_at=f.expires_at, record_version=f.record_version,
                date=f.event_date, event_id=topics._event(f) or f.id, subject=f.subject,
                kind=f.kind, pinned=f.pinned, related_ids=f.related_ids, state=state,
                reason=state if state != "active" else "pinned" if f.pinned else "eligible")


def _verified(allowed, evidence, manual):
    return bool((manual or evidence) and hasattr(allowed, "verify")
                and "f" in allowed.verify({"f": evidence}))


def previous(f, allowed):
    for index, row in enumerate(f.versions):
        fields = _restore_fields(row, f)
        if (not fields or row.get("archived") or row.get("merged_into")
                or row.get("timeline", {}).get("hidden")
                or fields["expires_at"] is not None and fields["expires_at"] <= time.time()):
            continue
        if _verified(allowed, fields["evidence"], row.get("is_manual") and row.get("source") == "manual"):
            yield index, fields


def _recover_fields(f, allowed):
    if not f.versions:
        return None
    row = f.versions[-1]
    if isinstance(row, dict) and row.get("archived"):
        if (row.get("archive_reason") not in ("archived", "consolidated")
                or row.get("merged_into") or row.get("timeline", {}).get("hidden")
                or row.get("evidence") != f.evidence or row.get("content") != f.content
                or not _restore_fields(row, f)):
            return None
        return dict(archived=True, archive_reason=row["archive_reason"],
                    archive_revision=row.get("archive_revision", ""))
    return dict(previous(f, allowed)).get(len(f.versions) - 1)


def recovery(facts, allowed):
    for f in facts:
        excluded = getattr(allowed, "excluded", {}).get(f.id)
        if excluded and excluded[0] in ("delete", "delete_archive") and excluded[2] == visibility.revision(f):
            yield dict(id=f.id, revision=excluded[2], content=f.content, date=f.event_date,
                       legacy_uncited=True, can_restore=True)
            continue
        if (f.archive_reason == "forgotten" and f.archived and not f.merged_into
                and not f.timeline.get("hidden") and (f.expires_at is None or f.expires_at > time.time())
                and _verified(allowed, f.evidence, f.is_manual and f.source == "manual")):
            yield dict(id=f.id, revision=visibility.revision(f), content=f.content, date=f.event_date,
                       can_restore=_recover_fields(f, allowed) is not None)


def advanced(m, db, allowed):
    facts = load_facts(db)
    info = vectors.status(m)
    active = sum(f.is_active() for f in allowed)
    expired = sum(not f.archived and f.expires_at is not None and f.expires_at <= time.time() for f in facts)
    forgotten = sum(1 for _ in recovery(facts, allowed))
    policy = getattr(m, "v3_vector_policy", None)
    endpoint = vectors._route(m) if m._cfg.get("vector_enabled") else None
    binding = getattr(policy, "key_binding", None)
    return dict(**info, active=active, expired=expired, forgotten=forgotten,
                revision=digest(m.engine_version.token(), info, active, expired, forgotten, endpoint,
                                binding if isinstance(binding, str) else None,
                                m._cfg.get("v3_max_requests"), m._cfg.get("v3_daily_cost"),
                                m._cfg.get("v3_daily_calls"),
                                getattr(m, "_global_memory_cfg", {}).get("v3_total_cost"),
                                getattr(m, "_global_memory_cfg", {}).get("v3_total_calls"),
                                db.execute("SELECT revision FROM v3_fact_state").fetchone()[0]),
                can_repair=bool(info["vector_pending"]) and info["vector_status"] in
                    ("pending", "degraded", "paused_budget", "max_requests", "ready"))


def _can_run(m, session):
    return bool(session and host._enabled(m, session))


def jobs(db):
    return db.execute("SELECT * FROM runner_jobs ORDER BY started_at DESC,page").fetchall()


def job_row(db, key):
    row = db.execute("SELECT * FROM runner_jobs WHERE page=?", (key,)).fetchone()
    if row is None:
        raise Blocked("unknown_job")
    return row


def job_item(m, session, db, row, *, detail=False, allowed=None):
    key = row["page"]
    usage = host.budget_snapshot(m, job_id=key)
    current = db.execute("SELECT 1 FROM v3_windows WHERE pages IS NOT NULL AND issued=?", (key,)).fetchone()
    state = json.loads(row["checkpoint"])
    resumable = (row["status"] in ("paused_budget", "paused_no_progress", "failed", "interrupted", "partial")
                 and row["reason"] not in ("timeout", "unknown_outcome", "revoked", "scope_changed")
                 and (current is not None or state.get("retry") is not None) and _can_run(m, session))
    result = dict(id=key, revision=digest(m.engine_version.token(), dict(row)), status=row["status"],
                  reason=row["reason"], started_at=row["started_at"], finished_at=row["finished_at"],
                  can_resume=resumable, calls=usage["calls"], cost=usage["cost"])
    from .runner import can_defer
    pending = state.get("deferred") or state
    remaining = pending.get("remaining", [])
    result.update(can_defer=resumable and can_defer(row, state),
                  read_count=len(pending.get("reads", [])),
                  remaining_count=len(remaining) if isinstance(remaining, list) else int(bool(remaining)),
                  cognition_count=0 if state.get("cognition_completed") else len(pending.get("cognition", [])),
                  continued=pending.get("more") is True,
                  deferred=bool(state.get("deferred")))
    review = state.get("review", [])
    result.update(review_count=len(review), applied_count=sum(
        r.get("status") == "applied" for r in state.get("results", [])))
    if not detail:
        return result
    from . import undo
    result.update(decisions=[], receipts=[], rejections=[], changes=[], usage=usage["usage"])
    # Model-provided payloads and query text must not escape through history.
    for column, records in (("decisions", state.get("results", [])),
                            ("rejections", [*review, *state.get("unresolved", [])])):
        for r in records:
            op = r.get("op")
            if op not in (*outbox.ACTIONS, "skip_tracking", "check_mandate", "add", "update",
                          "link", "keep", "merge", "consolidate", "archive", "forget", "reinforce"):
                op = "unknown"
            entry = dict(op=op, status=r.get("status"), reason=r.get("reason", ""))
            if column == "rejections" and r.get("operation_id"):
                # Distinguish repeated reasons without exposing target IDs or evidence.
                entry["id"] = digest(key, r["operation_id"])[:12]
            result[column].append(entry)
            if column != "decisions":
                continue
            if op in outbox.ACTIONS:
                result["receipts"].append({k: r.get(k) for k in ("id", "version", "op", "status")})
            elif r.get("change_id") and r["status"] == "applied":
                try:
                    change = undo.preview(db, r["change_id"], allowed=allowed)
                except Blocked:
                    change = dict(id=r["change_id"], op=op, status="blocked", revision=None,
                                  reason="incomplete_receipt", can_undo=False)
                result["changes"].append(change)
    return result


def _ranges(m, db):
    for source, committed, sealed in db.execute(
            "SELECT source,committed,sealed FROM v3_frontiers WHERE committed<sealed ORDER BY source"):
        try:
            if visibility._path(m, source) is not None:
                yield dict(source=source, committed=committed, sealed=sealed, start=committed + 1, end=sealed)
        except (OSError, ValueError):
            continue


def overview(m, session, db, allowed, *, organization, fingerprint):
    entries, _ = catalog(db, allowed)
    latest = db.execute("SELECT * FROM runner_jobs ORDER BY started_at DESC,page LIMIT 1").fetchone()
    job = job_item(m, session, db, latest) if latest else None
    windows, oldest = db.execute("SELECT count(*),min(created) FROM v3_windows WHERE pages IS NOT NULL").fetchone()
    pending = dict(windows=windows, oldest_at=oldest, ranges=list(_ranges(m, db)))
    counts = dict(topics=len(entries), events=len({topics._event(f) or f.id for f in allowed}),
                  pinned=sum(f.pinned for f in allowed),
                  diaries=sum(1 for d in days(m) if d["status"] == "completed" and d["diary"]))
    budget = dict(host.budget_snapshot(m))
    if not budget.get("pricing_configured"):
        budget.update(spent_cost=None, pending_cost=None, remaining_cost=None)
    can_manual = _can_run(m, session)
    pause = job["reason"] if job and job["status"] not in ("completed", "partial", "running") else ""
    version = digest(m.engine_version.token(), counts, pending, job, can_manual, budget, organization, fingerprint,
                     getattr(getattr(session, "conversation_store", None), "source_revision", None))
    return dict(engine="v3", enabled=bool(m._cfg.get("enabled")), revision=version, counts=counts, organization=organization,
                latest_job=job, pending=pending, budget=budget, pause_reason=pause, can_manual=can_manual)


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_owner_requests(
        id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, authority TEXT NOT NULL, receipt TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS v3_topic_merges(
        id TEXT PRIMARY KEY, src TEXT, dst TEXT, revision TEXT, undone INTEGER DEFAULT 0)""")


def begin(db, request_id, fingerprint, authority):
    init(db)
    prior = db.execute("SELECT * FROM v3_owner_requests WHERE id=?", (request_id,)).fetchone()
    if prior:
        expect(prior["fingerprint"], fingerprint)
        expect(prior["authority"], authority)
        if prior["receipt"] is None:
            raise Blocked("in_progress")
        return json.loads(prior["receipt"])
    db.execute("INSERT INTO v3_owner_requests VALUES(?,?,?,NULL)", (request_id, fingerprint, authority))
    return None


def finish(db, request_id, receipt):
    if not db.execute("UPDATE v3_owner_requests SET receipt=? WHERE id=? AND receipt IS NULL",
                      (json.dumps(receipt), request_id)).rowcount:
        raise Blocked("stale_revision")
    return receipt


def find(items, key):
    for item in items:
        if item.id == key:
            return item
    raise Blocked("not_found")


def _fact_target(db, allowed, action, key, data, *, owner_store=None):
    f = load_fact(db, key)
    if f is None:
        raise Blocked("not_found")
    if action == "recover":
        item = next((r for r in recovery([f], allowed) if r["can_restore"]), None)
        if not item:
            raise Blocked("not_found")
    else:
        expect(visibility.revision(find(allowed, key)), visibility.revision(f))
    expect(visibility.revision(f), data["expected_revision"])
    if not f.evidence and not f.is_manual:
        if (action in ("pin", "correct") and owner_store is not None
                and not f.archived and visibility.is_legacy_inherited(find(allowed, key))):
            return f, None
        return f, owner_facts.transition(f, allowed, action)
    if (action == "unarchive" and f.archive_reason not in ("archived", "consolidated")
            or action == "archive" and f.archive_reason == "archived"):
        raise Blocked("stale_revision")
    fields = None
    if action == "recover":
        fields = _recover_fields(f, allowed)
    elif action == "restore":
        fields = dict(previous(f, allowed)).get(data["index"])
    if action in ("recover", "restore") and fields is None:
        raise Blocked("source_denied")
    return f, fields


def edit(db, allowed, action, key, data, *, owner_store=None):
    f, fields = _fact_target(db, allowed, action, key, data, owner_store=owner_store)
    if isinstance(fields, LongTermFact):
        f = fields
    elif action in ("archive", "delete", "unarchive"):
        f.versions.append(f.snapshot())
        f.updated_at = time.time()
        f.archived = action != "unarchive"
        f.archive_reason = {"archive": "archived", "delete": "forgotten", "unarchive": ""}[action]
        f.archive_revision = uuid4().hex if f.archived else ""
        f.curation_protected = True
    elif action == "pin":
        if f.pinned == data["pinned"]:
            return []
        f.pinned = data["pinned"]
    else:
        f.versions.append(f.snapshot())
        if action == "correct":
            text = data["content"].strip()
            if not text or f.kind == "experience" and len(text) > EXPERIENCE_CONTENT_LIMIT:
                raise ValueError("Invalid content")
            if text == f.content:
                return []
            f.content = text
            f.timeline = {k: v for k, v in f.timeline.items() if k in ("id", "event_id", "topic")}
        else:
            for name, value in fields.items():
                setattr(f, name, value)
        f.updated_at = time.time()
        f.curation_protected = True
        f.review_note = ""
    # An inherited transition supplies the complete signed replacement, including
    # its archive mode when restoring a deletion of an already archived item.
    keep_archive = isinstance(fields, LongTermFact) or (
        action == "recover" and isinstance(fields, dict) and fields.get("archived"))
    if not keep_archive and (f.archive_reason == "consolidated" or action in ("recover", "restore")):
        f.archived, f.archive_reason, f.archive_revision = False, "", ""
    if action in ("pin", "correct") and not f.evidence and not f.is_manual:
        owner_facts.advance_revision(owner_store, db, f, data["expected_revision"])
    topics.invalidate(db, key)
    save_delta(db, [f])
    return [key]


def _merge_members(db, allowed):
    visible = {f.id: visibility.revision(f) for f in allowed}
    roots = topics._roots(db)
    groups = defaultdict(list)
    for tid, fid in db.execute("SELECT topic_id,fact_id FROM topic_member ORDER BY topic_id,fact_id"):
        if tid in roots and fid in visible:
            groups[roots[tid]].append((tid, fid, visible[fid]))
    return groups


def _merge_stamp(db, groups, src, dst):
    members = {src: [], dst: []}
    for member in groups.get(dst, ()):
        members[src if member[0] == src else dst].append(member)
    if not all(members.values()):
        raise Blocked("source_denied")
    versions = list(map(tuple, db.execute(
        "SELECT id,version,redirect FROM topic WHERE id IN (?,?) ORDER BY id", (src, dst))))
    return digest(versions, members)


def merge_history(db, allowed, key=None):
    """Historical names require live evidence on both sides, even after undo."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_topic_merges'").fetchone():
        return
    groups = _merge_members(db, allowed)
    visible = {tid for members in groups.values() for tid, _, _ in members}
    names = {tid: name for tid, name in db.execute("SELECT id,name FROM topic") if tid in visible}
    for row in db.execute("SELECT * FROM v3_topic_merges WHERE ? IS NULL OR id=? ORDER BY rowid DESC",
                          (key, key)):
        if row["src"] not in names or row["dst"] not in names:
            continue
        yield _merge_change(db, row, groups, names)


def _merge_change(db, row, groups, names):
    reason = ""
    if row["undone"]:
        reason = "already_undone"
    elif (row["dst"] not in groups
          or not any(tid == row["src"] for tid, _, _ in groups[row["dst"]])
          or row["revision"] != _merge_stamp(db, groups, row["src"], row["dst"])):
        reason = "stale_revision"
    return dict(id=row["id"], op="topic_merge", status="undone" if row["undone"] else "applied",
                source_name=names[row["src"]], target_name=names[row["dst"]],
                revision=row["revision"], reason=reason, can_undo=not reason)


def create_fact(db, data):
    text = data["content"].strip()
    category = data.get("category", "other").strip()
    weight = data.get("weight", 1.0)
    kind = data.get("kind", "stable")
    day = data.get("event_date")
    if (not valid_category(category) or type(weight) not in (int, float) or not 0 <= weight <= 1
            or kind not in ("stable", "experience") or day is not None and not _is_iso_date(day)
            or kind == "experience" and len(text) > EXPERIENCE_CONTENT_LIMIT):
        raise ValueError("Invalid fact")
    fact = LongTermFact(text, id="f_" + uuid4().hex, category=category, weight=float(weight),
                        kind=kind, event_date=day, recorded_at=time.time(), curation_protected=True,
                        emotional_note=data.get("emotional_note", "").strip())
    topic = data.get("topic")
    if topic or category != "other":
        topics.assign(db, fact, topic or category, [])
        fact.timeline["topic"] = topics.for_fact(db, fact.id)[0]
    save_delta(db, [fact])
    return dict(status="applied", reason="", changed_ids=[fact.id])


def vector_rows(m, db):
    if not vectors._enabled(m):
        return [], [], digest("disabled")
    route = vectors._route(m)
    docs = vectors._documents(m, catalog_db=db)
    rows, stale = [], []
    dimension = None
    for key, blob in vectors._rows(db, route, docs):
        if not blob or dimension and len(blob) != dimension:
            stale.append(key)
            continue
        dimension = len(blob)
        rows.append(dict(kind=key[0], id=key[1], content=docs[key][1], dimension=dimension // 4))
    return rows, stale, digest(route, sorted(docs.items()), rows, sorted(stale))


def preview(m, session, db, allowed, action, key, data):
    from . import undo
    expected = data["expected_revision"]
    if action == "prune":
        _, stale, revision = vector_rows(m, db)
        expect(revision, expected)
        return dict(can_apply=bool(stale), conflicts=[], vectors_removed=len(stale),
                    changes=[dict(op=action, revision=revision, vectors_removed=len(stale))])
    if action == "undo_job":
        job = job_item(m, session, db, job_row(db, key))
        expect(job["revision"], expected)
        return undo.preview_job(db, key, allowed=allowed)
    if action == "undo":
        item = (next(merge_history(db, allowed, key), None) if key.startswith("tm_")
                else undo.preview(db, key, allowed=allowed))
        if item is None:
            raise Blocked("unknown_change")
        expect(item["revision"], expected)
        conflicts = [] if item["can_undo"] else [dict(id=key, reason=item["reason"])]
        return dict(can_apply=not conflicts, conflicts=conflicts, changes=[item])
    change = dict(id=key, op=action, revision=expected)
    if action == "merge":
        target = data["target_id"]
        entries, _ = catalog(db, allowed)
        if key not in entries or target not in entries:
            raise Blocked("not_found")
        if key == target:
            raise ValueError("Same topic")
        expect(entries[key]["revision"], expected)
        expect(entries[target]["revision"], data["target_revision"])
        change.update(target_id=target, target_revision=data["target_revision"])
    else:
        _fact_target(db, allowed, action, key, data)
    return dict(can_apply=True, conflicts=[], changes=[change])


def apply(db, allowed, action, key, data, *, owner_store=None):
    from . import undo
    result = dict(status="applied", reason="")
    if action == "merge":
        dst = data["target_id"]
        topics.merge(db, key, dst)
        revision = _merge_stamp(db, _merge_members(db, allowed), key, dst)
        cid = "tm_" + uuid4().hex
        db.execute("INSERT INTO v3_topic_merges VALUES(?,?,?,?,0)", (cid, key, dst, revision))
        result.update(change_id=cid, revision=revision)
        ids = [key, dst]
    elif action == "undo" and key.startswith("tm_"):
        src, dst = db.execute("SELECT src,dst FROM v3_topic_merges WHERE id=?", (key,)).fetchone()
        topics.undo_merge(db, src)
        db.execute("UPDATE v3_topic_merges SET undone=1 WHERE id=?", (key,))
        ids = [src, dst]
    elif action == "undo":
        ids = operations.undo(db, key, allowed=allowed)
    elif action == "undo_job":
        ids = undo.undo_job(db, key, allowed=allowed)
    else:
        ids = edit(db, allowed, action, key, data, owner_store=owner_store)
    if action == "merge" or key.startswith("tm_") and action == "undo":
        db.execute("UPDATE v3_fact_state SET revision=revision+1 WHERE singleton=1")
        db.execute("INSERT OR IGNORE INTO projection_changed VALUES(1)")
    return dict(result, changed_ids=ids)
