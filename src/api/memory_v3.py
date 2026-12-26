"""Owner-only Memory V3 center. Engine activation and configuration live elsewhere."""
import asyncio
import hmac
import secrets
import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from src.api.agent import same_origin
from src.api.memory import _memory_registry, _session_for, get_or_create_manager
from src.memory.engine import StaleEngine
from src.memory.source_policy import SourcePolicy
from src.memory.v3 import diary, host, management as mg, queries, visibility
from src.memory.v3.api_guard import HEADER, admit_request, require_current
from src.memory.v3.operations import Blocked
from src.memory.v3 import classification, owner_facts, topics as topics_store
from src.memory.v3.store import load_facts


# Restarting invalidates confirmations. Committed receipts remain durable.
_SIGNING_KEY = secrets.token_bytes(32)


def _current(request):
    state = request.state
    m = state.manager
    pid = m._profile_id
    if (request.app.state.memory_managers.get(pid) is not m
            or _session_for(request.app, pid) is not state.session
            or require_current(_memory_registry(request, pid), state.key) != m.engine_version):
        raise StaleEngine("Manager changed")


def _authority(request):
    m = request.state.manager
    return mg.digest(request.state.key, request.state.policy.version(),
                     m._cfg.get("enabled"), m._cfg.get("group_chat_merge_into_history"),
                     m._cfg.get("reflection_history_enabled"))


class CenterRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def guarded(request: Request):
            pid = request.path_params["profile_id"]
            headers = request.headers
            keys = headers.getlist(HEADER)
            try:
                same_origin(request)
                if len(headers.getlist("origin")) > 1 or headers.get("sec-fetch-site") in ("same-site", "cross-site"):
                    raise HTTPException(403, "origin_denied")
                if len(keys) != 1:
                    raise StaleEngine("Missing version")
                with admit_request(request.app, pid):
                    version = require_current(_memory_registry(request, pid), keys[0])
                    if version.engine != "v3" or not version.profile_instance:
                        raise StaleEngine("Inactive engine")
                    # Nothing is loaded right after startup or a settings change, before the next chat.
                    m = (getattr(request.app.state, "memory_managers", {}).get(pid)
                         or get_or_create_manager(request, pid))
                    if m is None:
                        raise HTTPException(503, "manager_unavailable")
                    if (m.engine_version != version or m._profile_id != pid or m.facts.version != version
                            or m.engine_registry.root != m.facts.registry.root):
                        raise StaleEngine("Wrong manager")
                    state = request.state
                    state.manager, state.key = m, keys[0]
                    state.session = _session_for(request.app, pid)
                    state.policy = SourcePolicy(m._storage_root, version.profile_instance, profile_id=pid)
                    state.snapshot = state.policy.snapshot("single")
                    state.authority = _authority(request)
                    state.stamp = queries.read_stamp(m)
                    with state.snapshot.capture():
                        response = await handle(request)
                    _current(request)
                    if request.method == "GET" or request.url.path.endswith("/preview"):
                        _check_read(request)
                    response.headers[HEADER] = keys[0]
                    response.headers["Cache-Control"] = "no-store"
                    return response
            except Blocked as exc:
                reason = str(exc)
                code = 403 if reason == "source_denied" else 409
                if reason in ("unknown_change", "unknown_job", "not_found"):
                    code = 404
                raise HTTPException(code, reason) from exc
            except StaleEngine as exc:
                raise HTTPException(409, "refresh_memory") from exc
            except PermissionError as exc:
                raise HTTPException(403, "source_denied") from exc
            except (ValueError, RequestValidationError) as exc:
                raise HTTPException(422, "invalid_request") from exc
            except (sqlite3.Error, OSError) as exc:
                raise HTTPException(503, "memory_unavailable") from exc

        return guarded


def _check_read(request):
    state = request.state
    if (not state.snapshot.current() or state.authority != _authority(request)
            or state.stamp != queries.read_stamp(state.manager)):
        raise StaleEngine("Projection changed")


router = APIRouter(prefix="/memory/{profile_id}/v3", tags=["memory"], route_class=CenterRoute)


def _page(request, rows, offset, limit, snapshot, *filters):
    token = mg.digest(request.state.stamp, request.url.path, filters, rows)
    if offset or snapshot:
        mg.expect(token, snapshot)
    return dict(items=rows[offset:offset + limit], offset=offset, limit=limit, total=len(rows), snapshot=token)


def _organization(request, *, expected_prompt=None):
    from src.memory.v3 import organize, legacy_topics
    m, session = request.state.manager, request.state.session
    counts = organize.status(m)
    if counts.get("legacy_index_missing") and session:
        from src.api.trial import _vault
        from src.memory.recovery import RecoveryError
        try:
            _vault(request.app.state, create=False)
        except (RecoveryError, OSError):
            # The profile stays readable; unsigned baselines never authorize backfill.
            pass
    counts["can_backfill"] = bool(counts.get("legacy_index_missing") and session
                                  and legacy_topics.can_backfill(request.app, session, m))
    ready = counts["pending"] and session and host._enabled(m, session)
    request.state.organization_key = (organize.fingerprint(
        request.app, session, m, expected_prompt=expected_prompt) if ready else None)
    return counts


def _labels(m, visible):
    from src.memory.v3 import topics as topic_store
    labels = {}
    with m.facts._connection(write=False) as db:
        roots = topic_store._roots(db)
        names = dict(db.execute("SELECT id,name FROM topic"))
        members = [(fid, tid) for fid, tid in db.execute(
            "SELECT fact_id,topic_id FROM topic_member ORDER BY position") if fid in visible]
        available = {tid for _, tid in members}
        for fid, tid in members:
            root = roots[tid] if roots[tid] in available else tid
            labels.setdefault(fid, {})[root] = names[root]
        inherited = set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_legacy_topics'").fetchone():
            inherited = {name for fid, name in db.execute(
                "SELECT fact_id,label FROM v3_legacy_topics WHERE basis='category'")
                if fid in labels and name in labels[fid].values()}
    return labels, inherited


def _library_item(f, labels, readonly):
    item = mg.fact_item(f)
    item["topics"] = list(labels.get(f.id, {}).values())
    if f.id in readonly:
        item.update(read_only=True, state="archived" if f.archived else "expired",
                    reason=f.archive_reason or "expired", revision=None, related_ids=[])
    return item


def _library(request):
    from src.api.trial import _vault
    from src.memory.recovery import RecoveryError
    try:
        _vault(request.app.state, create=False)
    except (RecoveryError, OSError):
        # No verified origin, so only the normal authorized rows can be displayed.
        pass
    return owner_facts.library(request.app, request.state.session, request.state.manager)


@router.post("/recall/preview")
def recall_preview(request: Request, body: dict):
    """Preview chat facts without recording an exposure or sending a message."""
    from types import SimpleNamespace
    from src.memory.recall_service import fact_context
    from src.memory.v3 import cognition, host
    query = body.get("query")
    if not isinstance(query, str) or not query.strip():
        raise HTTPException(422, detail="Empty query")
    session, manager = request.state.session, request.state.manager
    if not manager._cfg.get("enabled"):
        return dict(text="", selected=[], tokens=0)
    ctx = SimpleNamespace(extras={"app": request.app}, user_msg=query, session=session,
                          store=session.conversation_store, n_history_turns=manager._cfg.get("context_turns", 2),
                          profile=cognition.effective(manager, host._profile(session)))
    text = fact_context(ctx, manager, manager._cfg.get("max_facts_in_prompt", 8))
    trace = ctx.extras["memory_trace"]
    if trace.get("invalidated"):
        raise StaleEngine("Projection changed")
    visible = {f.id:f.contextual_content() for f in ctx._memory_view.allowed}
    return dict(text=text, selected=[dict(item, text=visible[item["id"]]) for item in trace["chosen"]],
                tokens=trace["estimated_tokens"])


@router.get("/overview")
def overview(request: Request):
    m = request.state.manager
    allowed = visibility.authorized(m, history=True)
    counts = _organization(request)
    with m.facts._connection(write=False) as db:
        data = mg.overview(m, request.state.session, db, allowed, organization=counts,
                           fingerprint=request.state.organization_key)
    from src.memory.v3.organize import upgrade_config
    return dict(data, upgrade=upgrade_config(request.app, m),
                inventory=owner_facts.counts(*_library(request)))


@router.get("/topics")
def topics(request: Request, q: str = Query("", max_length=256), offset: int = Query(0, ge=0),
           limit: int = Query(20, ge=1, le=100), snapshot: str = ""):
    m = request.state.manager
    allowed = visibility.authorized(m, history=True)
    with m.facts._connection(write=False) as db:
        entries, members = mg.catalog(db, allowed)
    rows = [dict(t, count=len(members[t["id"]])) for t in entries.values() if any(q.strip().casefold() in x.casefold()
            for x in (t["name"], t["summary"], *t["aliases"]))]
    rows.sort(key=lambda t: (t["name"].casefold(), t["id"]))
    return _page(request, rows, offset, limit, snapshot, q)


@router.get("/topics/merges")
def merge_history(request: Request, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
                  snapshot: str = ""):
    m = request.state.manager
    allowed = visibility.authorized(m, history=True)
    with m.facts._connection(write=False) as db:
        rows = list(mg.merge_history(db, allowed))
    return _page(request, rows, offset, limit, snapshot)


@router.get("/topics/{topic_id}/timeline")
@router.get("/facts")
def facts(request: Request, q: str = Query("", max_length=256), offset: int = Query(0, ge=0),
          limit: int = Query(20, ge=1, le=100), snapshot: str = "",
          topic: str = "", category: str = "", date_from: str = "", date_to: str = "",
          min_weight: float | None = Query(None, allow_inf_nan=False),
          max_weight: float | None = Query(None, allow_inf_nan=False),
          emotional: bool | None = None, experience: bool | None = None,
          sort: Literal["date", "updated_at", "weight", "category", "emotional", "experience"] = "date",
          order: Literal["asc", "desc"] = "desc",
          state: Literal["all", "active", "consolidated", "archived", "expired", "pinned"] = "all"):
    m = request.state.manager
    if (any(day and not mg._is_iso_date(day) for day in (date_from, date_to))
            or date_to and date_from > date_to
            or min_weight is not None and max_weight is not None and min_weight > max_weight):
        raise ValueError("Invalid range")
    allowed, extra, restricted = _library(request)
    inventory = owner_facts.counts(allowed, extra, restricted)
    readonly = {f.id for f in extra}
    records = [*allowed, *extra]
    visible = {f.id for f in records}
    labels, inherited = _labels(m, visible)
    options = {k:v for row in labels.values() for k,v in row.items()}
    tid = request.path_params.get("topic_id")
    if tid and tid not in options:
        raise Blocked("not_found")

    def matches(f):
        group = labels.get(f.id, {})
        if tid and tid not in group:
            return False
        if topic == "unassigned":
            return not group
        return not topic or topic in group

    def status(f):
        if f.archived:
            return "archived"
        return "expired" if f.id in readonly else "active"

    def overlaps(f):
        start = f.occurred_from or f.event_date or f.occurred_to
        end = f.occurred_to or f.event_date or f.occurred_from
        return (not date_from or end and end >= date_from) and (not date_to or start and start <= date_to)

    scope = [f for f in records if matches(f)]
    selected = {f.id: f for f in scope if (not category or category == f.category)
                and overlaps(f)
                and (min_weight is None or f.weight >= min_weight)
                and (max_weight is None or f.weight <= max_weight)
                and (emotional is None or bool(f.emotional_note.strip()) == emotional)
                and (experience is None or (f.kind == "experience") == experience)
                and q.strip().casefold() in f.content.casefold()
                and (state == "all" or state == status(f) or state == "pinned" and f.pinned
                     or state == "consolidated" and f.archive_reason == state)}

    def sort_key(row):
        if sort == "date":
            return row["date"] or row["occurred_from"] or row["occurred_to"] or "", row["id"]
        if sort == "experience":
            return row["kind"] == "experience", row["id"]
        if sort == "emotional":
            return bool(row["emotional_note"].strip()), row["id"]
        return row[sort], row["id"]

    with m.facts._connection(write=False) as db:
        topic_revision = classification.revision(db)
    rows = [dict(_library_item(f, labels, readonly), topic_revision=topic_revision) for f in selected.values()]
    rows.sort(key=sort_key, reverse=order == "desc")
    # Do not expose restricted text, identifiers, or membership through filters.
    if (restricted and state in ("all", "archived") and not (tid or topic or category or date_from or date_to or q.strip())
            and all(v is None for v in (min_weight, max_weight, emotional, experience))):
        rows.extend(dict(state="archived", reason="source_denied", read_only=True, restricted=True)
                    for _ in range(restricted))
    page = _page(request, rows, offset, limit, snapshot, q, state, topic, category, date_from, date_to,
                 min_weight, max_weight, emotional, experience, sort, order)
    page.update(categories=sorted({f.category for f in scope}), revision=mg.digest(request.state.stamp),
                inventory=inventory, restricted=sum(bool(row.get("restricted")) for row in rows),
                topics=[dict(id=k, name=options[k], from_category=options[k] in inherited) for k in sorted(options,key=lambda k:options[k].casefold())])
    for item in page["items"]:
        item["sources"] = [] if item.get("read_only") else mg.sources(m, selected[item["id"]].evidence)
    return page


@router.get("/facts/{key}")
def fact_detail(key: str, request: Request):
    m = request.state.manager
    allowed, extra, _ = _library(request)
    rows = [*allowed, *extra]
    f = mg.find(rows, key)
    labels, _ = _labels(m, {r.id for r in rows})
    with m.facts._connection(write=False) as db:
        topic_revision = classification.revision(db)
    return _library_item(f, labels, {r.id for r in extra}) | {
        "topic_revision": topic_revision,
        "sources": [] if f in extra else mg.sources(m, f.evidence)}


@router.get("/vectors")
def vector_list(request: Request, q: str = Query("", max_length=256),
                kind: Literal["all", "fact", "topic", "summary"] = "all",
                sort: Literal["kind", "id", "content", "dimension"] = "kind",
                order: Literal["asc", "desc"] = "asc", offset: int = Query(0, ge=0),
                limit: int = Query(20, ge=1, le=100), snapshot: str = ""):
    m = request.state.manager
    with m.facts._connection(write=False) as db:
        rows, stale, revision = mg.vector_rows(m, db)
    rows = [r for r in rows if (kind == "all" or kind == r["kind"])
            and q.strip().casefold() in r["content"].casefold()]
    rows.sort(key=lambda r: (r[sort], r["kind"], r["id"]), reverse=order == "desc")
    page = _page(request, rows, offset, limit, snapshot, q, kind, sort, order, revision)
    return dict(page, revision=revision, obsolete=len(stale))


@router.get("/facts/{key}/versions")
def versions(key: str, request: Request, offset: int = Query(0, ge=0),
             limit: int = Query(20, ge=1, le=100), snapshot: str = ""):
    m = request.state.manager
    allowed = owner_facts.history(m)
    visible = mg.find(allowed, key)
    if not visible.evidence and not visible.is_manual:
        return _page(request, [], offset, limit, snapshot)
    with m.facts._connection(write=False) as db:
        f = mg.find(load_facts(db), key)
    mg.expect(visibility.revision(f), visibility.revision(visible))
    rows = [dict(index=i, content=v["content"], date=v["event_date"], sources=mg.sources(m, v["evidence"]))
            for i, v in mg.previous(f, allowed)]
    return _page(request, rows[::-1], offset, limit, snapshot)


@router.get("/days")
def days(request: Request, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
         snapshot: str = ""):
    m = request.state.manager
    if offset and not snapshot:
        raise StaleEngine("Missing day snapshot")
    if snapshot:
        page = diary.list_days(m, offset, limit, snapshot=snapshot)
    else:
        page = diary.list_days(m, offset, limit)
    page.update(offset=offset, limit=limit)
    page["items"] = [mg.day_item(m, row) for row in page["items"]]
    return page


@router.get("/days/{date}")
def day(date: str, request: Request):
    m = request.state.manager
    row = diary.get_day(m, date)
    return mg.day_item(m, row or dict(date=date, status="pending", summary="", diary=None))


@router.get("/jobs")
def jobs(request: Request, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
         snapshot: str = ""):
    m = request.state.manager
    with m.facts._connection(write=False) as db:
        rows = mg.jobs(db)
        page = _page(request, [mg.digest(dict(r)) for r in rows], offset, limit, snapshot)
        page["items"] = [mg.job_item(m, request.state.session, db, r) for r in rows[offset:offset + limit]]
        return page


@router.get("/jobs/{key}")
def job(key: str, request: Request):
    m = request.state.manager
    allowed = visibility.authorized(m, history=True)
    with m.facts._connection(write=False) as db:
        return mg.job_item(m, request.state.session, db, mg.job_row(db, key), detail=True, allowed=allowed)


@router.get("/advanced")
def advanced(request: Request):
    m = request.state.manager
    allowed = owner_facts.history(m)
    with m.facts._connection(write=False) as db:
        from src.memory.v3.organize import upgrade_config
        return dict(upgrade=upgrade_config(request.app, m), **mg.advanced(m, db, allowed))


@router.get("/recovery")
def recovery(request: Request, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
             snapshot: str = ""):
    m = request.state.manager
    allowed = owner_facts.history(m)
    with m.facts._connection(write=False) as db:
        rows = list(mg.recovery(load_facts(db), allowed))
    return _page(request, rows, offset, limit, snapshot)


_CONFIRM = {"merge", "restore", "recover", "undo", "undo_job", "archive", "unarchive", "delete", "prune"}
_PARAMS = {"correct": {"content": str}, "pin": {"pinned": bool}, "restore": {"index": int},
           "merge": {"target_id": str, "target_revision": str}}


def _validate(action, body, preview):
    fields = {"expected_revision": str, **_PARAMS.get(action, {})}
    if action == "resume" and "defer_remaining" in body:
        fields["defer_remaining"] = bool
    if action == "membership":
        fields["topic_revision"] = str
        if "primary" in body:
            fields["primary"] = str
        if "related" in body:
            fields["related"] = list
        if not ("primary" in body or "related" in body):
            raise ValueError("Missing topic change")
    if action == "create_fact":
        fields["content"] = str
        for name in ("category", "topic", "event_date", "kind", "emotional_note"):
            if name in body:
                fields[name] = str
        if "weight" in body:
            if type(body["weight"]) not in (int, float) or not 0 <= body["weight"] <= 1:
                raise ValueError("Invalid weight")
            fields["weight"] = type(body["weight"])
    if not preview:
        fields["request_id"] = str
        if action in _CONFIRM:
            fields["signature"] = str
    if action in ("organize", "repair") and "upgrade_config" in body:
        fields.update(upgrade_config=str, upgrade_scope=str)
        if action == "organize":
            fields["upgrade_prompt"] = str
    for key, kind in fields.items():
        value = body.get(key)
        if type(value) is not kind or kind is str and (not value.strip() or len(value) > (
                8000 if key == "content" else 256)):
            if key in ("expected_revision", "signature", "target_revision"):
                raise Blocked("stale_revision")
            raise ValueError("Invalid field")
    if body.keys() != fields.keys() or body.get("index", 0) < 0:
        raise ValueError("Unexpected parameters")


def _signed(request, db, action, key, body, allowed, preview):
    state = request.state
    data = {k: v for k, v in body.items() if k not in ("signature", "request_id")}
    plan = mg.preview(state.manager, state.session, db, allowed, action, key, data)
    if action == "merge":
        entries, members = mg.catalog(db, allowed)
        target = body["target_id"]
        primary_names = topics_store.primary_names(db, allowed)

        def side(tid):
            primary = sum(primary_names[fid] == entries[tid]["name"] for fid in members[tid])
            return dict(name=entries[tid]["name"], primary=primary, related=len(members[tid])-primary)
        plan["changes"][0].update(source=side(key), destination=side(target),
                                  duplicates=len(members[key] & members[target]))
    signature = None
    if plan["can_apply"]:
        fingerprint = mg.digest(state.authority, state.stamp, action, key, data, plan["changes"])
        signature = hmac.digest(_SIGNING_KEY, fingerprint.encode(), "sha256").hex()
    if preview:
        return dict(plan, signature=signature)
    if not signature:
        raise Blocked(plan["conflicts"][0]["reason"] if plan["conflicts"] else "stale_revision")
    if not hmac.compare_digest(signature.encode(), body["signature"].encode()):
        raise Blocked("stale_revision")
    if action == "prune":
        _, stale, revision = mg.vector_rows(state.manager, db)
        mg.expect(revision, data["expected_revision"])
        db.executemany("DELETE FROM v3_vectors WHERE kind=? AND id=?", stale)
        return dict(status="applied", reason="", changed_ids=[], vectors_removed=len(stale))


def _check_write(request):
    _current(request)
    if not request.state.manager._cfg.get("enabled"):
        raise Blocked("source_denied")
    _check_read(request)


def change(request: Request, body: dict):
    action = request.scope["route"].name
    preview = action.endswith("_preview")
    action = action.removesuffix("_preview")
    _validate(action, body, preview)
    state = request.state
    m = state.manager
    key = request.path_params.get("key", "")
    allowed = (owner_facts.history(m) if action in ("archive", "unarchive", "delete", "recover")
               else visibility.authorized(m, history=True))
    if preview:
        _check_write(request)
        with m.facts._connection(write=False) as db:
            return _signed(request, db, action, key, body, allowed, True)
    with m.facts.transaction() as db:
        _check_write(request)
        prior = mg.begin(db, body["request_id"], mg.digest(action, key, body), state.authority)
        if prior:
            return prior
        if action == "create_fact":
            mg.expect(mg.digest(state.stamp), body["expected_revision"])
            receipt = mg.create_fact(db, body)
        elif action == "prune":
            receipt = _signed(request, db, action, key, body, allowed, False)
        else:
            if action in _CONFIRM:
                _signed(request, db, action, key, body, allowed, False)
            receipt = mg.apply(db, allowed, action, key, body,
                               owner_store=m.facts if action in ("pin", "correct") else None)
        _check_write(request)
        result = mg.finish(db, body["request_id"], receipt)
        return result


for action, path in (
        ("create_fact", "/facts"), ("archive", "/facts/{key}/archive"),
        ("unarchive", "/facts/{key}/unarchive"), ("delete", "/facts/{key}/delete"),
        ("prune", "/vectors/prune"),
        ("correct", "/facts/{key}/correct"), ("pin", "/facts/{key}/pin"),
        ("restore", "/facts/{key}/restore"), ("recover", "/recovery/{key}/restore"),
        ("merge", "/topics/{key}/merge"), ("undo", "/changes/{key}/undo"),
        ("undo_job", "/jobs/{key}/undo")):
    router.add_api_route(path, change, methods=["POST"], name=action)
    if action in _CONFIRM:
        router.add_api_route(path + "/preview", change, methods=["POST"], name=action + "_preview")


def _claim(request, body, action, key):
    from src.memory.v3 import organize
    state = request.state
    m = state.manager
    counts = None
    if action in ("manual", "organize", "backfill"):
        counts = _organization(request, expected_prompt=body.get("upgrade_prompt"))
    allowed = owner_facts.history(m) if action == "repair" else visibility.authorized(m, history=True)
    with m.facts.transaction() as db:
        _check_write(request)
        prior = mg.begin(db, body["request_id"], mg.digest(action, key, body), state.authority)
        if prior:
            return prior
        if "upgrade_prompt" in body and not state.organization_key:
            raise Blocked("stale_revision")
        if action == "resume":
            target = mg.job_item(m, state.session, db, mg.job_row(db, key))
            enabled = target["can_defer"] if body.get("defer_remaining") else target["can_resume"]
        elif action in ("manual", "organize", "backfill"):
            target = mg.overview(m, state.session, db, allowed, organization=counts,
                                 fingerprint=state.organization_key)
            enabled = target["can_manual"] if action != "backfill" else counts["can_backfill"]
        else:
            target = mg.advanced(m, db, allowed)
            enabled = target["can_repair"]
        if "upgrade_config" in body:
            from src.memory.v3.vectors import upgrade_scope
            if (organize.upgrade_config(request.app, m)["config"] != body["upgrade_config"]
                    or upgrade_scope(m, db=db) != body["upgrade_scope"]):
                raise Blocked("stale_revision")
        mg.expect(target["revision"], body["expected_revision"])
        if not enabled:
            raise Blocked("job_not_ready")
        _check_write(request)


@router.post("/manual", name="manual")
@router.post("/organize", name="organize")
@router.post("/backfill", name="backfill")
@router.post("/jobs/{key}/resume", name="resume")
@router.post("/advanced/repair", name="repair")
async def dispatch(request: Request, body: dict):
    action = request.scope["route"].name
    key = request.path_params.get("key")
    _validate(action, body, False)
    state = request.state
    m = state.manager
    # Persist before dispatch. An unknown outcome must never be sent again.
    prior = await asyncio.to_thread(_claim, request, body, action, key)
    if prior:
        if prior["status"] == "conflict":
            raise Blocked("stale_revision")
        return prior
    _check_write(request)
    if action == "backfill":
        from src.memory.v3 import legacy_topics
        result = await asyncio.to_thread(legacy_topics.backfill, request.app, state.session, m)
        status = "completed" if result.get("total") else "conflict"
    elif action == "organize":
        from src.memory.v3 import organize
        result = await organize.process(request.app, state.session, m,
                                        expected_fingerprint=state.organization_key,
                                        expected_scope=body.get("upgrade_scope"))
        status = result["status"]
        _current(request)
        if ("upgrade_config" not in body and status in ("completed", "paused_budget") and result.get("requests", 0)
                and m._cfg.get("vector_enabled")):
            if m._cfg.get("embedding",{}).get("provider") == "local":
                sync = await m.reconcile_v3_index()
                result["vector_status"] = sync["status"]
            else:
                result["vector_status"] = "remote_pending"
    elif action == "repair":
        options = {"expected_scope": body["upgrade_scope"]} if "upgrade_scope" in body else {}
        result = await m.repair_v3_index(allow_remote=True, **options)
        status = "completed" if result["status"] == "ready" else result["status"]
    else:
        options = {"defer_revision": body["expected_revision"]} if body.get("defer_remaining") else {}
        result = await host.process(request.app, state.session, reason="manual", expected_job=key, **options)
        status = result["status"]
    _current(request)
    receipt = dict(status=status, reason=result.get("reason", ""), job_id=key or result.get("job_id"))
    receipt["requests"] = result.get("requests", 0)
    if action == "organize":
        if result.get("upgrade_scope"):
            receipt["upgrade_scope"] = result["upgrade_scope"]
        receipt.update(sent=result.get("sent"), can_resume=result.get("can_resume"),
                       usage=host.budget_snapshot(m, result["job_id"]) if result.get("job_id") else None,
                       organization={k:result[k] for k in ("total","covered","pending","topics")},
                       requests=result["requests"], vector_status=result.get("vector_status"))
    with m.facts.transaction() as db:
        mg.finish(db, body["request_id"], receipt)
    if status == "conflict":
        raise Blocked("stale_revision")
    return receipt


@router.get("/classification")
def classification_plan(request: Request):
    state = request.state
    _check_write(request)
    return classification.Draft(request.app, state.session, state.manager).describe()


@router.post("/classification/{action}")
async def classify(action: Literal["generate", "apply", "cancel", "undo"], request: Request, body: dict):
    _validate("classification", body, False)
    state = request.state
    m = state.manager
    _check_write(request)
    draft = classification.Draft(request.app, state.session, m)
    with m.facts.transaction() as db:
        prior = mg.begin(db, body["request_id"], mg.digest("classification", action, body), state.authority)
        if prior:
            return prior
        mg.expect(draft.key, body["expected_revision"])
        draft.check(db)
        if action == "undo":
            receipt = classification.undo(db, draft.facts, draft.authority)
        elif action == "cancel":
            classification.cancel(db)
            receipt = dict(status="applied")
        elif draft.stale:
            raise Blocked("stale_revision")
        elif action == "apply":
            if draft.todo or not draft.choices:
                raise Blocked("stale_revision")
            receipt = classification.assign(db, draft.facts, draft.choices, authority=draft.authority)
            classification.cancel(db)
        elif not draft.todo:
            raise Blocked("stale_revision")
        _check_write(request)
        if action != "generate":
            return mg.finish(db, body["request_id"], receipt)
    from src.memory.v3 import organize
    receipt = await organize.process(request.app, state.session, m, draft=draft)
    _check_write(request)
    receipt["usage"] = host.budget_snapshot(m, receipt["job_id"])
    with m.facts.transaction() as db:
        return mg.finish(db, body["request_id"], receipt)


@router.post("/facts/{key}/membership")
def membership(key: str, request: Request, body: dict):
    state = request.state
    m = state.manager
    _validate("membership", body, False)
    _check_write(request)
    facts = {f.id: f for f in visibility.authorized(m, active=True)}
    if key not in facts:
        raise Blocked("source_denied")
    with m.facts.transaction() as db:
        prior = mg.begin(db, body["request_id"], mg.digest("membership", key, body), state.authority)
        if prior:
            return prior
        mg.expect(visibility.revision(facts[key]), body["expected_revision"])
        mg.expect(classification.revision(db), body["topic_revision"])
        old = topics_store.for_fact(db, key)
        labels = [body.get("primary", old[0] if old else "")] + body.get("related", old[1:])
        result = classification.assign(db, facts, {key: labels}, manual=True,
                                       authority=state.stamp[:1] + state.stamp[2:])
        _check_write(request)
        return mg.finish(db, body["request_id"], result)
