"""Timer expire handler — 计时器到期时在后端直接触发 system_trigger。

流程：
  TimerManager._run_timer 到期
    → expire callback（后台线程）
    → asyncio.run_coroutine_threadsafe(_on_expire, loop)
    → build_messages + LLM + broadcast（完全在服务端，不依赖客户端在线）

前端只需响应 timer_expired SSE 事件刷新面板和显示 toast，不再调用 system_trigger。
"""
import asyncio
import logging

from src.core.broadcast import broadcast

logger = logging.getLogger(__name__)


async def _on_expire(app, timer_info: dict):
    """Generate and persist the owning role's reply after a timer comes due."""
    import time
    label = timer_info.get("label", "计时器")
    session_id = (timer_info.get("session_id") or "").strip()
    timer_id = timer_info.get("id", "")

    from src.utils.debug_logger import log_debug, log_error
    log_debug("timer_expire_backend_trigger", timer_id=timer_id, label=label, session_id=session_id)

    sm = app.state.session_manager
    config = app.state.config

    session = sm.get_by_id(session_id) if session_id else None
    if session is None and not session_id:
        session = sm.get_current()
    if session is None:
        logger.warning("[timer_expire] session 不存在，跳过 system_trigger session=%s label=%s", session_id, label)
        return

    # A linked reminder may have become stale if cancellation and expiry raced.
    todo_id = timer_info.get("todo_id")
    if todo_id:
        from src.tools.todo.store import TodoStore
        item = TodoStore(session.storage_root).get_by_id(todo_id)
        if item is None or item.owner != "user" or item.done:
            logger.info("[timer_expire] linked todo is no longer pending id=%s", todo_id)
            return

    # Record the observation once for its original persona, even when the
    # existing reminder cannot run (e.g. no model configured). No extra LLM.
    runtime = getattr(app.state, "agent_runtime", None)
    if runtime is not None:
        try:
            runtime.record_timer_expiry(timer_info, session.profile_id)
        except Exception as exc:
            logger.warning("[timer_expire] result recording failed id=%s: %s", timer_id, exc)

    preset = config.get_active_llm_preset()
    from src.llm.registry import preset_config_missing
    if preset_config_missing(preset):
        logger.warning("[timer_expire] LLM 未配置，跳过 label=%s", label)
        return

    from src.prompt.pipeline import build_messages
    from src.config.effective_config import get_effective_max_history_turns
    from src.llm.registry import get_provider
    from src.llm.time_labels import without_time_labels

    store = session.conversation_store
    n_turns = get_effective_max_history_turns(app, session.profile_id)

    messages = build_messages(
        session, "", store,
        n_history_turns=n_turns,
        preset=preset, app=app,
    )
    if messages and messages[-1].get("role") == "user" and not messages[-1].get("content", "").strip():
        messages.pop()

    if todo_id:
        trigger_msg = f"⏰ 用户待办「{label}」已到截止时间。请自然地提醒用户，不要声称它已经完成。"
    elif timer_info.get("kind") == "reminder":
        trigger_msg = f"⏰ 你设置的提醒「{label}」已经到时了！请自然地提醒用户。"
    else:
        trigger_msg = f"⏰ 你设置的计时器「{label}」已经到时了！"
    messages.append({"role": "user", "content": trigger_msg})

    llm = get_provider(preset)
    gen_kwargs = {
        k: preset.get(k)
        for k in ("temperature", "top_p", "presence_penalty", "frequency_penalty")
        if preset.get(k) is not None
    }

    full_response = ""
    try:
        async for token in without_time_labels(llm.stream_chat(messages, **gen_kwargs)):
            if token.lstrip().startswith("[LLM Error:"):
                logger.warning("[timer_expire] LLM 生成失败 label=%s", label)
                return
            full_response += token

        full_response = full_response.replace("**", "").strip()
        if not full_response or full_response.startswith("[LLM Error:"):
            logger.warning("[timer_expire] LLM 回复为空或出错 label=%s", label)
            return

        assistant_message_id = store.append("assistant", full_response, sender=session.display_name or "")
        notice = {"message_id": assistant_message_id, "timestamp": time.time()}
        session.last_proactive_message = notice
        session.save_runtime_state()
        source = "todo_reminder" if todo_id else ("reminder" if timer_info.get("kind") == "reminder" else "timer")
        await broadcast.push(session.id, {"type": "token", "token": full_response, "done": False})
        await broadcast.push(session.id, {
            "type": "new_message", **notice, "role": "assistant", "content": full_response,
            "client_id": "", "sender": session.display_name or "", "done": True, "source": source,
        })
        await broadcast.push(session.id, {
            "type": "token", "token": "", "done": True,
            "message_id": assistant_message_id, "message_role": "assistant",
        })
        await broadcast.push_all({"type": "proactive_message", "session_id": session.id,
                                  "source": source, **notice})
        logger.info("[timer_expire] 回复完成 label=%s chars=%d", label, len(full_response))

    except Exception as e:
        log_error("timer/expire_handler", str(e), {"timer_id": timer_id, "label": label})
        logger.error("[timer_expire] 异常 label=%s: %s", label, e)


async def publish_reminder_expiry(app, reminder: dict):
    """Send the deterministic notice, then let the owning role deliver the reminder."""
    await broadcast.push_all({
        "type": "timer_expired",
        "kind": "reminder",
        "session_id": reminder["session_id"],
        "label": reminder["label"],
        "timer_id": reminder["id"],
    })
    await _on_expire(app, reminder)


def make_expire_callback(app, loop: asyncio.AbstractEventLoop):
    """返回一个可注册到 TimerManager 的同步回调。"""
    def _callback(timer_info: dict):
        # 同时推送 timer_expired SSE（前端刷新面板 + toast）
        from src.core.broadcast import broadcast as _broadcast
        from src.utils.debug_logger import log_debug
        timer_id = timer_info.get("id", "")
        label = timer_info.get("label", "计时器")
        session_id = (timer_info.get("session_id") or "").strip()
        payload = {"type": "timer_expired", "kind": "timer", "session_id": session_id,
                   "label": label, "timer_id": timer_id}
        log_debug("timer_expire_callback", timer_id=timer_id, label=label, session_id=session_id)
        # Generation is server-side now, so every open client can safely show the notice.
        asyncio.run_coroutine_threadsafe(_broadcast.push_all(payload), loop)

        # 后端直接触发 LLM 回复
        asyncio.run_coroutine_threadsafe(_on_expire(app, timer_info), loop)

    return _callback
