"""History segment — injects recent conversation turns into the message list.

Priority=90 is the sentinel that tells the pipeline this segment emits
user/assistant messages rather than a system block.

Single chat (merge): uses get_merged_recent_messages when
group_chat_merge_into_history is enabled; otherwise single store only.

Group chat: when extras contain current_group_gname and merge is enabled,
uses the same merged timeline (single + all groups) as single chat; only the
current group's other AIs are shown as "[sender]: content". Otherwise falls
back to group store only + [sender]: content for other AIs.
"""
from __future__ import annotations

import logging
from collections import defaultdict, deque
from datetime import datetime
from typing import Any, Dict, List

from src.config.prompt_loader import get_locale
from src.llm.time_labels import strip_time_labels
from src.memory.merged_history import get_merged_recent_messages, source_reader
from src.memory.source_policy import SourcePolicy
from src.prompt.base import HISTORY_PRIORITY, BuildContext, PromptSegment, SegmentResult
from src.prompt.registry import register

logger = logging.getLogger(__name__)


def _local_time(timestamp: Any):
    try:
        value = float(timestamp)
        return datetime.fromtimestamp(value) if value > 0 else None
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _stamp(moment, english):
    if moment is None:
        return "time unknown" if english else "时间未知"
    weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun") if english else (
        "周一", "周二", "周三", "周四", "周五", "周六", "周日")
    return f"{moment:%Y-%m-%d} {weekdays[moment.weekday()]} {moment:%H:%M}"


def _current_label(now, previous, english):
    label = ("Now " if english else "现在 ") + _stamp(now, english)
    if previous is not None and previous.timestamp() <= now.timestamp():
        # Calendar boundaries and elapsed time differ at midnight and DST changes.
        minutes = int((now.timestamp() - previous.timestamp()) // 60)
        hours, mins = divmod(minutes, 60)
        days = (now.date() - previous.date()).days
        if english:
            gap = f"{hours}h {mins}m" if hours else (f"{mins}m" if mins else "<1m")
            day = "today" if days == 0 else "yesterday" if days == 1 else f"{days} calendar days ago"
            label += f", previous message: {day} {previous:%H:%M}, {gap} ago"
        else:
            gap = f"{hours}小时{mins}分钟" if hours else (f"{mins}分钟" if mins else "不足1分钟")
            day = "今天" if days == 0 else "昨天" if days == 1 else f"{days}天前"
            label += f"，上一条消息在{day} {previous:%H:%M}，相隔{gap}"
    return f"[{label}]"


def _proactive_ids(session):
    """Only known proactive turns get a cue. Adjacent replies can also be continuations."""
    root = getattr(session, "storage_root", None)
    state = {}
    if root:
        from src.core.ase import load_ase_state
        state = load_ase_state(root)
    log = state.get("proactive_log") if isinstance(state, dict) else None
    entries = list(log) if isinstance(log, list) else []
    entries.append(getattr(session, "last_proactive_message", None))
    return {e["message_id"] for e in entries
            if isinstance(e, dict) and type(e.get("message_id")) is int and e["message_id"] > 0}


def _single_provenance(merged, store, n_turns):
    """Retain single-chat metadata across the legacy merged-history projection.

    Keep the merger's ordering, caps and speech. Its group records lack a stable
    store ID, so those need metadata forwarding in merged_history itself. Do not
    infer status from speech or match across stores. Once the merger forwards
    metadata this compatibility path is a no-op.
    """
    if not any(m.get("source", "single") == "single" and "generation_status" not in m
               for m in merged):
        return merged

    def key(m):
        return (m.get("timestamp"), m.get("role"), (m.get("content") or "").strip(),
                (m.get("sender") or "").strip())

    sources = defaultdict(deque)
    for m in store.get_recent_with_ts(n_turns):
        sources[key(m)].append(m)
    result = []
    # Newest-first matching handles a cap cutting through identical timestamped
    # rows (the store and merger both retain chronological insertion order).
    for m in reversed(merged):
        item = dict(m)
        if item.get("source", "single") == "single" and sources[key(item)]:
            original = sources[key(item)].pop()
            for field in ("id", "agent_run_id", "generation_status"):
                if field in original:
                    item.setdefault(field, original[field])
        result.append(item)
    return list(reversed(result))


def _exclude_current_user_message(
    formatted: List[Dict[str, str]],
    source: List[Dict[str, Any]],
    current_user_message: str,
):
    current_user_message = current_user_message or ""
    if not formatted or not source or not current_user_message.strip():
        return formatted, source
    last_source = source[-1]
    if (last_source.get("role") == "user"
            and (last_source.get("content") or "").strip() == current_user_message.strip()):
        return formatted[:-1], source[:-1]
    return formatted, source


def _result_with_time_sources(
    formatted: List[Dict[str, str]],
    source: List[Dict[str, Any]],
    current_user_message: str,
    *,
    now=None,
    proactive_ids=(),
    already_stored=False,
) -> SegmentResult:
    # Group chat saves before building. Single chat saves afterwards, so
    # identical consecutive user messages there are two independent turns.
    if already_stored:
        formatted, source = _exclude_current_user_message(formatted, source, current_user_message)
    english = get_locale() == "en"
    previous = _local_time(source[-1].get("timestamp")) if source else None
    prefix = _current_label(now or datetime.now(), previous, english) if current_user_message else ""
    if not source and not prefix:
        return SegmentResult(messages=[])
    rule = (
        "Bracketed send times are local metadata, not speech. Never echo them. Resolve relative "
        "dates against the original turn. An unmarked reply has no exact timestamp. Use the current "
        "clock for now without routinely announcing it. Missing evidence does not establish an outcome."
        if english else
        "方括号中的发送时间由程序提供，不是台词，不要照抄。旧消息里的“今天”“刚才”以当时为准。"
        "未标时的回复没有精确时间。以本轮时钟为准，自然接话，无需刻意报时。"
        "缺少记录时，不能断定事情发生过，也不能断定没发生过。"
    )
    messages = [{"role": "system", "content": rule}]
    incomplete = []
    for index, (message, original) in enumerate(zip(formatted, source), 1):
        stamp = _stamp(_local_time(original.get("timestamp")), english)
        status = original.get("generation_status")
        partial = original.get("role") == "assistant" and status in ("cancelled", "failed")
        if partial:
            incomplete.append(f"history #{index} ({stamp}): generation_status={status}")
        # Group participants mapped to user retain their existing sender labels.
        if message["role"] == "user":
            note = f", generation_status={status}" if partial else ""
            messages.append({**message, "content": f"[{stamp}{note}]\n{message['content']}"})
            continue
        cue = ""
        if partial:
            cue = f", generation_status={status}"
        elif (message["role"] == "assistant" and original.get("source", "single") == "single"
              and original.get("id") in proactive_ids):
            cue = ", you spoke proactively without user input" if english else "，用户没有发言，你主动开口"
        if cue:
            messages.append({"role": "user", "content": f"[{stamp}{cue}]"})
        # Replies stored before output filtering may start with a copied label. Clean this copy
        # only, so the model does not learn to repeat it. Stored history stays unchanged.
        spoken = message["content"] or ""
        if message["role"] == "assistant":
            quoted = source[index - 2].get("content") if index > 1 else ""
            spoken = strip_time_labels(spoken, quoted) or spoken
        messages.append({**message, "content": spoken})
    if incomplete:
        warning = (
            "These replies are incomplete. They do not prove success. Do not repeat side effects based on them."
            if english else
            "以上 AI 回复未完成，仅为部分输出，不代表任务或工具执行成功；不可据此重复有副作用的操作。"
        )
        messages[0]["content"] = "\n".join([rule, *incomplete, warning])
    return SegmentResult(messages=messages, current_user_prefix=prefix)


def _transform_for_group_chat(
    msgs: list,
    reply_as_sender: str,
    user_name: str,
) -> list:
    """Convert history for one AI in group chat: other AIs' messages → user with name prefix."""
    out = []
    for m in msgs:
        role = m.get("role") or "user"
        content = m.get("content") or ""
        sender = (m.get("sender") or "").strip()
        if role == "user":
            out.append({"role": "user", "content": content})
        elif role == "assistant":
            if sender == reply_as_sender:
                out.append({"role": "assistant", "content": content})
            else:
                label = sender or "AI"
                out.append({"role": "user", "content": f"[{label}]: {content}"})
        else:
            out.append({"role": role, "content": content})
    return out


def _format_merged_for_llm(merged: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """将 get_merged_recent_messages 的返回格式化为 LLM 需要的 {role, content}，群消息加【群「gname」】sender: 前缀。"""
    out: List[Dict[str, str]] = []
    for m in merged:
        role = m.get("role") or "user"
        content = (m.get("content") or "").strip()
        if m.get("source") == "group":
            content = f"【群「{m.get('gname', '')}」】{m.get('sender', '')}: {content}"
        out.append({"role": role, "content": content})
    return out


def _format_merged_for_group_chat(
    merged: List[Dict[str, Any]],
    reply_as_sender: str,
    user_name: str,
    current_group_gname: str,
) -> List[Dict[str, str]]:
    """群聊时用合并时间线：当前群内其他 AI 的 assistant 转为 [sender]: content；单聊/其他群保持与单聊一致的格式。"""
    out: List[Dict[str, str]] = []
    for m in merged:
        role = m.get("role") or "user"
        content = (m.get("content") or "").strip()
        source = m.get("source") or "single"
        gname = (m.get("gname") or "").strip()
        sender = (m.get("sender") or "").strip()
        if source == "group" and gname == current_group_gname:
            if role == "user":
                out.append({"role": "user", "content": content})
            elif role == "assistant":
                if sender == reply_as_sender:
                    out.append({"role": "assistant", "content": content})
                else:
                    label = sender or "AI"
                    out.append({"role": "user", "content": f"[{label}]: {content}"})
            else:
                out.append({"role": role, "content": content})
        else:
            if source == "group":
                content = f"【群「{gname}」】{sender}: {content}"
            out.append({"role": role, "content": content})
    return out


@register
class HistorySegment(PromptSegment):
    segment_id  = "history"
    priority    = HISTORY_PRIORITY   # 90 — pipeline splits here
    label       = "对话历史"
    description = "注入最近 N 轮对话历史（user/assistant 消息对）；单聊时可合并群聊近期"
    is_core     = True

    default_trigger_mode = "always"

    def build(self, ctx: BuildContext) -> SegmentResult:
        policy = SourcePolicy.for_session(ctx.session)
        version = policy.version() if policy else None
        result = self._build_history(ctx)
        if policy:
            policy.check(version)
        return result

    def _build_history(self, ctx: BuildContext) -> SegmentResult:
        extras = ctx.extras or {}
        reply_as = extras.get("group_reply_as_sender")
        user_name = extras.get("group_user_name") or "用户"
        current_group_gname = extras.get("current_group_gname")
        app = extras.get("app")
        merge_enabled = (ctx.profile or {}).get("memory_config", {}).get("group_chat_merge_into_history") is not False
        has_group_manager = bool(getattr(getattr(app, "state", None), "group_manager", None) if app else None)

        now = getattr(ctx, "request_time", None)
        if reply_as is not None and reply_as != "":
            if current_group_gname is not None and merge_enabled and has_group_manager:
                merged = get_merged_recent_messages(
                    ctx.session,
                    app,
                    ctx.profile,
                    ctx.n_history_turns,
                    cap=None,
                )
                merged = _single_provenance(merged, ctx.session.conversation_store, ctx.n_history_turns)
                msgs = _format_merged_for_group_chat(merged, reply_as, user_name, current_group_gname)
                return _result_with_time_sources(msgs, merged, ctx.user_msg, now=now, already_stored=True,
                                                 proactive_ids=_proactive_ids(ctx.session))
            gid = extras.get("current_group_id")
            store = source_reader(ctx.session, ctx.store, f"group:{gid}", "automatic") if gid else ctx.store
            msgs = store.get_recent_with_ts(ctx.n_history_turns)
            formatted = _transform_for_group_chat(msgs, reply_as, user_name)
            return _result_with_time_sources(formatted, msgs, ctx.user_msg, now=now, already_stored=True)
        merged = get_merged_recent_messages(
            ctx.session,
            app,
            ctx.profile,
            ctx.n_history_turns,
            cap=None,
        )
        merged = _single_provenance(merged, ctx.session.conversation_store, ctx.n_history_turns)
        from src.usage.context import exclude_diagnostics, has_group_source
        if has_group_source(merged):
            # Prompt assembly can run in a worker thread. Return provenance too.
            ctx.extras["diagnostics_excluded"] = True
            exclude_diagnostics()
        formatted = _format_merged_for_llm(merged)
        return _result_with_time_sources(formatted, merged, ctx.user_msg, now=now,
                                         proactive_ids=_proactive_ids(ctx.session))
