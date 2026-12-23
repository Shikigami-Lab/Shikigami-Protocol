"""Owner-only V3 maintenance, sharing the memory center's generation barrier."""
import json

from fastapi import APIRouter, Query, Request

from .memory_v3 import CenterRoute, _check_write, _page
from src.memory.v3 import batch_review as review, management as mg, visibility
from src.memory.v3.operations import Blocked

router = APIRouter(prefix="/memory/{profile_id}/v3/maintenance", tags=["memory"], route_class=CenterRoute)


def _validate(body, apply=False):
    fields = {"request_id", "expected_revision"}
    if apply:
        fields.add("review_id")
    if any(not isinstance(body.get(k), str) or not body[k].strip() or len(body[k]) > 256 for k in fields):
        raise Blocked("stale_revision")
    if apply or "fact_ids" in body:
        fields.add("fact_ids")
        ids = body.get("fact_ids")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
                or any(not isinstance(k, str) or not k for k in ids) or len(set(ids)) != len(ids)):
            raise ValueError("invalid selection")
    if body.keys() != fields:
        raise ValueError("unexpected fields")


@router.get("/old")
def old(request: Request, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
        snapshot: str = ""):
    info, facts, pending, _ = review.snapshot(request.app, request.state.manager)
    unseen = {f.id for f in pending}
    rows = [dict(id=f.id, content=f.content, revision=visibility.revision(f), reviewed=f.id not in unseen)
            for f in facts]
    return {**info, **_page(request, rows, offset, limit, snapshot, info)}


@router.post("/review")
async def preview(request: Request, body: dict):
    _validate(body)
    _check_write(request)
    result = await review.run(request.app, request.state.session, request.state.manager, body=body)
    _check_write(request)
    return result


@router.post("/apply")
def apply(request: Request, body: dict):
    _validate(body, True)
    state = request.state
    m = state.manager
    info, facts, _, _ = review.snapshot(request.app, m)
    with m.facts.transaction() as db:
        _check_write(request)
        prior = mg.begin(db, body["request_id"], mg.digest("review", body), state.authority)
        if prior:
            return prior
        row = review.get(db, body["review_id"])
        mg.expect(row["status"], "preview")
        mg.expect(row["revision"], body["expected_revision"])
        mg.expect(info["revision"], row["revision"])
        result = review.commit(db, row["id"], json.loads(row["decisions"]), body["fact_ids"], facts)
        _check_write(request)
        return mg.finish(db, body["request_id"], result)


@router.get("/history")
def history(request: Request, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
            snapshot: str = ""):
    with request.state.manager.facts._connection(write=False) as db:
        rows = [review.summary(row) for row in db.execute("SELECT * FROM batch_reviews ORDER BY rowid DESC")]
    return _page(request, rows, offset, limit, snapshot)


@router.get("/history/{key}")
def detail(request: Request, key: str):
    m = request.state.manager
    from src.memory.v3 import topics
    projection = visibility.authorized(m, history=True)
    visible = {f.id: f for f in projection}
    with m.facts._connection(write=False) as db:
        row = review.get(db, key)
        series = {}
        topics._catalog(db, projection, series=series)
        summaries = [dict(id=did, topic=series[did]["topic"], content=series[did]["content"])
                     for did, in db.execute(
                         "SELECT c.result_id FROM v3_changes c JOIN v3_undo u ON c.operation_id=u.change_id "
                         "WHERE u.job_id=? AND u.undone IS NULL AND c.action='consolidate'", (key,))
                     if did in series]
    if not projection.recheck():
        raise Blocked("stale_revision")
    items = []
    for item in json.loads(row["decisions"]):
        f = visible.get(item["id"])
        if f and visibility.revision(f) == item["revision"]:
            items.append(dict(item, content=f.content, reason=""))
    return dict(review.summary(row), items=items, summaries=summaries)
