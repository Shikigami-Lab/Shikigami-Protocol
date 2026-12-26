"""Rotating metadata logs with explicit local opt-in for detailed records."""
import hashlib
import json
import os
import re
import time
from threading import RLock, Timer
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional

from src.config.emotion_keys import BASE_EMOTION_KEYS_SET

_LOG_DIR = "data/logs"

_LLM_CALLS_LOG   = f"{_LOG_DIR}/llm_calls.log"
_LLM_REPLIES_LOG = f"{_LOG_DIR}/llm_responses.log"
_TTS_LOG         = f"{_LOG_DIR}/tts.log"
_APP_LOG         = f"{_LOG_DIR}/app.log"
_EMOTION_LOG     = f"{_LOG_DIR}/emotion.log"
_AFFINITY_LOG    = f"{_LOG_DIR}/affinity.log"
_MEMORY_LOG      = f"{_LOG_DIR}/memory.log"

_REFLECTION_LOG = f"{_LOG_DIR}/reflection.log"
_ASE_LOG        = f"{_LOG_DIR}/ase.log"
_VLM_LOG        = f"{_LOG_DIR}/vlm.log"

# Secondary-model LLM call/response logs (emotion, affinity, reflection,
# memory_extract, memory_summary, vlm).  Separate from the main-model logs
# so llm_calls.log stays focused on the user-facing chat flow.
_SECONDARY_LLM_CALLS_LOG   = f"{_LOG_DIR}/secondary_llm_calls.log"
_SECONDARY_LLM_RESPONSES_LOG = f"{_LOG_DIR}/secondary_llm_responses.log"

# Frontend UI debug events forwarded to disk via POST /debug/ui_log
_UI_DEBUG_LOG = f"{_LOG_DIR}/ui_debug.log"

# build_messages + LLM 总耗时
_BUILD_TIMINGS_LOG = f"{_LOG_DIR}/build_timings.log"

# 诊断用：计时器到期回调、SSE 连接/断开、broadcast push_one 等（不写 app.log）
_DEBUG_LOG = f"{_LOG_DIR}/debug.log"

# Tool event counts and timings
_TOOLS_LOG = f"{_LOG_DIR}/tools.log"

_MAX_BYTES    = 10 * 1024 * 1024  # 10 MB per file
_BACKUP_COUNT = 3


# Process-local capabilities only. A session ID, a role label or a debug
# setting is never authority to copy mixed prompts or raw provider output.
_batches = {}
_lock = RLock()
_SENSITIVE = re.compile(
    r"authorization|bearer\s|api[ _-]?key|access[ _-]?key|password|passwd|"
    r"secret|credential|token|cookie|private key|\bsk-|AIza|://|<think|密钥|密码",
    re.IGNORECASE,
)


def _valid_label(value: str) -> bool:
    return (type(value) is str and 0 < len(value) <= 128 and value.isprintable()
            and bool(value.strip()) and not _SENSITIVE.search(value))


class _DiagnosticBatch:
    """One reviewed fragment per source, never written to ordinary logs."""

    def __init__(self, profile_id, purpose, sources, ttl):
        self._profile = profile_id
        self._purpose = purpose
        self._sources = sources
        self._fragments = {}
        self.calls_enabled = False
        self.calls = {}  # sanitized temporary traces, owned by this exact grant
        self._expires_at = time.time() + ttl
        self._deadline = time.monotonic() + ttl
        self._timer = Timer(ttl, self.close)
        self._timer.daemon = True

    @property
    def purpose(self):
        return self._purpose

    @property
    def expires_at(self):
        return self._expires_at

    def _active(self):
        if _batches.get(self._profile) is not self:
            return False
        if time.time() >= self._expires_at or time.monotonic() >= self._deadline:
            self.close()
            return False
        return True

    def capture(self, profile_id: str, source_id: str, fragment: str, *,
                approved: bool = False) -> bool:
        """Host must confirm consent and credential-free visible text per fragment.

        The pattern check is defense in depth, not classification of arbitrary
        text. Never pass unreviewed messages, provider responses or reasoning.
        """
        with _lock:
            if (not self._active() or type(profile_id) is not str or profile_id != self._profile
                    or type(source_id) is not str or source_id not in self._sources
                    or approved is not True or type(fragment) is not str
                    or not 0 < len(fragment) <= 4096 or _SENSITIVE.search(fragment)):
                return False
            self._fragments[source_id] = fragment
            return True

    def read(self, profile_id: str) -> Mapping[str, str]:
        """A live, read-only view so withdrawal also clears previously issued views."""
        with _lock:
            if self._active() and type(profile_id) is str and profile_id == self._profile:
                return MappingProxyType(self._fragments)
            return {}

    def close(self) -> None:
        with _lock:
            self._timer.cancel()
            self._fragments.clear()
            self.calls.clear()
            self._sources.clear()
            if _batches.get(self._profile) is self:
                del _batches[self._profile]


def begin_diagnostics(profile_id: str, purpose: str, source_ids: set[str], *,
                      ttl_seconds: int) -> _DiagnosticBatch:
    """Called by the trusted host only after explicit per-profile consent."""
    if (not _valid_label(profile_id) or not _valid_label(purpose)
            or type(source_ids) not in (set, frozenset) or not 1 <= len(source_ids) <= 64
            or not all(map(_valid_label, source_ids))
            or type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400):
        raise ValueError("Invalid diagnostic scope, purpose or lifetime")
    with _lock:
        batch = _DiagnosticBatch(profile_id, purpose, set(source_ids), ttl_seconds)
        batch._timer.start()
        if profile_id in _batches:
            _batches[profile_id].close()
        _batches[profile_id] = batch
        return batch


def diagnostic_status(profile_id: str) -> Optional[Dict[str, Any]]:
    """Expose purpose and expiry without granting access to any fragments."""
    with _lock:
        batch = _batches.get(profile_id)
        if batch and batch._active():
            return {"purpose": batch.purpose, "expires_at": batch.expires_at}
        return None


def withdraw_stream_diagnostics(stream: str) -> None:
    """Discard temporary batches that depend on a removed shared stream."""
    with _lock:
        for batch in list(_batches.values()):
            if batch.calls_enabled or any(source.startswith(stream + ":") for source in batch._sources):
                batch.close()


def withdraw_diagnostics(profile_id: str, source_id: Optional[str] = None) -> None:
    """An unresolved source invalidates the entire affected profile batch."""
    with _lock:
        batch = _batches.get(profile_id)
        if not batch or not batch._active():
            return
        if batch.calls_enabled or type(source_id) is not str or source_id not in batch._sources:
            batch.close()
            return
        batch._fragments.pop(source_id, None)
        batch._sources.remove(source_id)
        if not batch._sources:
            batch.close()


# ─────────────────────────── internals ───────────────────────────

def _ensure_dir(path: str) -> None:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)


def _rotate(path: str) -> None:
    """Shift .log → .log.1 → .log.2 → .log.3；只保留 _BACKUP_COUNT 个备份，不产生 .4。"""
    try:
        if not os.path.exists(path):
            return
        if os.path.getsize(path) < _MAX_BYTES:
            return
        # 先删最老的 .log.3，再从高到低移位 .2→.3, .1→.2，最后 path→.1
        oldest = f"{path}.{_BACKUP_COUNT}"
        if os.path.exists(oldest):
            os.remove(oldest)
        for i in range(_BACKUP_COUNT - 1, 0, -1):
            src = f"{path}.{i}"
            dst = f"{path}.{i + 1}"
            if os.path.exists(src):
                os.rename(src, dst)
        os.rename(path, f"{path}.1")
    except Exception:
        pass


# Only constants reach the event field. Free-form names from generic hooks
# must not become an alternate channel for exception messages or user input.
_GENERIC_EVENTS = frozenset("""
    chat_reply_recovery_failed chat_task_reply chat_task_reply_failed chat_task_reply_recover
    chat_llm_empty_or_error llm_stream_error llm_chat_error llm_unexpected_function_call
    llm_invalid_reply_shape sse_connect sse_disconnect broadcast_push_one_timer_expired
    timer_expire_backend_trigger timer_expire_callback timer_expire_callbacks_registered
    forgetting_run_request forgetting_run_skip forgetting_run_done memory_rollback
    todo_completed_from_review todo_rescheduled_from_chat
""".split())
_ROLES = frozenset("""
    emotion affinity reflection memory_extract memory_summary vlm wizard prompt_autofill
    user_portrait_refresh user_portrait_address_forms persona_anchor_extract persona_evolve
    persona_evolve_compress persona_evolve_retry
""".split())
_COUNTS = frozenset("""
    count subscriber_count subscriber_count_after message_count char_count text_len audio_bytes
    user_message_len turn_count facts_count vector_count summary_count deleted_count
    extracted_count added_count msg_count total_facts candidates_count recent_turns_used
    vlm_description_len response_chars image_bytes description_len removed_count result_count
    sources_count total_unused items_fetched items_added input_tokens output_tokens
    prompt_tokens completion_tokens total_tokens cached_tokens reasoning_tokens
""".split())
_TIMINGS = frozenset("""
    profile_load_ms assemble_ms total_build_ms llm_stream_ms total_ms duration_ms elapsed_ms
""".split())
_FLAGS = {"success", "ok", "vector_ok", "replaced", "used_fallback", "done", "streaming"}
_IDENTIFIERS = frozenset("""
    session_id from_session_id to_session_id profile_id request_id attempt_id run_id
    fact_id todo_id timer_id object_id model default_llm
""".split())
# IDs and configured model labels can themselves contain names, paths or keys.
# Keep correlation within a process without storing their plaintext.
_LOG_KEY = os.urandom(32)


_DECISIONS = {
    "category": {"TimeoutError", "ConnectionError", "PermissionError", "FileNotFoundError",
                 "OSError", "ValueError", "KeyError", "TypeError", "RuntimeError", "Error",
                 "TimeoutException", "ReadTimeout", "ConnectTimeout", "APITimeoutError",
                 "ConnectError", "APIConnectionError", "ValidationError", "OperationalError",
                 "IntegrityError", "CancelledError", "BudgetDenied"},
    "reason": {"no_recent_turns", "model_disabled", "exception", "empty_response", "orphan_cleanup",
               "consolidation", "api_clear_all"},
    "decision": {"skip", "speak"},
    "skip_reason": {"low_urgency", "not_silent", "cooldown", "24h_limit", "max_consecutive",
                    "chat_streaming", "silence_reply", "empty_response", "empty_reply", "llm_error"},
    "action": {"start", "stop", "expire", "list", "add", "delete", "update", "clear",
               "toggle", "clear_done", "fetch", "complete", "restore", "cancel"},
    "engine": {"serper", "ddg", "emotion", "affinity", "energy"},
    "mode": {"low", "medium", "high", "game", "focus"},
    "component": {"llm", "emotion", "affinity", "memory", "ase", "tts", "vlm", "reflection", "timer", "todo", "websearch"},
}
_TIMING_FIELDS = _TIMINGS | {"urgency", "threshold", "silent_seconds", "cooldown_required",
                            "cooldown_elapsed", "next_reflection_in"}


def _metadata(data: Dict[str, Any]) -> Dict[str, Any]:
    result = {}
    for key, value in data.items():
        if type(key) is not str:
            continue
        if key in _COUNTS and type(value) is int and 0 <= value < 2**63:
            result[key] = value
        elif key in _DECISIONS and type(value) is str and value in _DECISIONS[key]:
            result[key] = value
        elif key in _TIMING_FIELDS and type(value) in (int, float) and 0 <= value < 2**63:
            result[key] = value
        elif key in {"delta", "old_affinity", "new_affinity", "result_affinity"} and type(value) in (int, float) and abs(value) < 2**31:
            result[key] = value
        elif (key in {"old_primary", "new_primary", "result_emotion", "added_emotion", "removed_emotion"}
              and type(value) is str and value in BASE_EMOTION_KEYS_SET):
            result[key] = value
        elif key in _FLAGS and type(value) is bool:
            result[key] = value
        elif key in _IDENTIFIERS and type(value) is str and value:
            result[key] = hashlib.blake2s(value.encode(), key=_LOG_KEY, digest_size=12).hexdigest()
        elif key == "role" and type(value) is str and value in _ROLES:
            result[key] = value
        elif key == "status" and type(value) is str and value in {
            "ok", "success", "failed", "error", "timeout", "cancelled", "skipped",
        }:
            result[key] = value
        elif key == "error_code" and type(value) is int and 100 <= value <= 599:
            result[key] = value
        elif key == "error" and type(value) is str and value:
            result["ok"] = False
    return result


def detailed_logs():
    """Machine-local opt-in, separate from temporary per-character inspection."""
    return os.path.isfile(os.path.join(_LOG_DIR, ".detailed"))


def set_detailed_logs(enabled):
    with _lock:
        path = os.path.join(_LOG_DIR, ".detailed")
        if enabled:
            _ensure_dir(path)
            with open(path, "a", encoding="utf-8"):
                pass
        elif os.path.isfile(path):
            os.remove(path)


def _log_fields(data):
    if not detailed_logs():
        return _metadata(data)
    from src.usage.diagnostics import _clean
    fields = _clean(data)
    # Reflection prose is application output, separate from provider reasoning.
    if isinstance(data.get("thought"), str):
        fields["thought"] = _clean(data["thought"])
    return fields


def _write(path: str, event: str, data: Dict[str, Any]) -> None:
    try:
        _ensure_dir(path)
        entry = {
            "ts": time.time(),
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "event": event,
            **_log_fields(data),
        }
        with _lock:
            _rotate(path)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass  # best-effort — never propagate


def log_debug(event: str, **data: Any) -> None:
    """写入 debug.log（JSONL），用于计时器/SSE/broadcast/LLM 空或错误等诊断，不写 app.log。"""
    _write(_DEBUG_LOG, event if type(event) is str and event in _GENERIC_EVENTS else "debug", data)


# ─────────────────────────── llm_calls.log ───────────────────────
def log_llm_call(
    messages: List[Dict[str, str]],
    model: str,
    gen_kwargs: Dict[str, Any],
    session_id: str = "",
) -> None:
    _write(_LLM_CALLS_LOG, "llm_call", {
        "session_id": session_id,
        "model": model,
        "message_count": len(messages),
        "messages": messages, "gen_kwargs": gen_kwargs,
    })


# ─────────────────────────── llm_responses.log ───────────────────

def log_llm_response(session_id: str, response: str, model: str) -> None:
    _write(_LLM_REPLIES_LOG, "llm_response", {
        "session_id": session_id,
        "model": model,
        "char_count": len(response),
        "response": response,
    })


# ─────────────────────────── build_timings.log ───────────────────
# 每轮对话一条：总 build 时间 + LLM 流式用时

def log_build_timings(
    session_id: str,
    build_timings: Dict[str, Any],
    llm_stream_ms: float,
    model: str = "",
) -> None:
    """写入 build_timings.log：profile_load_ms, segments{segment_id: ms}, assemble_ms, total_build_ms, llm_stream_ms."""
    _write(_BUILD_TIMINGS_LOG, "build_timings", {
        "session_id": session_id,
        "profile_load_ms": build_timings.get("profile_load_ms", 0),
        "segments": build_timings.get("segments", {}),
        "assemble_ms": build_timings.get("assemble_ms", 0),
        "total_build_ms": build_timings.get("total_build_ms", 0),
        "llm_stream_ms": round(llm_stream_ms, 2),
        "model": model,
        "total_ms": round(build_timings.get("total_build_ms", 0) + llm_stream_ms, 2),
    })


# ─────────────────────────── tts.log ─────────────────────────────

def log_tts_request(text: str, voice: str, session_id: str = "") -> None:
    _write(_TTS_LOG, "tts_request", {
        "session_id": session_id,
        "voice": voice,
        "text": text,
        "text_len": len(text),
    })


def log_tts_response(
    text: str,
    voice: str,
    audio_bytes: int,
    success: bool,
    error: str = "",
) -> None:
    _write(_TTS_LOG, "tts_response", {
        "voice": voice,
        "text_preview": text[:100],
        "audio_bytes": audio_bytes,
        "success": success,
        "error": error,
    })


# ─────────────────────────── app.log ─────────────────────────────

def log_server_start(host: str, port: int, default_llm: str, default_tts: str) -> None:
    _write(_APP_LOG, "server_start", {
        "host": host,
        "port": port,
        "default_llm": default_llm,
        "default_tts": default_tts,
    })


def log_chat_request(session_id: str, session_name: str, user_message: str) -> None:
    _write(_APP_LOG, "chat_request", {
        "session_id": session_id,
        "session_name": session_name,
        "user_message": user_message,
        "user_message_len": len(user_message),
    })


def log_session_switch(from_id: str, to_id: str, to_name: str) -> None:
    _write(_APP_LOG, "session_switch", {
        "from_session_id": from_id,
        "to_session_id": to_id,
        "to_session_name": to_name,
    })


def log_session_create(session_id: str, profile_id: str, display_name: str) -> None:
    _write(_APP_LOG, "session_create", {
        "session_id": session_id,
        "profile_id": profile_id,
        "display_name": display_name,
    })


def log_error(context: str, error: str, extra: Dict[str, Any] = None, traceback_str: Optional[str] = None) -> None:
    """Keep traceback and error text out of the metadata stream."""
    import sys
    cause = sys.exc_info()[1]
    data = dict(extra or {}, component=context)
    if cause is not None:
        from src.utils.logging_config import error_category
        data["category"] = error_category(cause)
    if cause is not None and data["category"].startswith("HTTP "):
        data["error_code"] = int(data["category"][5:])
    if detailed_logs():
        data.update(error=error, traceback=traceback_str)
    _write(_APP_LOG, "error", data)


def log_app_event(event: str, **data: Any) -> None:
    """Unknown event names are collapsed to app_event."""
    _write(_APP_LOG, event if type(event) is str and event in _GENERIC_EVENTS else "app_event", data)


def log_backup(session_id: str, backup_dir: str, files: List[str], error: str = "") -> None:
    _write(_APP_LOG, "backup", {
        "session_id": session_id,
        "backup_dir": backup_dir,
        "files": files,
        "ok": not error,
        "error": error,
    })


def log_todo(session_id: str, action: str, content: str = "", todo_id: str = "") -> None:
    """action: add | complete | delete | list"""
    _write(_APP_LOG, "todo", {
        "session_id": session_id,
        "action": action,
        "todo_id": todo_id,
        "content_preview": content[:80],
    })


def log_timer(session_id: str, action: str, timer_id: str = "",
              label: str = "", seconds: int = 0, error: str = "") -> None:
    """action: start | stop | expire | list"""
    _write(_APP_LOG, "timer", {
        "session_id": session_id,
        "action": action,
        "timer_id": timer_id,
        "label": label,
        "seconds": seconds,
        "error": error,
    })


# ── P4 引擎事件日志 ───────────────────────────────────────────────────────────

def log_engine_update(engine: str, session_id: str, delta: Dict[str, Any], reason: str = "") -> None:
    """记录引擎状态变化（情绪/能量/好感度更新）。"""
    _write(_APP_LOG, "engine_update", {
        "engine": engine,
        "session_id": session_id,
        "delta": delta,
        "reason": reason,
    })


def log_classify_call(session_id: str, result: Dict[str, Any], model: str) -> None:
    """记录情绪分类器 LLM 调用结果（同时写入 app.log）。"""
    _write(_APP_LOG, "emotion_classify", {
        "session_id": session_id,
        "result": result,
        "model": model,
    })


def log_emotion_entry(entry: Dict[str, Any]) -> None:
    _write(_EMOTION_LOG, "emotion", entry)


# ── memory.log（记忆模块结构化事件）──────────────────────────────────────────────

def log_memory_startup(profile_id: str, facts_count: int, vector_ok: bool,
                       vector_count: int, vector_provider: str,
                       summary_count: int) -> None:
    """记录 MemoryManager 启动/初始化状态。"""
    _write(_MEMORY_LOG, "memory_startup", {
        "profile_id": profile_id,
        "facts_count": facts_count,
        "vector_ok": vector_ok,
        "vector_count": vector_count,
        "vector_provider": vector_provider,
        "summary_count": summary_count,
    })


def log_fact_add(
    profile_id: str,
    fact_id: str,
    content: str,
    category: str,
    source: str,
    *,
    weight: float = 1.0,
    tags: Optional[List[str]] = None,
    pinned: bool = False,
    emotional_note: str = "",
    updated_at: Optional[float] = None,
    is_manual: bool = False,
) -> None:
    """记录一条事实被添加到 LongTermStore。事件名 fact_add，与 vector_add / fact_delete / vector_delete 对称。"""
    payload: Dict[str, Any] = {
        "profile_id": profile_id,
        "fact_id": fact_id,
        "category": category,
        "source": source,
        "content_preview": content[:120],
        "weight": weight,
        "tags": tags if tags is not None else [],
        "pinned": pinned,
        "emotional_note": emotional_note,
        "is_manual": is_manual,
    }
    if updated_at is not None:
        payload["updated_at"] = updated_at
    _write(_MEMORY_LOG, "fact_add", payload)


def log_fact_delete(
    profile_id: str,
    fact_id: str,
    content_preview: str,
    source: str,
) -> None:
    """记录一条事实被删除。source: consolidation | api | command。"""
    _write(_MEMORY_LOG, "fact_delete", {
        "profile_id": profile_id,
        "fact_id": fact_id,
        "content_preview": (content_preview or "")[:120],
        "source": source,
    })


def log_fact_clear_all(profile_id: str, deleted_count: int, source: str = "api") -> None:
    """记录清空全部事实。"""
    _write(_MEMORY_LOG, "fact_clear_all", {
        "profile_id": profile_id,
        "deleted_count": deleted_count,
        "source": source,
    })


def log_vector_delete(
    profile_id: str,
    deleted_count: int,
    reason: str,
    fact_ids: Optional[List[str]] = None,
) -> None:
    """记录向量被删除。reason: orphan_cleanup | consolidation | api_clear_all。"""
    payload: Dict[str, Any] = {
        "profile_id": profile_id,
        "deleted_count": deleted_count,
        "reason": reason,
    }
    if fact_ids:
        payload["fact_ids"] = fact_ids[:20]
    _write(_MEMORY_LOG, "vector_delete", payload)


def log_vector_add(profile_id: str, content: str, fact_id: str = "",
                   replaced: bool = False) -> None:
    """记录一条向量被写入 VectorMemoryStore。"""
    _write(_MEMORY_LOG, "vector_add", {
        "profile_id": profile_id,
        "fact_id": fact_id,
        "replaced": replaced,
        "content_preview": content[:120],
    })


def log_memory_extract(profile_id: str, turn: int, extracted: int,
                       added: int) -> None:
    """记录一次 auto_extract LLM 调用结果。"""
    _write(_MEMORY_LOG, "memory_extract", {
        "profile_id": profile_id,
        "turn": turn,
        "extracted_count": extracted,
        "added_count": added,
    })


def log_summary_generate(profile_id: str, date_str: str,
                          msg_count: int, summary_preview: str) -> None:
    """记录一次日摘要生成。"""
    _write(_MEMORY_LOG, "summary_generate", {
        "profile_id": profile_id,
        "date": date_str,
        "msg_count": msg_count,
        "summary_preview": summary_preview[:200],
    })


def log_auto_extract_emotion_context(profile_id: str, has_context: bool, primary_emotion: str = "") -> None:
    """记录 auto_extract 调用时是否带上 emotion_context（用于确认向量 metadata 可含 ai_emotion）。"""
    _write(_MEMORY_LOG, "auto_extract_emotion_context", {
        "profile_id": profile_id,
        "has_emotion_context": has_context,
        "primary_emotion": primary_emotion[:32] if primary_emotion else "",
    })


def log_memory_forgetting_run(
    profile_id: str,
    trigger: str,
    steps_enabled: Dict[str, bool],
) -> None:
    """记录一次每日记忆/遗忘任务开始。trigger=manual|scheduled。"""
    _write(_MEMORY_LOG, "forgetting_run", {
        "profile_id": profile_id,
        "trigger": trigger,
        "steps_enabled": steps_enabled,
    })


def log_memory_forgetting_step(
    profile_id: str,
    step: str,
    **detail: Any,
) -> None:
    """记录遗忘某一步执行结果。step=decay|orphan_cleanup|reinforcement|consolidation。"""
    _write(_MEMORY_LOG, "forgetting_step", {
        "profile_id": profile_id,
        "step": step,
        **detail,
    })


def log_memory_consolidation_skip(
    profile_id: str,
    after_days: int,
    weight_below: float,
    total_facts: int,
    candidates_count: int,
) -> None:
    """记录合并为摘要因无可合并事实而跳过（便于 debug 为何无 LLM 调用）。"""
    _write(_MEMORY_LOG, "consolidation_skip", {
        "profile_id": profile_id,
        "after_days": after_days,
        "weight_below": weight_below,
        "total_facts": total_facts,
        "candidates_count": candidates_count,
        "reason": "no facts meet: not pinned, updated_at older than after_days, weight < weight_below",
    })


def log_memory_forgetting_skip(profile_id: str, reason: str) -> None:
    """记录遗忘任务未执行（如未加载、记忆未启用、未开任一开关），便于 debug。"""
    _write(_MEMORY_LOG, "forgetting_skip", {
        "profile_id": profile_id,
        "reason": reason,
    })


# ── reflection.log（自省引擎结构化事件）────────────────────────────────────────

def log_reflection_result(
    session_id: str,
    profile_id: str,
    thought: str,
    style_hint: str,
    urgency: float,
    topic_anchor: str,
    model: str,
    used_fallback: bool,
    recent_turns_used: int,
    duration_ms: int,
) -> None:
    """记录一次成功的自省 LLM 调用结果。"""
    _write(_REFLECTION_LOG, "reflection_result", {
        "session_id": session_id,
        "profile_id": profile_id,
        "thought": thought[:200],
        "style_hint": style_hint[:200],
        "urgency": urgency,
        "topic_anchor": topic_anchor[:100],
        "model": model,
        "used_fallback": used_fallback,
        "recent_turns_used": recent_turns_used,
        "duration_ms": duration_ms,
    })


def log_reflection_skip(session_id: str, reason: str, error: str = "") -> None:
    """记录自省被跳过的情况（无近期对话、模型不可用等）。
    reason: no_recent_turns | model_disabled | exception"""
    _write(_REFLECTION_LOG, "reflection_skip", {
        "session_id": session_id,
        "reason": reason,
        "error": error,
    })


# ── ase.log（主动发言决策结构化事件）──────────────────────────────────────────

def log_ase_check(
    session_id: str,
    mode: str,
    urgency: float,
    threshold: float,
    silent_seconds: float,
    decision: str,
    skip_reason: str,
    cooldown_required: float = 0,
    cooldown_elapsed: float = 0,
) -> None:
    """记录 ASE 每次决策循环结果（speak 或 skip）。"""
    _write(_ASE_LOG, "ase_check", {
        "session_id": session_id,
        "mode": mode,
        "urgency": urgency,
        "threshold": threshold,
        "silent_seconds": silent_seconds,
        "decision": decision,
        "skip_reason": skip_reason,
        "cooldown_required": cooldown_required,
        "cooldown_elapsed": cooldown_elapsed,
    })


def log_ase_speak(
    session_id: str,
    mode: str,
    urgency: float,
    vlm_used: bool,
    vlm_description_len: int,
    response_chars: int,
    duration_ms: int,
) -> None:
    """记录一次成功完成的主动发言。"""
    _write(_ASE_LOG, "ase_speak", {
        "session_id": session_id,
        "mode": mode,
        "urgency": urgency,
        "vlm_used": vlm_used,
        "vlm_description_len": vlm_description_len,
        "response_chars": response_chars,
        "duration_ms": duration_ms,
    })


def log_ase_error(session_id: str, error: str) -> None:
    """记录 ASE 主动发言时出现的异常。"""
    _write(_ASE_LOG, "ase_error", {
        "session_id": session_id,
        "error": error,
    })


# ── vlm.log（图像识别结构化事件）──────────────────────────────────────────────

def log_vlm_request(
    session_id: str,
    source: str,
    image_bytes: int,
    model: str,
) -> None:
    """记录 POST /vlm 请求（chat 或 ase 来源）。"""
    _write(_VLM_LOG, "vlm_request", {
        "session_id": session_id,
        "source": source,
        "image_bytes": image_bytes,
        "model": model,
    })


def log_vlm_result(
    session_id: str,
    source: str,
    description_len: int,
    description_preview: str,
    duration_ms: int,
) -> None:
    """记录 VLM 描述生成成功。"""
    _write(_VLM_LOG, "vlm_result", {
        "session_id": session_id,
        "source": source,
        "description_len": description_len,
        "description_preview": description_preview[:150],
        "duration_ms": duration_ms,
    })


def log_vlm_error(session_id: str, source: str, error: str) -> None:
    """记录 VLM 调用失败。"""
    _write(_VLM_LOG, "vlm_error", {
        "session_id": session_id,
        "source": source,
        "error": error,
    })


def log_vlm_screenshot_upload(
    session_id: str,
    image_bytes: int,
    triggered_by: str,
) -> None:
    """记录前端上传截图到 POST /sessions/{id}/screenshot。triggered_by: ase | user"""
    _write(_VLM_LOG, "vlm_screenshot_upload", {
        "session_id": session_id,
        "image_bytes": image_bytes,
        "triggered_by": triggered_by,
    })


# ── secondary_llm_calls.log / secondary_llm_responses.log ────────────────────
# Mirrors log_llm_call / log_llm_response for secondary (small) models.
# role: "emotion" | "affinity" | "reflection" | "memory_extract" |
#       "memory_summary" | "vlm" | "wizard" | "prompt_autofill"

def log_secondary_llm_call(
    role: str,
    messages: List[Dict[str, str]],
    model: str,
    gen_kwargs: Dict[str, Any],
    session_id: str = "",
) -> None:
    _write(_SECONDARY_LLM_CALLS_LOG, "secondary_llm_call", {
        "role": role,
        "session_id": session_id,
        "model": model,
        "message_count": len(messages),
        "messages": messages, "gen_kwargs": gen_kwargs,
    })


def log_secondary_llm_response(
    role: str,
    response: str,
    model: str,
    session_id: str = "",
    duration_ms: int = 0,
) -> None:
    _write(_SECONDARY_LLM_RESPONSES_LOG, "secondary_llm_response", {
        "role": role,
        "session_id": session_id,
        "model": model,
        "char_count": len(response),
        "response": response,
        "duration_ms": duration_ms,
    })


# ── ui_debug.log ──────────────────────────────────────────────────────────────

def log_ui_debug(prefix: str, msg: str, data: Dict[str, Any] = None,
                 level: str = "debug") -> None:
    _write(_UI_DEBUG_LOG, "ui_debug", dict(prefix=prefix, msg=msg, level=level, data=data))


# ── tools.log（工具输入/输出详情）────────────────────────────────────────────

def log_tool_timer(
    action: str,
    *,
    timer_id: str = "",
    label: str = "",
    seconds: int = 0,
    session_id: str = "",
    remaining_seconds: int = -1,
    error: str = "",
) -> None:
    """写入 tools.log：计时器工具操作详情。
    action: start | stop | expire | query
    remaining_seconds: 仅 query 时有值（-1 表示不适用）。
    """
    payload: Dict[str, Any] = {
        "action": action,
        "timer_id": timer_id,
        "label": label,
        "seconds": seconds,
        "session_id": session_id,
    }
    if remaining_seconds >= 0:
        payload["remaining_seconds"] = remaining_seconds
    if error:
        payload["error"] = error
    _write(_TOOLS_LOG, "tool_timer", payload)


def log_tool_todo(
    action: str,
    *,
    session_id: str = "",
    todo_id: str = "",
    content: str = "",
    done: Optional[bool] = None,
    priority: int = 0,
    removed_count: int = 0,
    error: str = "",
) -> None:
    """写入 tools.log：待办事项工具操作详情。
    action: create | update | delete | list | clear_done
    """
    payload: Dict[str, Any] = {
        "action": action,
        "session_id": session_id,
        "todo_id": todo_id,
        "content_preview": content[:100],
    }
    if done is not None:
        payload["done"] = done
    if priority:
        payload["priority"] = priority
    if removed_count:
        payload["removed_count"] = removed_count
    if error:
        payload["error"] = error
    _write(_TOOLS_LOG, "tool_todo", payload)


def log_tool_websearch_request(
    query: str,
    engine: str,
    max_results: int,
    session_id: str = "",
) -> None:
    """写入 tools.log：WebSearch 搜索请求（每次 search() 调用各引擎时触发）。
    engine: serper | ddg
    """
    _write(_TOOLS_LOG, "tool_websearch_request", {
        "query": query,
        "engine": engine,
        "max_results": max_results,
        "session_id": session_id,
    })


def log_tool_websearch_result(
    query: str,
    engine: str,
    result_count: int,
    results_preview: List[Dict[str, str]],
    duration_ms: float,
    error: str = "",
) -> None:
    """写入 tools.log：WebSearch 搜索结果详情。
    results_preview: 取前 3 条 [{title, snippet, url}]，snippet 截至 120 字。
    """
    trimmed = [
        {
            "title": r.get("title", "")[:80],
            "snippet": r.get("snippet", "")[:120],
            "url": r.get("url", "")[:200],
        }
        for r in results_preview[:3]
    ]
    _write(_TOOLS_LOG, "tool_websearch_result", {
        "query": query,
        "engine": engine,
        "result_count": result_count,
        "results_preview": trimmed,
        "duration_ms": round(duration_ms, 1),
        "error": error,
    })


def log_tool_trend(
    action: str,
    *,
    profile_id: str = "",
    sources_count: int = 0,
    added_count: int = 0,
    total_unused: int = 0,
    # per-source fields (used when action == "source")
    source_label: str = "",
    source_type: str = "",
    source_url: str = "",
    items_fetched: int = 0,
    items_added: int = 0,
    error: str = "",
) -> None:
    """写入 tools.log：趋势感知工具操作详情。
    action="fetch_start"  — 开始一次完整抓取
    action="source"       — 单个数据源的抓取结果
    action="fetch_done"   — 完整抓取结束汇总
    """
    payload: dict = {"action": action, "profile_id": profile_id, "error": error}
    if action == "source":
        payload.update({
            "source_label": source_label,
            "source_type": source_type,
            "source_url": source_url,
            "items_fetched": items_fetched,
            "items_added": items_added,
        })
    else:
        payload.update({
            "sources_count": sources_count,
            "added_count": added_count,
            "total_unused": total_unused,
        })
    _write(_TOOLS_LOG, "tool_trend", payload)


def log_tool_weather(
    action: str,
    *,
    profile_id: str = "",
    city: str = "",
    temp_c: str = "",
    description: str = "",
    error: str = "",
) -> None:
    """写入 tools.log：天气感知工具操作详情。action: fetch"""
    _write(_TOOLS_LOG, "tool_weather", {
        "action": action,
        "profile_id": profile_id,
        "city": city,
        "temp_c": temp_c,
        "description": description,
        "error": error,
    })


def log_affinity_entry(entry: Dict[str, Any]) -> None:
    _write(_AFFINITY_LOG, "affinity", entry)
