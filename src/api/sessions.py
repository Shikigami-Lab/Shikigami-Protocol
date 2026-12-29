import hashlib
import json
import logging
import os
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from src.core.broadcast import broadcast
from src.core.session import chat_context, expire_chat_context
from src.utils.debug_logger import log_session_switch, log_session_create, log_backup, log_error

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/sessions")
async def list_sessions(request: Request):
    sm = request.app.state.session_manager
    current = sm.get_current()
    current_id = current.id if current else None
    from src.config.profile_loader import ProfileLoader
    loader = ProfileLoader()
    sessions_data = []
    for s in sm.list_sessions():
        avatar = ""
        try:
            card = loader.load(s.profile_id)
            avatar = card.get("avatar", "")
        except Exception:
            pass
        sessions_data.append({
            "id": s.id,
            "profile_id": s.profile_id,
            "display_name": s.display_name,
            "is_current": s.id == current_id,
            "avatar": avatar,
            "last_proactive_message": s.get_proactive_notice() if hasattr(s, "get_proactive_notice") else None,
        })
    return {"sessions": sessions_data, "current_id": current_id}


@router.get("/sessions/current")
async def get_current_session(request: Request):
    """轻量接口：仅返回服务端当前会话 id，用于多端一致性检测。"""
    sm = request.app.state.session_manager
    current = sm.get_current()
    return {"current_id": current.id if current else None}


class SwitchRequest(BaseModel):
    session_id: str


@router.post("/sessions/switch")
async def switch_session(request: Request, body: SwitchRequest):
    sm = request.app.state.session_manager
    current = sm.get_current()
    from_id = current.id if current else ""
    try:
        # 切换前清零旧 session 的 reflection urgency
        # 防止切回来时因旧状态立刻触发 ASE
        if current and hasattr(current, "reflection_state") and current.reflection_state:
            current.reflection_state["urgency"] = 0.0
            current.save_runtime_state()

        session = sm.switch(body.session_id)
        log_session_switch(
            from_id=from_id,
            to_id=session.id,
            to_name=session.display_name,
        )
        return {"ok": True, "session_id": session.id, "display_name": session.display_name}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


async def _prune_proactive_message(session, store):
    notice = getattr(session, "last_proactive_message", None)
    if notice is None or store.get_memory_source_message(notice["message_id"]) is not None:
        return
    session.last_proactive_message = None
    session.save_runtime_state()
    await broadcast.push_all({"type": "proactive_message", "session_id": session.id, "removed": True, **notice})


_RESET_STEP_LIMIT = 12


def _queue_reset_memory(app, session, boundary):
    from src.memory.v3.host import schedule
    try:
        schedule(app, session, "reset", boundary=boundary)
    except Exception:
        # The persisted chat remains available to the ordinary scheduler.
        logger.warning("Could not seal memory at reset")


async def _invalidate_history(request, profile_id, removed):
    expire_chat_context(request.app, profile_id)
    runtime = getattr(request.app.state, "agent_runtime", None)
    if runtime:
        if removed is None:
            await runtime.invalidate(profile_id)
        else:
            await runtime.invalidate(profile_id, removed=removed)


async def _reset_with_progress(request, session, mgr, profile, boundary, revision, reset_ts, context=None):
    """One click, one fixed boundary. Only completed steps consume the resume cursor."""
    def frame(**payload):
        return json.dumps(payload, ensure_ascii=False) + "\n"

    if context is None:
        context = chat_context(request.app, session)
    if context is None or chat_context(request.app, session) != context:
        yield frame(ok=False, reason="compression_changed")
        return
    store = session.conversation_store
    try:
        total = store.rolling_remaining(mgr.rolling_data_for(store) or {}, boundary)
        steps = 0
        while True:
            if chat_context(request.app, session) != context or store.source_revision != revision:
                yield frame(ok=False, reason="compression_changed")
                return
            data = mgr.rolling_data_for(store) or {}
            remaining = store.rolling_remaining(data, boundary)
            yield frame(processed=max(0, total - remaining), total=total, steps=steps,
                        limit=_RESET_STEP_LIMIT, merging=bool(data.get("merge_pending") and not remaining))
            if chat_context(request.app, session) != context or store.source_revision != revision:
                yield frame(ok=False, reason="compression_changed")
                return
            if mgr.rolling_covers(store, boundary):
                break
            if steps >= _RESET_STEP_LIMIT:
                yield frame(ok=False, reason="compression_budget")
                return
            advanced = await mgr.maybe_update_rolling_summary(
                store, profile, request.app, force_all=True, up_to_id=boundary, single_step=True)
            if chat_context(request.app, session) != context:
                yield frame(ok=False, reason="compression_changed")
                return
            if not advanced and not mgr.rolling_covers(store, boundary):
                reason = "compression_changed" if store.source_revision != revision else "compression_failed"
                yield frame(ok=False, reason=reason)
                return
            steps += 1
        store.reset_context(up_to_id=boundary, since_ts=reset_ts)
        _queue_reset_memory(request.app, session, boundary)
    except Exception:
        logger.exception("[sessions] Streaming context reset failed")
        yield frame(ok=False, reason="compression_failed")
        return
    await _invalidate_history(request, session.profile_id, ())
    yield frame(ok=True, compacted=bool(steps))


@router.delete("/sessions/{session_id}/history")
async def clear_session_history(
    session_id: str,
    request: Request,
    type: Optional[str] = Query(None),
):
    """Clear the conversation history for a profile-session.

    type=None (default) — wipe everything.
    type=recent         — reset the captured prompt prefix, retaining raw history.
    """
    sm = request.app.state.session_manager
    session = sm.get_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    profile_id = getattr(session, "profile_id", session_id)
    context = chat_context(request.app, session, session_id=session_id)
    if context is None:
        raise HTTPException(409, "Profile is being deleted")
    store = session.conversation_store
    if type == "recent":
        # Capture before yielding: later speech remains visible and pending.
        boundary = store.memory_tail_id()
        reset_ts = time.time()
        revision = store.source_revision
        compacted = False
        profile = None
        try:
            from src.config.profile_loader import load_profile_card
            profile = load_profile_card(session.profile_id)
        except Exception:
            profile = None
        mgr = None
        try:
            from src.api.memory import get_or_create_manager
            mgr = get_or_create_manager(request, session.profile_id)
        except Exception as e:
            # Unknown configuration must not turn compression failure into data hiding.
            logger.warning("[sessions] Cannot prepare context reset: %s", e)
            return JSONResponse(status_code=503, content={"ok": False, "compacted": False,
                "reason": "memory_manager_unavailable", "detail": "Could not prepare reset. Context was kept."})
        if mgr and mgr.rolling_compaction_enabled():
            if "application/x-ndjson" in getattr(request, "headers", {}).get("accept", ""):
                return StreamingResponse(
                    _reset_with_progress(request, session, mgr, profile or {}, boundary, revision, reset_ts, context),
                    media_type="application/x-ndjson",
                    headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
                )
            try:
                compacted = await mgr.maybe_update_rolling_summary(
                    store, profile or {}, request.app, force_all=True, up_to_id=boundary)
                if (chat_context(request.app, session) != context or store.source_revision != revision
                        or not mgr.rolling_covers(store, boundary)):
                    return JSONResponse(status_code=409, content={"ok": False, "compacted": False,
                        "reason": "compression_incomplete",
                        "detail": "Compression is incomplete. Context was kept; retry to continue."})
            except Exception as e:
                logger.warning("[sessions] Context reset compression failed: %s", e)
                return JSONResponse(status_code=502, content={"ok": False, "compacted": False,
                    "reason": "compression_failed", "detail": "Compression failed. Context was kept."})
        store.reset_context(up_to_id=boundary, since_ts=reset_ts)
        _queue_reset_memory(request.app, session, boundary)
        await _invalidate_history(request, profile_id, ())
        # Shared group stores have their own reset action; changing them here
        # would also reset the prompt context of unrelated group members.
    else:
        store.clear()
        await _invalidate_history(request, profile_id, None)
        await _prune_proactive_message(session, store)
    return {"ok": True, "compacted": compacted if type == "recent" else False}


@router.delete("/sessions/{session_id}/messages/from/{msg_idx}")
async def delete_messages_from(session_id: str, msg_idx: int, request: Request, expected_id: int | None = None):
    """Delete all messages from msg_idx (inclusive) to the end."""
    sm = request.app.state.session_manager
    session = sm.get_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    store = session.conversation_store
    if expected_id is not None and store.message_ids_at(msg_idx) != [expected_id]:
        raise HTTPException(status_code=409, detail="Conversation changed")
    removed = set()
    if not store.delete_from_index(msg_idx, removed_ids=removed):
        raise HTTPException(status_code=409, detail="Conversation changed")
    if removed:
        await _invalidate_history(request, session.profile_id, removed)
        await _prune_proactive_message(session, store)
    return {"ok": True}


@router.delete("/sessions/{session_id}/messages/by-id/{msg_id}")
async def delete_message_by_id(session_id: str, msg_id: int, request: Request):
    """Delete a single message by its SQLite row id (used by memory panel chat history)."""
    sm = request.app.state.session_manager
    session = sm.get_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    store = session.conversation_store
    if hasattr(store, "delete_by_id") and store.delete_by_id(msg_id):
        await _invalidate_history(request, session.profile_id, {msg_id})
        await _prune_proactive_message(session, store)
        await broadcast.push(session_id, {
            "type": "message_deleted",
            "message_id": msg_id,
        })
        return {"ok": True}
    raise HTTPException(status_code=404, detail="Message not found")


@router.delete("/sessions/{session_id}/messages/{msg_idx}")
async def delete_message(session_id: str, msg_idx: int, request: Request):
    """Delete a single message by its position index (0-based, consistent with delete_messages_from)."""
    sm = request.app.state.session_manager
    session = sm.get_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    store = session.conversation_store
    removed = set()
    if store.delete_at_index(msg_idx, removed_ids=removed):
        await _invalidate_history(request, session.profile_id, removed)
        await _prune_proactive_message(session, store)
    return {"ok": True}


@router.post("/sessions/{session_id}/backup")
async def backup_session_memory(session_id: str, request: Request):
    """Create a timestamped backup of all memory files in the session's profile directory."""
    sm = request.app.state.session_manager
    session = sm.get_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = os.path.join("backups", session_id, ts)
    copied = []
    errors = []

    # A reader can keep committed messages in the WAL. Copy the database
    # through SQLite, without depending on a checkpoint or closing the chat.
    def _copy(src, dst):
        if Path(src).name != "chat_records.db" or Path(src).parent != Path(session.storage_root):
            return shutil.copy2(src, dst)
        with closing(sqlite3.connect(Path(src).resolve().as_uri() + "?mode=ro", uri=True)) as live:
            with closing(sqlite3.connect(dst)) as backup:
                live.backup(backup)
                backup.execute("PRAGMA journal_mode=DELETE")
        return dst

    def _ignore(dir_path, names):
        return {n for n in names if n.endswith((".db-wal", ".db-shm"))}

    try:
        shutil.copytree(
            session.storage_root,
            backup_dir,
            copy_function=_copy,
            ignore=_ignore,
            ignore_dangling_symlinks=True,
        )
        # Collect top-level file/dir names for the response
        for entry in os.scandir(backup_dir):
            copied.append(entry.name + ("/" if entry.is_dir() else ""))
    except Exception as e:
        err_msg = str(e)
        errors.append(err_msg)
        log_error("backup/copytree", err_msg, {"session_id": session_id})

    log_backup(session_id, backup_dir, copied, error="; ".join(errors))
    if errors and not copied:
        raise HTTPException(status_code=500, detail=f"备份失败: {'; '.join(errors)}")
    return {"ok": True, "path": backup_dir, "files": copied, "warnings": errors}


class SetSilenceBody(BaseModel):
    seconds_ago: float = 43200.0  # default 12h


@router.post("/sessions/{session_id}/debug/set_silence")
async def debug_set_silence(session_id: str, body: SetSilenceBody, request: Request):
    """Ablation test helper — backdates last_user_message_time in memory.

    Sets session.last_user_message_time (and app.state.last_user_message_time if the
    session is current) to time.time() - seconds_ago, so the reflection/ASE engines
    see the configured silence duration without waiting in real time.
    """
    sm = request.app.state.session_manager
    session = sm.get_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    backdated = time.time() - body.seconds_ago
    session.last_user_message_time = backdated

    current = sm.get_current()
    if current and current.id == session_id:
        request.app.state.last_user_message_time = backdated

    logger.info(
        "[debug/set_silence] %s last_user_message_time backdated %.0fs ago",
        session_id, body.seconds_ago,
    )
    return {"ok": True, "session_id": session_id, "seconds_ago": body.seconds_ago, "backdated_to": backdated}


class PromptBuildBody(BaseModel):
    """Dry-run the same prompt assembly as /chat (does not append messages to history)."""

    message: str = "【消融探针】请用一两句话描述你此刻的状态。"
    include_preview: bool = True
    preview_chars: int = 600


def _prompt_markers(system_text: str) -> Dict[str, bool]:
    """Heuristic flags for engine-driven blocks inside merged system message."""
    s = system_text or ""
    return {
        "emotion_state": ("当前情绪状态" in s) or ("Current emotional state" in s),
        "affinity_state": ("好感" in s) or ("Affinity" in s and "relationship" in s.lower()),
        "energy_state": ("能量" in s and "状态" in s) or ("Energy" in s and "level" in s.lower()),
        "reflection_state": ("自省" in s and "内心" in s) or ("reflection" in s.lower() and "thought" in s.lower()),
        "long_term_facts": "【长期认知与记忆】" in s or "long-term" in s.lower(),
        "mid_term_memory": ("日摘要" in s) or ("mid-term" in s.lower()),
    }


@router.post("/sessions/{session_id}/debug/prompt_build")
async def debug_prompt_build(session_id: str, request: Request, body: PromptBuildBody):
    """Stress-test / ablation: return segment timings + merged system stats without calling LLM.

    Does not mutate conversation store. Uses the same build_messages path as /chat.
    """
    from src.config.effective_config import get_effective_max_history_turns
    from src.prompt.pipeline import build_messages, get_last_build_timings

    sm = request.app.state.session_manager
    session = sm.get_by_id(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    config = request.app.state.config
    preset = config.get_active_llm_preset()
    store = session.conversation_store

    from src.api.memory import get_or_create_manager as _ensure_mem_mgr

    _ensure_mem_mgr(request, session.profile_id)

    n_turns = get_effective_max_history_turns(request.app, session.profile_id)
    out_extras: Dict[str, Any] = {}
    messages = build_messages(
        session,
        body.message.strip() or "…",
        store,
        n_history_turns=n_turns,
        preset=preset,
        app=request.app,
        out_extras=out_extras,
    )

    timings = get_last_build_timings()
    seg_ms: Dict[str, float] = timings.get("segments") or {}
    segment_ids_fired: List[str] = sorted(seg_ms.keys())

    sys_content = ""
    for m in messages:
        if m.get("role") == "system":
            sys_content = m.get("content") or ""
            break

    sha256 = hashlib.sha256(sys_content.encode("utf-8")).hexdigest()
    n = max(100, min(body.preview_chars, 8000))
    preview: Dict[str, str] = {}
    if body.include_preview and sys_content:
        preview["head"] = sys_content[:n]
        if len(sys_content) > n:
            preview["tail"] = sys_content[-min(n, 400) :]

    return {
        "ok": True,
        "session_id": session_id,
        "profile_id": session.profile_id,
        "user_message": body.message,
        "segment_ids_fired": segment_ids_fired,
        "segments_ms": seg_ms,
        "system_length": len(sys_content),
        "system_sha256": sha256,
        "markers": _prompt_markers(sys_content),
        "profile_load_ms": timings.get("profile_load_ms"),
        "assemble_ms": timings.get("assemble_ms"),
        "total_build_ms": timings.get("total_build_ms"),
        "preview": preview,
    }
