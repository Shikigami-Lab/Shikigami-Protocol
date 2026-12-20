"""待办事项 REST API — /sessions/{session_id}/todos

GET    /sessions/{sid}/todos           — 列出所有待办
POST   /sessions/{sid}/todos           — 新增待办
PATCH  /sessions/{sid}/todos/{id}      — 更新（done/content）
DELETE /sessions/{sid}/todos/{id}      — 删除
DELETE /sessions/{sid}/todos           — 清空已完成

数据层统一走 TodoStore（支持 priority / due_date）。
"""
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.api.agent import same_origin
from src.tools.todo.reminders import (cancel_todo_reminder, cancel_todo_reminders,
                                      sync_todo_reminder)
from src.tools.todo.store import TodoStore
from src.utils.debug_logger import log_tool_todo

logger = logging.getLogger(__name__)
router = APIRouter()


def _get_session(request: Request, session_id: str):
    if (not session_id.strip() or session_id in (".", "..") or len(session_id) > 256
            or any(c in session_id for c in ("/", "\\", ":"))
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in session_id)):
        raise HTTPException(status_code=400, detail="Invalid session identity")
    sm = request.app.state.session_manager
    session = sm.get_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


# ── 端点 ─────────────────────────────────────────────────────────────────────

@router.get("/sessions/{session_id}/todos")
async def list_todos(session_id: str, request: Request):
    session = _get_session(request, session_id)
    store = TodoStore(session.storage_root)
    items = store.get_all()
    evidence = {}
    runtime = getattr(request.app.state, "agent_runtime", None)
    if runtime and any(t.owner == "ai" and t.evidence_path for t in items):
        from src.agent.action_evidence import for_plan
        import asyncio
        evidence = await asyncio.to_thread(for_plan, runtime, session.profile_id,
                                           [t for t in items if t.owner == "ai" and t.evidence_path][:80])
    managed = set()
    if runtime and hasattr(runtime, "projects") and any(t.owner == "ai" for t in items):
        managed = {p["todo_id"] for p in runtime.projects.list(session.profile_id)}
    return {"todos": [{**t.to_dict(), **({"file_state": evidence[t.id]["file_state"]}
                       if "file_state" in evidence.get(t.id, {}) else {})} for t in items if t.id not in managed]}


class TodoCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    content: str = Field(max_length=2000)
    priority: int = 3
    due_date: Optional[float] = Field(default=None, gt=0)
    owner: Literal["user", "ai"] = "user"


@router.post("/sessions/{session_id}/todos", status_code=201, dependencies=[Depends(same_origin)])
async def create_todo(session_id: str, body: TodoCreate, request: Request):
    session = _get_session(request, session_id)
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="content cannot be empty")
    store = TodoStore(session.storage_root)
    item = store.add(content, due_date=body.due_date, priority=body.priority, owner=body.owner)
    sync_todo_reminder(getattr(request.app.state, "agent_runtime", None), session, item)
    log_tool_todo("create", session_id=session_id, todo_id=item.id,
                  content=content, priority=body.priority)
    return item.to_dict()


class TodoPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    done: Optional[bool] = None
    content: Optional[str] = Field(default=None, max_length=2000)
    due_date: Optional[float] = Field(default=None, gt=0)


@router.patch("/sessions/{session_id}/todos/{todo_id}", dependencies=[Depends(same_origin)])
async def update_todo(session_id: str, todo_id: str, body: TodoPatch, request: Request):
    session = _get_session(request, session_id)
    if body.content is not None and not body.content.strip():
        raise HTTPException(status_code=400, detail="content cannot be empty")
    store = TodoStore(session.storage_root)
    item = store.update(todo_id, done=body.done, content=body.content, due_date=body.due_date,
                        change_due_date="due_date" in body.model_fields_set)
    if item is None:
        raise HTTPException(status_code=404, detail="Todo not found")
    sync_todo_reminder(getattr(request.app.state, "agent_runtime", None), session, item)
    log_tool_todo("update", session_id=session_id, todo_id=todo_id,
                  content=item.content, done=item.done)
    return {"ok": True, "todo": item.to_dict()}


@router.delete("/sessions/{session_id}/todos/{todo_id}", dependencies=[Depends(same_origin)])
async def delete_todo(session_id: str, todo_id: str, request: Request):
    session = _get_session(request, session_id)
    store = TodoStore(session.storage_root)
    item = store.delete_by_id(todo_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Todo not found")
    cancel_todo_reminder(getattr(request.app.state, "agent_runtime", None), session_id, todo_id)
    log_tool_todo("delete", session_id=session_id, todo_id=todo_id,
                  content=item.content)
    return {"ok": True}


@router.delete("/sessions/{session_id}/todos", dependencies=[Depends(same_origin)])
async def clear_done_todos(session_id: str, request: Request, owner: Literal["user", "ai"] = "user"):
    """清空已完成的待办。"""
    session = _get_session(request, session_id)
    store = TodoStore(session.storage_root)
    removed_items = [item for item in store.get_all() if item.done and item.owner == owner]
    removed = store.clear_done(owner=owner)
    cancel_todo_reminders(getattr(request.app.state, "agent_runtime", None), session_id, removed_items)
    log_tool_todo("clear_done", session_id=session_id, removed_count=removed)
    return {"ok": True, "removed": removed}
