"""
groups.py — 群组 CRUD 与群聊历史 API（方案 B）

GET  /groups               — 群组列表
POST /groups               — 创建群组
GET  /groups/{group_id}    — 群组详情
GET  /groups/{group_id}/history — 群聊历史（与 session history 同 schema，带 sender）
POST /groups/{group_id}/chat — 群聊发言（用户一条消息，多 AI 按随机顺序依次回复，SSE 流）
DELETE /groups/{group_id}  — 删除群组
"""
import asyncio
import json
import logging
import random
import time
import traceback
from contextlib import nullcontext
from dataclasses import asdict
from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from src.config.effective_config import get_effective_max_history_turns
from src.config.profile_loader import ProfileLoader
from src.core.broadcast import broadcast
from src.core.session import chat_context
from src.llm.registry import get_provider, preset_config_missing
from src.llm.time_labels import without_time_labels
from src.memory.merged_history import source_reader
from src.memory.source_policy import SourcePolicy
from src.prompt.pipeline import build_messages
from src.utils.debug_logger import (
    log_chat_request,
    log_llm_call,
    log_llm_response,
    log_error,
    log_debug,
)

logger = logging.getLogger(__name__)
router = APIRouter()
_profile_loader = ProfileLoader()


class CreateGroupBody(BaseModel):
    display_name: str = "未命名群组"
    participants: List[dict] = []
    user_name: str = ""
    orchestrator: str = "random"
    max_replies_per_turn: int = 0  # 0 = 不限制，每轮最多 N 条 AI 回复（步骤6）


class GroupChatRequest(BaseModel):
    message: str
    client_id: str = ""
    request_id: str = Field(default="", max_length=128)
    replay_only: bool = False
    regenerate_turn_id: str = Field(default="", max_length=32)


class UpdateGroupBody(BaseModel):
    display_name: str = ""
    participants: Optional[List[dict]] = None
    max_replies_per_turn: int = -1  # -1 表示不修改，0 = 不限制
    orchestrator: Optional[str] = None  # None 不修改，random | fixed
    system_hint: Optional[str] = None  # 群专用 system 规则，None 不修改


def _get_group_manager(request: Request):
    mgr = getattr(request.app.state, "group_manager", None)
    if mgr is None:
        raise HTTPException(status_code=503, detail="Group manager not initialized")
    return mgr


@router.get("/groups")
async def list_groups(request: Request):
    """返回所有群组列表（含 group_id、display_name、participants、orchestrator、created_at）。"""
    mgr = _get_group_manager(request)
    groups = mgr.list_groups()
    return {"groups": groups}


@router.post("/groups")
async def create_group(request: Request, body: CreateGroupBody):
    """
    创建群组。
    participants: [{ "profile_id", "type": "ai", "name" }]
    """
    mgr = _get_group_manager(request)
    display_name = (body.display_name or "").strip() or "未命名群组"
    participants = list(body.participants) if body.participants else []
    user_name = (body.user_name or "").strip() or None
    orchestrator = (body.orchestrator or "random").strip() or "random"
    cfg = mgr.create_group(
        display_name=display_name,
        participants=participants,
        user_name=user_name,
        orchestrator=orchestrator,
        max_replies_per_turn=getattr(body, "max_replies_per_turn", 0) or 0,
    )
    return cfg


@router.get("/groups/{group_id}")
async def get_group(request: Request, group_id: str):
    """返回单个群组配置。"""
    mgr = _get_group_manager(request)
    cfg = mgr.get_group(group_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    return cfg


@router.get("/groups/{group_id}/history")
async def get_group_history(
    request: Request,
    group_id: str,
    limit: int = Query(200, ge=0, description="Max messages to return (0 = all)"),
    offset: int = Query(0, ge=0, description="Skip this many from newest (for pagination)"),
):
    """返回群聊历史，与 GET /sessions/{id}/history 同 schema（含 sender）。offset=0 表示最新一页。"""
    mgr = _get_group_manager(request)
    if mgr.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    store = mgr.get_conversation_store(group_id)
    if store is None:
        raise HTTPException(status_code=404, detail=f"Group store '{group_id}' not available")
    total = store.count_all()
    subset = store.get_page_with_id(limit, offset)
    return {"group_id": group_id, "total": total, "messages": subset}


@router.delete("/groups/{group_id}/messages/from/{msg_idx}")
async def delete_group_messages_from(
    request: Request, group_id: str, msg_idx: int
):
    """删除群聊中从 msg_idx（含）起的所有消息（与单聊 DELETE /sessions/.../messages/from 一致）。"""
    mgr = _get_group_manager(request)
    if mgr.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    store = mgr.get_conversation_store(group_id)
    if store is None:
        raise HTTPException(status_code=404, detail=f"Group store '{group_id}' not available")
    mgr.source_policy.revoke_group(group_id, store.message_ids_at(msg_idx, through_end=True))
    store.delete_from_index(msg_idx)
    mgr.source_policy.resume_cleanup(f"group:{group_id}")
    return {"ok": True}


@router.delete("/groups/{group_id}/messages/{msg_idx}")
async def delete_group_message(
    request: Request, group_id: str, msg_idx: int
):
    """删除群聊中第 msg_idx 条消息（与单聊 DELETE /sessions/.../messages/{idx} 一致）。"""
    mgr = _get_group_manager(request)
    if mgr.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    store = mgr.get_conversation_store(group_id)
    if store is None:
        raise HTTPException(status_code=404, detail=f"Group store '{group_id}' not available")
    mgr.source_policy.revoke_group(group_id, store.message_ids_at(msg_idx))
    store.delete_at_index(msg_idx)
    mgr.source_policy.resume_cleanup(f"group:{group_id}")
    return {"ok": True}


@router.delete("/groups/{group_id}/messages/by-id/{msg_id}")
async def delete_group_message_by_id(
    request: Request,
    group_id: str,
    msg_id: int,
):
    """Delete one group-chat message by its stable SQLite row id."""
    mgr = _get_group_manager(request)
    if mgr.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    store = mgr.get_conversation_store(group_id)
    if store is None:
        raise HTTPException(status_code=404, detail=f"Group store '{group_id}' not available")
    if not store.contains_message(msg_id):
        raise HTTPException(status_code=404, detail="Message not found")
    mgr.source_policy.revoke_group(group_id, [msg_id])
    if not store.delete_by_id(msg_id):
        raise HTTPException(status_code=404, detail="Message not found")
    mgr.source_policy.resume_cleanup(f"group:{group_id}")
    await broadcast.push(f"group:{group_id}", {
        "type": "message_deleted",
        "message_id": msg_id,
    })
    return {"ok": True}


@router.delete("/groups/{group_id}/messages/clear")
async def clear_group_messages(request: Request, group_id: str):
    """清空本群全部聊天记录，群组保留。"""
    mgr = _get_group_manager(request)
    if mgr.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    store = mgr.get_conversation_store(group_id)
    if store is None:
        raise HTTPException(status_code=404, detail=f"Group store '{group_id}' not available")
    mgr.source_policy.revoke_group(group_id, store.message_ids_at(0, through_end=True))
    store.save_all([])
    mgr.source_policy.resume_cleanup(f"group:{group_id}")
    return {"ok": True, "group_id": group_id}


@router.get("/groups/{group_id}/messages/search")
async def search_group_messages(
    request: Request,
    group_id: str,
    q: str = Query("", description="搜索关键词"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """搜索群内消息（LIKE），返回含 id, role, content, timestamp, sender。"""
    mgr = _get_group_manager(request)
    if mgr.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    store = mgr.get_conversation_store(group_id)
    if store is None:
        raise HTTPException(status_code=404, detail=f"Group store '{group_id}' not available")
    items = store.search_messages(q=q, limit=limit, offset=offset)
    return {"group_id": group_id, "q": q, "items": items}


@router.get("/groups/{group_id}/history/export")
async def export_group_history(
    request: Request,
    group_id: str,
    format: str = Query("json", description="json | txt | md"),
):
    """导出群聊记录。format: json 返回 JSON 数组，txt/md 返回纯文本。"""
    mgr = _get_group_manager(request)
    if mgr.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    store = mgr.get_conversation_store(group_id)
    if store is None:
        raise HTTPException(status_code=404, detail=f"Group store '{group_id}' not available")
    all_msgs = store.get_all()
    messages = [asdict(m) for m in all_msgs]
    fmt = (format or "json").strip().lower()
    if fmt == "json":
        from fastapi.responses import JSONResponse
        return JSONResponse(content={"group_id": group_id, "messages": messages})
    if fmt in ("txt", "md"):
        from fastapi.responses import PlainTextResponse
        from datetime import datetime
        lines = []
        for m in messages:
            ts = m.get("timestamp") or 0
            dt = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
            sender = (m.get("sender") or "").strip() or (m.get("role") == "user" and "用户" or "助手")
            content = (m.get("content") or "").replace("\r\n", "\n")
            lines.append(f"[{dt}] {sender}: {content}")
        body = "\n\n".join(lines)
        return PlainTextResponse(content=body, media_type="text/plain; charset=utf-8")
    raise HTTPException(status_code=400, detail="format must be json, txt, or md")


def _participant_display_name(participant: dict) -> str:
    """Participant display name: participant['name'] or profile card display_name."""
    name = (participant.get("name") or "").strip()
    if name:
        return name
    pid = participant.get("profile_id") or ""
    if not pid:
        return "AI"
    try:
        card = _profile_loader.load(pid)
        return (card.get("display_name") or pid).strip()
    except Exception:
        return pid


@router.post("/groups/{group_id}/chat")
async def group_chat(group_id: str, request: Request, body: GroupChatRequest):
    """
    群聊发言：用户发一条消息，参与群内的 AI 按随机顺序依次回复。
    历史写入该群 store，每条带 sender；SSE 流式返回，每条 AI 回复结束时带 sender。
    前端可订阅 GET /events/messages?session_id=group:{group_id} 接收广播。
    """
    mgr = _get_group_manager(request)
    cfg = mgr.get_group(group_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    store = mgr.get_conversation_store(group_id)
    if store is None:
        raise HTTPException(status_code=404, detail=f"Group store '{group_id}' not available")

    participants = list(cfg.get("participants") or [])
    participants = [p for p in participants if isinstance(p, dict) and p.get("profile_id") and not p.get("muted")]
    if not participants:
        raise HTTPException(status_code=400, detail="Group has no active AI participants (all may be muted)")

    config = getattr(request.app.state, "config", None)
    user_name = (cfg.get("user_name") or "").strip() or (
        getattr(config, "user_name", "用户") if config else "用户"
    )
    preset = config.get_active_llm_preset() if config else {}
    missing = preset_config_missing(preset or {})
    if missing:
        raise HTTPException(
            status_code=503,
            detail=f"LLM not configured. Set {' and '.join(missing)} in config.",
        )

    from src.api.chat import _accept_turn, _replay_turn, _TurnResponse, _CONTEXT_CHANGED
    from src.memory.v3.turns import TurnConflict, TurnLedger

    channel = f"group:{group_id}"
    sm = getattr(request.app.state, "session_manager", None)
    # Keep the admitted sessions alive, including on-demand group members.
    # Resolving a name again after a yield could select a recreated profile.
    durable = hasattr(store, "_db_path")
    members = {}
    for participant in participants:
        pid = participant["profile_id"]
        if pid in members:
            continue
        member = sm.get_by_id(pid)
        context = chat_context(request.app, member, session_id=pid) if member else None
        if context is None:
            raise HTTPException(409, "Group member changed")
        ledger = TurnLedger(member.conversation_store) if durable else None
        policy = SourcePolicy.for_session(member)
        members[pid] = (member, context, ledger, policy, policy.snapshot(channel) if policy else None)

    turn = None
    if durable:
        audience = {ledger.instance for _, _, ledger, _, _ in members.values()}
        turn = _accept_turn(TurnLedger(store), channel, audience, body)
        if turn.replay:
            return _replay_turn(turn)
    elif body.request_id or body.replay_only or body.regenerate_turn_id:
        raise HTTPException(503, "Group store does not support turn receipts")
    identity = turn.identity if turn else {}
    outcome = "failed"

    validated = {}
    def valid_member(profile_id, *, check_store=True):
        member, context, ledger, policy, version = members[profile_id]
        if chat_context(request.app, member, session_id=profile_id) != context:
            return False
        stamp = mgr.config_stamp(group_id) if hasattr(mgr, "config_stamp") else None
        stamps = (stamp, policy.stream_stamp() if policy else None)
        if not check_store and stamp and validated.get(profile_id) == stamps:
            return True
        if version and not version.current():
            return False
        if check_store and ledger:
            try:
                # The ledger verifies the original DB identity without creating a new one.
                with ledger.transaction(write=False):
                    pass
            except TurnConflict:
                return False
        latest = mgr.get_group(group_id)
        allowed = any(isinstance(p, dict) and p.get("profile_id") == profile_id and not p.get("muted")
                      for p in (latest or {}).get("participants") or ())
        if allowed:
            validated[profile_id] = stamps
        return allowed

    def cancel_turn():
        nonlocal outcome
        outcome = "cancelled"
        if turn:
            turn.finish(outcome)
        return _CONTEXT_CHANGED

    async def generate():
        nonlocal outcome
        if not all(valid_member(pid) for pid in members):
            yield cancel_turn()
            return
        user_message_id = turn.user_id if turn else None
        if user_message_id is None:
            # 用户消息写入群 store 并广播
            now = time.time()
            user_message_id = store.append("user", body.message, sender=user_name, turn=turn)
            await broadcast.push(channel, {
                "type": "new_message",
                "message_id": user_message_id,
                "role": "user",
                "content": body.message,
                "timestamp": now,
                "client_id": body.client_id,
                **identity,
                "sender": user_name,
            })

            # 群聊写入：每个参与人格的 last_user_message_time、cadence（与计划一致）
            if not all(valid_member(pid) for pid in members):
                yield cancel_turn()
                return
            setattr(request.app.state, "last_user_message_time", now)
            cadence_tracker = getattr(request.app.state, "cadence_tracker", None)
            for profile_id, (session, *_) in members.items():
                session.last_user_message_time = now
                session.save_runtime_state()
                if cadence_tracker:
                    cadence_tracker.record(profile_id, now)

        # N = 本轮 AI 对话条数。按轮询交替（ABAB…）；orchestrator=fixed 不 shuffle，random 随机首序
        order = list(participants)
        if (cfg.get("orchestrator") or "random") == "random":
            random.shuffle(order)
        all_names = [_participant_display_name(p) for p in participants]
        system_hint = (cfg.get("system_hint") or "").strip()
        max_replies = int(cfg.get("max_replies_per_turn") or 0)
        reply_count = max_replies if max_replies > 0 else len(order)  # 0 = 每人一条
        reply_sequence = [order[i % len(order)] for i in range(reply_count)]
        yield f"data: {json.dumps(dict(identity, message_id=user_message_id, message_role='user'))}\n\n"
        failed = False
        prev_sender: Optional[str] = None
        prev_content: Optional[str] = None
        for participant in reply_sequence:
            profile_id = participant.get("profile_id") or ""
            if not valid_member(profile_id):
                yield cancel_turn()
                return
            display_name = _participant_display_name(participant)
            session, _, _, policy, source_version = members[profile_id]
            current = (policy.filter_content(channel, user_message_id, body.message, purpose="current")
                       if policy else body.message)
            if current is None:
                yield cancel_turn()
                return
            reader = source_reader(session, store, channel, "automatic")
            n_turns = get_effective_max_history_turns(request.app, profile_id)
            extra_system = f"当前群聊参与者：{', '.join(all_names)}。你是 {display_name}，请以 {display_name} 的身份回复。"
            extra_system += '\n[Tool availability]\nNo tools are enabled in group chat. Do not claim to have executed operations.'
            if system_hint:
                extra_system = system_hint + "\n\n" + extra_system
            last_override = None
            if prev_sender is not None and prev_content is not None:
                previous = (policy.filter_content(channel, assistant_message_id, prev_content, purpose="current")
                            if policy else prev_content)
                if previous:
                    last_override = {"role": "user", "content": f"[{prev_sender}]: {previous}"}
            current_group_gname = (cfg.get("display_name") or group_id or "").strip() or group_id
            with source_version.capture() if source_version else nullcontext():
                messages = build_messages(
                    session,
                    current,
                    reader,
                    n_history_turns=n_turns,
                    preset=preset,
                    app=request.app,
                    group_reply_as_sender=display_name,
                    group_user_name=user_name,
                    extra_system=extra_system,
                    last_message_override=last_override,
                    current_group_id=group_id,
                    current_group_gname=current_group_gname,
                )
            llm = get_provider(preset)
            log_chat_request(
                session_id=group_id,
                session_name=f"group:{group_id}",
                user_message=current,
            )
            gen_kwargs = {
                k: preset.get(k)
                for k in ("temperature", "top_p", "presence_penalty", "frequency_penalty")
                if preset.get(k) is not None
            }
            log_llm_call(
                messages=messages,
                model=preset.get("model", ""),
                gen_kwargs=gen_kwargs,
                session_id=group_id,
            )
            full_response = ""
            try:
                # 先发 sender，前端在收到第一个 token 前就能显示「正在说话的 AI」头像
                yield f"data: {json.dumps({'sender': display_name})}\n\n"
                try:
                    from src.usage.context import attributed_stream
                    if not valid_member(profile_id):
                        yield cancel_turn()
                        return
                    stream = attributed_stream(llm.stream_chat(messages), profile_id, "group")
                    async for token in without_time_labels(stream, current):
                        if not valid_member(profile_id, check_store=False):
                            yield cancel_turn()
                            return
                        if token.startswith("[LLM Error:"):
                            # Never show or store a provider error as the end of a reply.
                            full_response = token
                            break
                        full_response += token
                        yield f"data: {json.dumps({'token': token, 'done': False, 'sender': display_name})}\n\n"
                except Exception as e:
                    failed = True
                    logger.error("[group_chat] LLM error for %s: %s", display_name, e)
                    log_error("group_chat/generate", str(e), {"group_id": group_id, "reply_as": display_name}, traceback_str=traceback.format_exc())
                    yield f"data: {json.dumps({'error': str(e), 'done': True, 'sender': display_name})}\n\n"
                    continue
                if not valid_member(profile_id):
                    yield cancel_turn()
                    return
                full_response = full_response.replace("**", "").strip()
                # 空或 LLM 错误串：真实错误写入 app.log + debug.log，不存为正常回复，前端显示固定提示
                is_error_or_empty = not full_response or full_response.startswith("[LLM Error:")
                if is_error_or_empty:
                    reason = "llm_error" if full_response and full_response.startswith("[LLM Error:") else "empty"
                    actual_error = (full_response or "(empty)").strip() or "empty response"
                    log_debug(
                        "chat_llm_empty_or_error",
                        source="group_chat",
                        group_id=group_id,
                        reply_as=display_name,
                        model=preset.get("model", ""),
                        reason=reason,
                        full_response=full_response or "(empty)",
                    )
                    log_error(
                        "group_chat/generate",
                        actual_error,
                        {"group_id": group_id, "reply_as": display_name, "response_preview": (full_response or "(empty)")[:500], "reason": reason},
                    )
                    failed = True
                    assistant_message_id = store.append("assistant", "", sender=display_name,
                                                        turn=turn, speaker=profile_id, generation_status="failed")
                    log_llm_response(session_id=group_id, response=full_response or "(empty)", model=preset.get("model", ""))
                    await broadcast.push(channel, {
                        "type": "new_message",
                        "message_id": assistant_message_id,
                        "role": "assistant",
                        "content": "回复生成失败，请重试。",
                        "turn_id": identity.get("turn_id"),
                        "timestamp": time.time(),
                        "client_id": body.client_id,
                        "sender": display_name,
                    })
                    yield f"data: {json.dumps({'token': '', 'done': True, 'error': 'empty or error response', 'sender': display_name, 'message_id': assistant_message_id, 'message_role': 'assistant'})}\n\n"
                    prev_sender = display_name
                    prev_content = ""
                else:
                    assistant_message_id = store.append("assistant", full_response, sender=display_name,
                                                        turn=turn, speaker=profile_id)
                    log_llm_response(session_id=group_id, response=full_response, model=preset.get("model", ""))
                    await broadcast.push(channel, {
                        "type": "new_message",
                        "message_id": assistant_message_id,
                        "role": "assistant",
                        "content": full_response,
                        "turn_id": identity.get("turn_id"),
                        "timestamp": time.time(),
                        "client_id": body.client_id,
                        "sender": display_name,
                    })
                # 该 AI 回复后的好感度与情绪（仅当前人格）；仅成功回复时执行
                if not is_error_or_empty:
                    if not valid_member(profile_id):
                        yield cancel_turn()
                        return
                    affinity_engine = getattr(request.app.state, "affinity_engine", None)
                    if affinity_engine:
                        affinity_engine.increment_interaction(session)
                        from src.config.effective_config import get_effective_engine_config
                        freq = get_effective_engine_config(request.app, profile_id, "affinity").get("llm_adjust_frequency", 5)
                        recent_turns = reader.get_recent(freq)
                        asyncio.create_task(_fire_task(
                            lambda: affinity_engine.maybe_llm_adjust(session, recent_turns, request.app),
                            "group_affinity_adjust",
                        ))
                    emotion_engine = getattr(request.app.state, "emotion_engine", None)
                    if emotion_engine:
                        from src.config.effective_config import get_effective_engine_config
                        energy_cfg = get_effective_engine_config(request.app, profile_id, "energy")
                        cost = energy_cfg.get("message_cost", 2.0)
                        try:
                            cost = max(0.0, min(50.0, float(cost)))
                        except (TypeError, ValueError):
                            cost = 2.0
                        if energy_cfg.get("enabled", True) is not False:
                            emotion_engine.apply_message_cost(session, cost=cost)
                        recent_ai = reader.get_recent_ai_messages(3)
                        asyncio.create_task(_fire_task(
                            lambda: emotion_engine.maybe_classify(session, recent_ai, request.app),
                            "group_emotion_classify",
                        ))
                    # 群聊也触发记忆提取：该人格的 fact/向量写入（recent_turns 来自本群 store）
                    try:
                        from src.api.chat import _fire_memory_tasks
                        _fire_memory_tasks(session, store, request.app, group_id=group_id, user_message_id=user_message_id)
                    except Exception as mem_err:
                        logger.warning("[group_chat] _fire_memory_tasks 失败: %s", mem_err)
                    prev_sender = display_name
                    prev_content = full_response
                    yield f"data: {json.dumps({'token': '', 'done': True, 'sender': display_name, 'message_id': assistant_message_id, 'message_role': 'assistant'})}\n\n"
            except (GeneratorExit, asyncio.CancelledError):
                logger.info("[group_chat] 流被客户端中断，停止后续回复")
                raise
            except (ConnectionError, BrokenPipeError, OSError) as e:
                failed = True
                logger.info("[group_chat] 连接已关闭，停止后续回复: %s", e)
                break
            except Exception as e:
                failed = True
                logger.warning("[group_chat] generate 异常（可能为客户端断开）: %s", e)
                break
        # 全部回复结束
        outcome = "failed" if failed else "completed"
        if turn:
            turn.finish(outcome)
        try:
            yield f"data: {json.dumps({'token': '', 'done': True})}\n\n"
        except (GeneratorExit, asyncio.CancelledError, ConnectionError, BrokenPipeError, OSError):
            pass

    async def tracked():
        from contextlib import aclosing
        try:
            async with aclosing(generate()) as stream:
                async for frame in stream:
                    yield frame
        except (GeneratorExit, asyncio.CancelledError):
            if turn:
                turn.finish("cancelled")
            raise
        finally:
            if turn:
                turn.finish(outcome)

    return _TurnResponse(
        tracked(), turn,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


async def _fire_task(fn, name: str = "task", retries: int = 1, retry_delay: float = 5.0) -> None:
    """Fire-and-forget with retry (group chat affinity/emotion). fn() may return a coroutine."""
    for attempt in range(1 + retries):
        try:
            result = fn()
            if asyncio.iscoroutine(result):
                await result
            return
        except Exception as e:
            if attempt < retries:
                logger.warning("[group_chat] %s attempt %d failed: %s", name, attempt + 1, e)
                await asyncio.sleep(retry_delay)
            else:
                logger.error("[group_chat] %s failed: %s", name, e, exc_info=True)
                log_error("group_chat/fire_task", str(e), {"task": name}, traceback_str=traceback.format_exc())


@router.patch("/groups/{group_id}")
async def update_group(request: Request, group_id: str, body: UpdateGroupBody):
    """更新群组：改名、更新参与者（邀请/剔除）。"""
    mgr = _get_group_manager(request)
    if mgr.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    updates = {}
    if body.display_name is not None and (body.display_name or "").strip():
        updates["display_name"] = (body.display_name or "").strip()
    if body.participants is not None:
        if any(not isinstance(p.get("profile_id"), str) or not p["profile_id"].strip()
               for p in body.participants):
            raise HTTPException(status_code=422, detail="Invalid group participant")
        updates["participants"] = body.participants
    if getattr(body, "max_replies_per_turn", -1) >= 0:
        updates["max_replies_per_turn"] = max(0, int(body.max_replies_per_turn))
    if getattr(body, "orchestrator", None) is not None:
        updates["orchestrator"] = (body.orchestrator or "random").strip() or "random"
    if getattr(body, "system_hint", None) is not None:
        updates["system_hint"] = (body.system_hint or "").strip()
    if not updates:
        return mgr.get_group(group_id)
    cfg = mgr.update_group(group_id, updates)
    if cfg is None:
        raise HTTPException(status_code=500, detail="Failed to update group")
    return cfg


@router.delete("/groups/{group_id}")
async def delete_group(request: Request, group_id: str):
    """删除群组及其历史。"""
    mgr = _get_group_manager(request)
    if mgr.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    ok = mgr.delete_group(group_id)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to delete group")
    return {"ok": True, "group_id": group_id}
