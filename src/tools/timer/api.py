"""计时器 REST API — GET/POST/DELETE /timers

GET  /timers[?session_id=...]               — 列出所有活跃计时器（含剩余秒数）
POST /timers               — 启动新计时器
DELETE /timers/{timer_id}  — 停止/取消指定计时器
"""
import logging
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from src.api.agent import same_origin

logger = logging.getLogger(__name__)
router = APIRouter()


def _manager(request: Request):
    same_origin(request)
    return request.app.state.agent_runtime.timers


@router.get("/timers")
async def get_timers(request: Request, session_id: str = ""):
    """Return active countdowns and the requested session's dated reminders."""
    now = time.time()
    result = []
    for t in _manager(request).list_timers():
        if t["session_id"] and t["session_id"] != session_id:
            continue
        remaining = max(0.0, t["end_timestamp"] - now)
        result.append({
            "id":             t["id"],
            "label":          t["label"],
            "seconds":        t["seconds"],
            "started_at":     t["started_at"],
            "end_timestamp":  float(t["end_timestamp"]),
            "remaining":      int(remaining),
            "running":        t.get("running", True),
            "session_id":     t.get("session_id", ""),
        })
    if session_id:
        result.extend(request.app.state.agent_runtime.reminders.list_for(session_id))
    return {"timers": result}


class TimerCreateRequest(BaseModel):
    seconds: int
    label: str = "计时器"
    session_id: str = ""  # 当前会话（人格 id 或 group:xxx），到期时只推给该 session 的订阅者


@router.post("/timers")
async def create_timer(body: TimerCreateRequest, request: Request):
    if body.seconds <= 0:
        raise HTTPException(status_code=400, detail="seconds must be > 0")
    try:
        timer_id = _manager(request).start_timer(body.seconds, body.label, body.session_id or "")
    except OverflowError as exc:
        raise HTTPException(status_code=400, detail="Timer duration out of range") from exc
    return {"ok": True, "timer_id": timer_id}


@router.delete("/timers/{timer_id}")
async def cancel_timer_endpoint(timer_id: str, request: Request, session_id: str = ""):
    manager = _manager(request)
    info = manager.stop_timer(timer_id, session_id)
    if info is None:
        info = manager.store.cancel(session_id, timer_id)
    if info is None:
        raise HTTPException(status_code=404, detail="Timer not found")
    return {"ok": True}
