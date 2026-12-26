"""Owner chat history. Raw speech is shared across generations, projections are not."""
import json
import time
from uuid import uuid4
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from src.api import memory_v3 as center, sessions
from src.core.session import chat_context
from src.memory.engine import StaleEngine
from src.memory.fact_operations import _protected
from src.memory.long_term_store import _restore_fields
from src.memory.v3 import management as mg, operations, visibility
from src.memory.v3.store import load_facts, save_facts

router = APIRouter(prefix="/memory/{profile_id}/v3/history", tags=["memory"],
                   route_class=center.CenterRoute)


def _chat(request):
    session = request.state.session
    if session is None or chat_context(request.app, session) is None:
        raise StaleEngine("Inactive session")
    return session.conversation_store


def _revision(request, store):
    return mg.digest(request.state.key, chat_context(request.app, request.state.session),
                     store.source_revision, store.memory_tail_id(), store.context_since_ts,
                     request.state.manager.rolling_compaction_enabled())


@router.get("")
async def history(request: Request, q: str = Query("", max_length=500),
                  start: float | None = Query(None, allow_inf_nan=False),
                  end: float | None = Query(None, allow_inf_nan=False),
                  offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
                  snapshot: str = ""):
    if start is not None and end is not None and start >= end:
        raise ValueError("Empty interval")
    store = _chat(request)
    revision = _revision(request, store)
    token = mg.digest(revision, q, start, end, limit)
    if offset or snapshot:
        mg.expect(token, snapshot)
    where = " WHERE instr(lower(content),lower(?))>0"
    args = [q]
    if start is not None:
        where += " AND timestamp>=?"
        args.append(start)
    if end is not None:
        where += " AND timestamp<?"
        args.append(end)
    db = store._conn
    total = db.execute("SELECT count(*) FROM messages" + where, args).fetchone()[0]
    rows = db.execute("SELECT id,role,content,timestamp FROM messages" + where +
                      " ORDER BY timestamp DESC,id DESC LIMIT ? OFFSET ?", (*args, limit, offset))
    items = [dict(id=i, role=r, content=c, timestamp=t) for i, r, c, t in rows]
    rolling = request.state.manager.rolling.get() or {}
    summary = rolling.get("summary") if rolling.get("source_revision", 0) == store.source_revision else None
    mg.expect(_revision(request, store), revision)
    return dict(rolling_summary=summary or "", items=items, total=total, limit=limit, offset=offset, snapshot=token,
                has_history=bool(store.memory_tail_id()),
                revision=revision, context_since_ts=store.context_since_ts,
                compact=request.state.manager.rolling_compaction_enabled())


def _days(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    days = []
    if "v3_days" in tables:
        sql = "SELECT * FROM v3_days WHERE status='completed'"
        if "v3_day_drafts" in tables:
            sql += " AND date NOT IN (SELECT date FROM v3_day_drafts)"
        days = [(r["date"], mg.digest(dict(r))) for r in db.execute(sql + " ORDER BY date")]
    return days, tables


def _inventory(request, db, eligible):
    days, tables = _days(db)
    vectors = list(map(tuple, db.execute(
        "SELECT kind,id,hex(stamp) FROM v3_vectors ORDER BY kind,id"
    ))) if "v3_vectors" in tables else []
    store = _chat(request)
    revision = mg.digest("clear", _revision(request, store))
    return dict(clear=store.count_messages(), chat_revision=revision, days=len(days),
                facts=len(eligible), vectors=len(vectors),
                revision=mg.digest(request.state.stamp, days, vectors, sorted(eligible)))


def _eligible(manager):
    return {f.id for f in visibility.authorized(manager, active=True)
            if f.evidence and not _protected(f) and _restore_fields(f.snapshot(), f)}


def _delete_days(db):
    # Match diary.delete_day tombstones and legacy rollback exclusions.
    days, _ = _days(db)
    dates = {day for day, _ in days}
    db.executemany("""INSERT OR REPLACE INTO v3_days(date,status,updated,refs,parts)
                      VALUES(?,'deleted',?,'[]','[]')""", [(day, time.time()) for day in dates])
    state = json.loads(db.execute("SELECT state FROM v3_fact_state").fetchone()[0])
    cur = state.setdefault("curation", {})
    cur["excluded_diary_dates"] = sorted(set(cur.get("excluded_diary_dates", [])) | dates)
    db.execute("UPDATE v3_fact_state SET revision=revision+1,state=?", (json.dumps(state),))


@router.get("/cleanup")
async def cleanup(request: Request):
    m = request.state.manager
    eligible = _eligible(m)
    with m.facts._connection(write=False) as db:
        return _inventory(request, db, eligible)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["delete", "reset", "clear", "days", "facts", "vectors"]
    expected_revision: str = Field(min_length=64, max_length=64)
    message_id: int | None = Field(None, gt=0, le=2**63-1)


def _clean(request, body):
    m = request.state.manager
    eligible = _eligible(m)
    with m.facts.transaction() as db:
        inventory = _inventory(request, db, eligible)
        mg.expect(inventory["revision"], body.expected_revision)
        center._check_write(request)
        count = inventory[body.action]
        if not count:
            raise StaleEngine("No eligible records")
        if body.action == "vectors":
            db.execute("DELETE FROM v3_vectors")
        elif body.action == "days":
            _delete_days(db)
        else:
            facts = load_facts(db)
            for f in facts:
                if f.id in eligible:
                    operations._archive(f, "forgotten")
                    f.archive_revision = uuid4().hex
                    f.curation_protected = True
            save_facts(db, facts)
        center._check_write(request)
    return dict(affected=count)


async def _reset(request, store):
    state = request.state
    m = state.manager
    boundary, revision, stamp = store.memory_tail_id(), store.source_revision, time.time()
    if not boundary:
        raise StaleEngine("Empty chat")
    context = chat_context(request.app, state.session)
    enabled = m.rolling_compaction_enabled()
    steps = 0
    while True:
        center._check_write(request)
        if (_chat(request) is not store or chat_context(request.app, state.session) != context
                or store.source_revision != revision or enabled != m.rolling_compaction_enabled()):
            raise StaleEngine("Chat changed")
        if not enabled or m.rolling_covers(store, boundary):
            break
        if steps >= sessions._RESET_STEP_LIMIT:
            raise HTTPException(409, "compression_incomplete")
        try:
            advanced = await m.maybe_update_rolling_summary(
                store, {"display_name": state.session.display_name}, request.app,
                force_all=True, up_to_id=boundary, single_step=True)
        except Exception as exc:
            raise HTTPException(502, "compression_failed") from exc
        steps += 1
        if not advanced and not m.rolling_covers(store, boundary):
            raise HTTPException(409, "compression_incomplete")
    with m.facts._guard():
        store.reset_context(up_to_id=boundary, since_ts=stamp)
    sessions._queue_reset_memory(request.app, state.session, boundary)
    await sessions._invalidate_history(request, m._profile_id, ())
    return dict(compacted=enabled, steps=steps)


@router.post("")
async def change(request: Request, body: Change):
    if (body.action == "delete") != (body.message_id is not None):
        raise ValueError("Unexpected message ID")
    center._check_write(request)
    if body.action in ("days", "vectors", "facts"):
        return _clean(request, body)
    state = request.state
    store = _chat(request)

    def check_revision():
        revision = _revision(request, store)
        mg.expect(mg.digest("clear", revision) if body.action == "clear" else revision,
                  body.expected_revision)

    check_revision()
    if body.action == "reset":
        return await _reset(request, store)
    # Lock the version and acquire the chat writer before checking the destructive boundary.
    with state.manager.facts._guard(), store._conn:
        store._conn.execute("BEGIN IMMEDIATE")
        check_revision()
        if body.action == "clear":
            store.clear()
            removed = None
        else:
            if not store.delete_by_id(body.message_id):
                raise StaleEngine("Missing message")
            removed = {body.message_id}
    await sessions._invalidate_history(request, state.manager._profile_id, removed)
    await sessions._prune_proactive_message(state.session, store)
    if removed:
        await sessions.broadcast.push(state.session.id, {
            "type": "message_deleted", "message_id": body.message_id,
        })
    return dict(ok=True)
