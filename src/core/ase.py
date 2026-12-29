"""ase.py — Active Speaking Engine (ASE)

Reads session.reflection_state.urgency and decides when the AI should
proactively send a message without any user input.

Key design principles:
    - Single cooldown concept: urgency-weighted (higher urgency = shorter wait)
    - Mode system: 5 predefined profiles (low/medium/high/game/focus)
    - No conditional branches on mode in the engine code — just reads mode params
    - heartbeat_speak() uses build_messages(); scene context goes into user message
    - Only saves the assistant response (no artificial user message in history)
    - Timer expiry NOT handled here — it has its own path via system_trigger

Cooldown formula:
    actual_cooldown = min_interval × (1 - urgency × 0.85)
    e.g., urgency=1.0 → cooldown=0; urgency=threshold → cooldown≈min_interval×0.7

All operations are best-effort: exceptions never crash the loop.
"""
from src.usage.context import attributed
from src.memory.v3.read_guard import background_read
import asyncio
import json
import logging
import os
import random
import time
from typing import Any, Dict, List, Optional

from src.config.prompt_loader import get_prompt, get_locale, get_raw, render

from src.llm.time_labels import without_time_labels
from src.prompt.registry import discover_segments

# ASE hint segments register via discovery; keep registration independent of
# whether the pipeline was imported first.
discover_segments()

logger = logging.getLogger(__name__)

_ASE_STATE_FILE = "ase_state.json"


def _ase_state_path(storage_root: str) -> str:
    return os.path.join(storage_root, _ASE_STATE_FILE)


def load_ase_state(storage_root: str) -> Dict[str, Any]:
    """Load persisted ASE state from disk; return empty dict on missing/error."""
    path = _ase_state_path(storage_root)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning("[ASE] load_ase_state failed (%s): %s", path, e)
        return {}


# 历史私有名保留为兼容别名（模块内部沿用）
_load_ase_state = load_ase_state


def _save_ase_state(storage_root: str, state: Dict[str, Any]) -> None:
    """Persist ASE state to disk (best-effort, atomic tmp+replace)."""
    path = _ase_state_path(storage_root)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        logger.warning("[ASE] save_ase_state failed (%s): %s", path, e)


def _get_reflection_config_for_profile(profile_id: str) -> Dict[str, Any]:
    """Load segment_overrides and custom_segments from profile reflection_config."""
    try:
        from src.config.profile_loader import load_profile_card
        card = load_profile_card(profile_id)
        ref = card.get("reflection_config") or {}
        return {
            "segment_overrides": ref.get("segment_overrides") or {},
            "custom_segments": ref.get("custom_segments") or [],
        }
    except Exception:
        return {"segment_overrides": {}, "custom_segments": []}


def _ase_segment_is_triggered(
    trigger_mode: str,
    trigger_param: float,
    hour: int,
    silent_seconds: float,
    hint_last_used: Dict[str, Any],
    segment_id: str,
    ase_cfg: Dict[str, Any],
    last_user_ts: Optional[float] = None,
) -> bool:
    """ASE 注入的触发判断。模式语义统一走 base.evaluate_trigger_mode；
    本函数只负责 ASE 侧状态（hint_last_used）与沉默期去重。"""
    from datetime import datetime

    from src.prompt.base import evaluate_trigger_mode

    now = time.time()
    today_str = datetime.now().strftime("%Y-%m-%d")
    last = hint_last_used.get(segment_id)
    numeric_last = last if isinstance(last, (int, float)) else None

    if trigger_mode == "first_after_silence":
        # 沉默后首条：仅在本轮沉默期内第一次 ASE 发言时触发（用户最后发言后沉默≥N分钟，且该段尚未在本轮触发过）
        if last_user_ts is None:
            return False
        if not evaluate_trigger_mode(trigger_mode, trigger_param,
                                     silence_minutes=silent_seconds / 60.0):
            return False
        if numeric_last is None:
            return True
        return numeric_last < last_user_ts

    if trigger_mode in ("every_n_turns", "first_turn_only"):
        # ASE 心跳没有用户轮次上下文，这两类视为始终可触发
        return True

    fired_today = None
    if trigger_mode == "once_per_day" and last is not None:
        fired_today = (datetime.fromtimestamp(last).strftime("%Y-%m-%d") == today_str
                       if numeric_last is not None else last == today_str)

    return evaluate_trigger_mode(
        trigger_mode, trigger_param,
        now=now, last_fired=numeric_last, fired_today=fired_today, current_hour=hour,
    )


def _build_ase_segment_list(profile_id: str) -> List[Dict[str, Any]]:
    """Build ASE injection list from unified segment registry + segments_config."""
    from src.prompt.registry import get_registered
    from src.prompt.base import targets_ase
    from src.prompt.segment_config import load_segment_config

    from src.prompt.segment_text import default_hint, hint_override
    locale = get_locale()
    seg_cfg = load_segment_config(profile_id)
    out = []

    for seg_cls in get_registered():
        if not targets_ase(seg_cls.inject_into):
            continue
        seg_id = seg_cls.segment_id
        meta = seg_cfg.get_meta(seg_id)
        if meta is not None and meta.enabled is False:
            continue
        # Content: use meta.content override, else DEFAULT_CONTENT from class
        content = hint_override(seg_cls, meta) or default_hint(seg_cls, locale).strip()
        if not content:
            continue
        trigger_mode = (meta.trigger_mode if meta and meta.trigger_mode else None) or seg_cls.default_trigger_mode
        trigger_param = (meta.trigger_param if meta and meta.trigger_param is not None else None)
        if trigger_param is None:
            trigger_param = seg_cls.default_trigger_param
        priority = (meta.priority if meta and meta.priority is not None else seg_cls.priority)
        out.append({
            "segment_id": seg_id,
            "content": content,
            "priority": priority,
            "trigger_mode": trigger_mode,
            "trigger_param": float(trigger_param),
        })

    # Custom segments targeting ase
    for c in seg_cfg.custom_segments:
        if not targets_ase(c.inject_into):
            continue
        content = (c.content or "").strip()
        if not content:
            continue
        out.append({
            "segment_id": c.segment_id,
            "content": content,
            "priority": c.priority,
            "trigger_mode": c.trigger_mode,
            "trigger_param": float(c.trigger_param),
        })
    return out


def _compute_ase_segment_injections(
    silent_seconds: float,
    profile_id: str,
    hint_last_used: Dict[str, Any],
    ase_cfg: Dict[str, Any],
    last_user_ts: Optional[float] = None,
) -> tuple:
    """按统一 trigger 规则计算本次要注入的段落内容与 used_ids。"""
    from datetime import datetime
    hour = datetime.now().hour
    segment_list = _build_ase_segment_list(profile_id)
    segment_list.sort(key=lambda x: x.get("priority", 50))
    texts = []
    used_ids = []
    for seg in segment_list:
        seg_id = seg["segment_id"]
        if not seg_id:
            continue
        triggered = _ase_segment_is_triggered(
            seg.get("trigger_mode", "always"),
            seg.get("trigger_param", 1.0),
            hour,
            silent_seconds,
            hint_last_used,
            seg_id,
            ase_cfg,
            last_user_ts=last_user_ts,
        )
        if not triggered:
            continue
        texts.append(seg["content"])
        used_ids.append(seg_id)
    return texts, used_ids


def _hint_last_used_after_speak(
    hint_last_used: Dict[str, Any],
    used_ids: List[str],
) -> Dict[str, Any]:
    """Return updated hint_last_used after injecting (存时间戳，供 cooldown/once_per_day 使用)."""
    result = dict(hint_last_used)
    now = time.time()
    for seg_id in used_ids:
        result[seg_id] = now
    return result


def _live_proactive_speech(state: dict, store) -> tuple[str, list[dict]]:
    """Resolve speech for prompts by message ID, never by a saved excerpt."""
    lookup = getattr(store, "get_memory_source_message", None)
    log = (state.get("proactive_log") or [])[-15:]
    last_content = ""
    live = []
    if not callable(lookup):
        return last_content, live
    for index, entry in enumerate(log):
        message_id = entry.get("message_id")
        if type(message_id) is not int or message_id <= 0:
            continue
        row = lookup(message_id)
        if not row or row.get("role") != "assistant" or row.get("generation_status") != "completed":
            continue
        excerpt = (row.get("content") or "").strip()[:500]
        if excerpt:
            live.append({**entry, "content_excerpt": excerpt})
            if index == len(log) - 1:
                last_content = excerpt
    return last_content, live


def get_ase_context_for_reflection(storage_root: str, store) -> Dict[str, Any]:
    """Return read-only ASE context for ReflectionEngine (last speak time/content, optional counts)."""
    state = _load_ase_state(storage_root)
    last_speak_time = state.get("last_speak_time")
    now = time.time()
    seconds_since_last_speak = (now - last_speak_time) if last_speak_time else None
    timestamps_24h = state.get("timestamps_24h", [])
    cutoff = now - 86400
    count_24h = len([t for t in timestamps_24h if t > cutoff])
    last_content, log = _live_proactive_speech(state, store)
    return {
        "last_speak_time": last_speak_time,
        "seconds_since_last_speak": seconds_since_last_speak,
        "last_speak_content": last_content,
        "proactive_log": log,
        "consecutive_speaks": state.get("consecutive_speaks", 0),
        "count_24h": count_24h,
    }


def _get_time_ctx(hour: int, locale: str) -> str:
    """Return locale-aware time period label for the given hour."""
    periods = get_raw("ase.time_periods") or {}
    mapping = [
        (range(5, 9),  "dawn"),
        (range(9, 12), "morning"),
        (range(12, 14), "midday"),
        (range(14, 18), "afternoon"),
        (range(18, 22), "evening"),
    ]
    for hr_range, key in mapping:
        if hour in hr_range:
            entry = periods.get(key, {})
            return entry.get(locale) or entry.get("zh") or key
    entry = periods.get("night", {})
    return entry.get(locale) or entry.get("zh") or ("night" if locale == "en" else "深夜")



# ── Silence replies ───────────────────────────────────────────────────────────
# The ASE prompts let the model answer with a bare silence marker such as "（静默）"
# or "(silence)" when nothing is worth saying. Such a reply must not be stored, shown
# or spoken, so it is detected before anything reaches the frontend.

_SILENCE_MARKERS = frozenset({"静默", "(静默)", "[静默]", "silence", "(silence)", "[silence]"})
_SILENCE_QUOTES = "\"'`“”‘’「」『』«»*"                            # ignored at either end
_SILENCE_TRAILING = _SILENCE_QUOTES + ".,!?;:。，、！？；：…~～"   # ignored at the end
_SILENCE_BRACKETS = str.maketrans({"（": "(", "）": ")", "【": "[", "】": "]"})


def _fold_for_silence_match(text: str) -> str:
    """Case-fold, drop all whitespace and map full-width brackets to ASCII."""
    return "".join((text or "").casefold().split()).translate(_SILENCE_BRACKETS)


def is_silence_reply(text: str) -> bool:
    """Return True if the whole reply is a silence marker and nothing else.

    Whitespace, surrounding quotes and trailing punctuation are ignored and the match
    is case-insensitive, so "（静默）", "「（静默）」" and "(Silence)." all qualify.
    A reply that merely contains the word alongside other text does not.
    """
    core = _fold_for_silence_match(text).lstrip(_SILENCE_QUOTES).rstrip(_SILENCE_TRAILING)
    return core in _SILENCE_MARKERS


def could_become_silence_reply(prefix: str) -> bool:
    """Return True while a partially streamed reply may still turn out to be silence.

    True when some continuation of ``prefix`` would satisfy is_silence_reply(); in
    particular every prefix of a silence reply returns True. Used to hold streamed
    tokens back until the reply can no longer be silence. Ordinary replies are
    released within their first few characters.
    """
    head = _fold_for_silence_match(prefix).lstrip(_SILENCE_QUOTES)
    for marker in _SILENCE_MARKERS:
        if marker.startswith(head):
            return True
        if head.startswith(marker) and not head[len(marker):].strip(_SILENCE_TRAILING):
            return True
    return False


# Providers put this string into the stream instead of raising when a request fails.
_LLM_ERROR_PREFIX = "[LLM Error:"


def could_be_llm_error(prefix: str) -> bool:
    """Return True while a streamed reply may be, or already is, a provider error string."""
    head = (prefix or "").lstrip()
    return _LLM_ERROR_PREFIX.startswith(head) or head.startswith(_LLM_ERROR_PREFIX)


class AseEngine:
    """Background asyncio task that periodically checks if ASE should speak."""

    def __init__(self, app):
        self._app = app
        # Per-profile runtime state
        # {profile_id: {"last_speak_time": float, "timestamps_24h": [float, ...]}}
        self._state: Dict[str, Dict[str, Any]] = {}
        self._tasks: Dict[str, asyncio.Task] = {}  # one loop task per session

    async def start(self):
        """Start per-session check loops for all loaded sessions."""
        sm = self._app.state.session_manager
        for session in sm.list_sessions():
            # Restore persisted ASE state (24h timestamps, last speak time, etc.)
            saved = _load_ase_state(session.storage_root)
            if saved:
                self._state[session.profile_id] = saved
                logger.debug("[ASE] restored state for profile=%s", session.profile_id)
            self._start_session_loop(session)
        ase_cfg = self._app.state.config.get_ase_config()
        logger.info(
            "[ASE] engine started for %d session(s) (mode=%s)",
            len(sm.list_sessions()),
            ase_cfg.get("mode", "medium"),
        )

    def _start_session_loop(self, session):
        """Start a dedicated check loop for one session."""
        sid = session.id
        if sid in self._tasks and not self._tasks[sid].done():
            return
        task = asyncio.create_task(
            self._session_loop(session),
            name=f"ase_{sid}",
        )
        self._tasks[sid] = task

    async def stop(self):
        """Cancel all running loops."""
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._tasks.clear()
        logger.info("[ASE] engine stopped")

    async def stop_session(self, session_id: str):
        """Cancel the per-session ASE loop (best-effort)."""
        try:
            task = self._tasks.get(session_id)
        except Exception:
            task = None
        if not task:
            return
        if task.done():
            # Ensure removal even if already done.
            self._tasks.pop(session_id, None)
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            self._tasks.pop(session_id, None)

    async def _session_loop(self, session):
        """Per-session check loop."""
        app = self._app

        # Initial delay to stagger sessions and let reflection run first
        await asyncio.sleep(30)

        while True:
            try:
                ase_cfg = app.state.config.get_ase_config()

                if not ase_cfg.get("enabled"):
                    logger.debug("[ASE] disabled, sleeping 60s...")
                    await asyncio.sleep(60)
                    continue

                mode_name = getattr(session, "ase_mode", "medium")
                # Fall back to config default if session hasn't been explicitly set
                if mode_name == "medium":
                    mode_name = ase_cfg.get("mode", "medium")

                modes = ase_cfg.get("modes", {})
                mode_cfg = modes.get(mode_name, modes.get("medium", {}))

                check_interval = int(mode_cfg.get("check_interval", 300))

                # 只对当前活跃 session 检查主动发言，切换走后立即静止
                current = app.state.session_manager.get_current()
                if not current or current.id != session.id:
                    await asyncio.sleep(check_interval)
                    continue
                # Session 对象可能已被替换（编辑人格保存 / 重新勾选「加载到聊天」都会
                # 用 add_session/load_session 覆盖同 id 的 session）。必须切换到 live
                # 对象，否则读到的是旧对象的 reflection_state——urgency 永远 0，
                # ASE 永远 low_urgency 跳过，而状态面板读新对象显示一切正常。
                session = current
                # 人格级别覆盖：该人格单独关闭了 ASE 则跳过
                try:
                    from src.config.effective_config import get_effective_engine_config
                    eff = get_effective_engine_config(app, session.profile_id, "ase")
                    if not eff.get("enabled", True):
                        await asyncio.sleep(check_interval)
                        continue
                except Exception:
                    pass

                # Track last check time for UI next_check_in display (in-memory only)
                profile_state = self._state.setdefault(session.profile_id, {})
                now = time.time()
                profile_state["last_check_time"] = now
                await self._check_speak(session, ase_cfg, mode_name, mode_cfg)

                # 自适应睡眠：在「可能可以发言」的时间点附近醒来，其余时间睡满 check_interval
                global_last = getattr(app.state, "last_user_message_time", 0.0)
                effective_last = max(session.last_user_message_time, global_last)
                silent_seconds = now - effective_last
                min_silent = float(mode_cfg.get("min_silent_seconds", 300))
                silence_remaining = max(0.0, min_silent - silent_seconds)
                # 窗口未开：在开窗时刻附近醒来；窗口已开：按正常节奏 check_interval 检查
                # （此前窗口已开时 max(1.0, 0) 退化成 1 秒忙循环，刷爆 ase.log）
                if silence_remaining > 0:
                    sleep_secs = min(check_interval, max(1.0, silence_remaining))
                else:
                    sleep_secs = check_interval
                profile_state["next_check_at"] = time.time() + sleep_secs
                profile_state["this_round_sleep_secs"] = sleep_secs
                _save_ase_state(session.storage_root, profile_state)
                await asyncio.sleep(sleep_secs)

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("[ASE] session=%s loop error: %s", session.id, e)
                try:
                    await asyncio.sleep(check_interval)
                except NameError:
                    await asyncio.sleep(300)

    async def _check_speak(
        self,
        session,
        ase_cfg: Dict,
        mode_name: str,
        mode_cfg: Dict,
    ):
        """Decide whether to speak proactively for this session."""
        from src.utils.debug_logger import log_ase_check

        # ── Always-first: reset consecutive count if user replied since last speak ──
        # Must run before any gate so the reset persists even when gates block.
        profile_state = self._state.setdefault(session.profile_id, {})
        last_speak_t = profile_state.get("last_speak_time", 0)
        if session.last_user_message_time > last_speak_t and profile_state.get("consecutive_speaks", 0) > 0:
            profile_state["consecutive_speaks"] = 0
            _save_ase_state(session.storage_root, profile_state)
            logger.debug("[ASE] consecutive_speaks reset (user replied) session=%s", session.id)

        reflection_state = getattr(session, "reflection_state", None)
        urgency = reflection_state.get("urgency", 0.0) if reflection_state else 0.0
        threshold = float(mode_cfg.get("urgency_threshold", 0.35))
        min_silent = float(mode_cfg.get("min_silent_seconds", 300))
        # 跨 session 沉默检测：取当前 session 与全局最后活动时间的较大值
        # 防止用户切换人物卡后，旧 session 误以为用户沉默而触发主动发言
        global_last = getattr(self._app.state, "last_user_message_time", 0.0)
        effective_last = max(session.last_user_message_time, global_last)
        silent_seconds = time.time() - effective_last
        cooldown_required = 0.0
        cooldown_elapsed = 0.0

        # ── Gate 1: urgency below threshold ──────────────────────────────────
        if not reflection_state or urgency < threshold:
            log_ase_check(
                session_id=session.id,
                mode=mode_name,
                urgency=urgency,
                threshold=threshold,
                silent_seconds=silent_seconds,
                decision="skip",
                skip_reason="low_urgency",
            )
            return

        # ── Gate 2: user must be silent long enough ───────────────────────────
        if silent_seconds < min_silent:
            log_ase_check(
                session_id=session.id,
                mode=mode_name,
                urgency=urgency,
                threshold=threshold,
                silent_seconds=silent_seconds,
                decision="skip",
                skip_reason="not_silent",
            )
            return

        # ── Gate 3: cooldown check ────────────────────────────────────────────
        last_speak = profile_state.get("last_speak_time")
        min_interval = float(mode_cfg.get("min_interval", 600))

        if last_speak:
            cooldown_elapsed = time.time() - last_speak
            # urgency=1.0 → cooldown=0; urgency=threshold → cooldown≈min_interval×0.7
            cooldown_required = min_interval * (1.0 - urgency * 0.85)
            if cooldown_elapsed < cooldown_required:
                log_ase_check(
                    session_id=session.id,
                    mode=mode_name,
                    urgency=urgency,
                    threshold=threshold,
                    silent_seconds=silent_seconds,
                    decision="skip",
                    skip_reason="cooldown",
                    cooldown_required=cooldown_required,
                    cooldown_elapsed=cooldown_elapsed,
                )
                return

        # ── Gate 4: 24h hard cap ──────────────────────────────────────────────
        max_24h = int(mode_cfg.get("max_per_24h", 15))
        if self._count_24h(session.profile_id) >= max_24h:
            log_ase_check(
                session_id=session.id,
                mode=mode_name,
                urgency=urgency,
                threshold=threshold,
                silent_seconds=silent_seconds,
                decision="skip",
                skip_reason="24h_limit",
            )
            return

        # ── Gate 5: consecutive speaks without user response ──────────────────
        max_consec = mode_cfg.get("max_consecutive_without_response")
        if max_consec is not None and int(max_consec) > 0:
            consecutive = profile_state.get("consecutive_speaks", 0)
            if consecutive >= int(max_consec):
                log_ase_check(
                    session_id=session.id,
                    mode=mode_name,
                    urgency=urgency,
                    threshold=threshold,
                    silent_seconds=silent_seconds,
                    decision="skip",
                    skip_reason="max_consecutive",
                )
                return

        # ── Gate 6: 不与正常对话回复同时进行，避免两条回复合并成一条 ─────────
        streaming_set = getattr(self._app.state, "chat_streaming_sessions", None)
        if streaming_set and session.id in streaming_set:
            log_ase_check(
                session_id=session.id,
                mode=mode_name,
                urgency=urgency,
                threshold=threshold,
                silent_seconds=silent_seconds,
                decision="skip",
                skip_reason="chat_streaming",
            )
            return

        # ── All gates passed — log and speak ─────────────────────────────────
        log_ase_check(
            session_id=session.id,
            mode=mode_name,
            urgency=urgency,
            threshold=threshold,
            silent_seconds=silent_seconds,
            decision="speak",
            skip_reason="",
            cooldown_required=cooldown_required,
            cooldown_elapsed=cooldown_elapsed,
        )

        await self._speak(session, reflection_state, mode_name, mode_cfg)

    def _resolve_chosen_topic(self, session) -> Optional[Dict[str, Any]]:
        """读自省选定的 chosen_topic，按 TTL 校验后 resolve 出完整新鲜素材。

        返回 dict（含 material/angle/framing_hint/source_id/item_id 及内部 _source/_tctx），
        无 chosen_topic / 已过期 / resolve 失败 / 来源被禁用时返回 None（ASE 走兜底）。
        """
        rs = getattr(session, "reflection_state", None) or {}
        chosen = rs.get("chosen_topic")
        if not chosen:
            return None

        app = self._app
        try:
            from src.config.effective_config import get_effective_topic_discovery_config
            td_cfg = get_effective_topic_discovery_config(app, session.profile_id)
        except Exception:
            td_cfg = {}
        if not td_cfg.get("enabled", True):
            return None

        ttl = float(td_cfg.get("chosen_topic_ttl", 1800))
        if ttl > 0 and (time.time() - float(chosen.get("picked_at", 0) or 0)) > ttl:
            logger.debug("[ASE] chosen_topic 已过期，走兜底 session=%s", session.id)
            return None

        source_id = chosen.get("source", "")
        item_id = chosen.get("item_id", "")
        if not source_id or not item_id:
            return None

        from src.core.topics import get_source
        from src.core.topics.base import TopicSourceContext
        from src.prompt.segments.reflection.topic_candidates import recently_used_refs

        src = get_source(source_id)
        if src is None:
            return None
        # 来源在 pick 之后被禁用 → 兜底
        src_entry = (td_cfg.get("sources") or {}).get(source_id) or {}
        if not src_entry.get("enabled", src.enabled_by_default):
            return None

        # profile 卡 + 情绪状态（部分来源 resolve 需要）
        from src.config.profile_loader import load_profile_card
        profile = load_profile_card(session.profile_id)
        emotion = None
        try:
            epath = os.path.join(session.storage_root, "emotion_state.json")
            if os.path.exists(epath):
                with open(epath, encoding="utf-8") as f:
                    emotion = json.load(f)
        except Exception:
            pass
        mm = None
        try:
            mm = getattr(app.state, "memory_managers", {}).get(session.profile_id)
        except Exception:
            pass

        tctx = TopicSourceContext(
            locale=get_locale(),
            profile_id=session.profile_id,
            storage_root=session.storage_root,
            profile=profile,
            config=td_cfg,
            recently_used=recently_used_refs(session.storage_root, td_cfg.get("recent_used_window", 10)),
            reflection_thought=rs.get("thought", ""),
            emotion=emotion,
            memory_manager=mm,
            session=session,
            app=app,
        )
        try:
            material = src.resolve(item_id, tctx)
        except Exception as e:
            logger.debug("[ASE] chosen_topic resolve 失败 (%s:%s): %s", source_id, item_id, e)
            return None
        if material is None:
            logger.debug("[ASE] chosen_topic resolve 返回 None，走兜底 (%s:%s)", source_id, item_id)
            return None

        return {
            "source_id": source_id,
            "item_id": item_id,
            "material": material.material,
            "evidence": material.meta.get("evidence") if source_id == "web_research" else None,
            "_source": src,
            "_tctx": tctx,
        }

    @attributed("proactive", lambda self, session, *a, **kw: session.profile_id)
    @background_read
    async def _speak(
        self,
        session,
        reflection_state: Dict,
        mode_name: str,
        mode_cfg: Dict,
        *,
        memory_valid=None,
    ):
        """Execute heartbeat_speak: build messages, call LLM, broadcast, save."""
        from src.agent.chat_routing import ProviderStreamError, speech_only
        from src.core.broadcast import broadcast
        from src.core.topics.speech import TopicSpeech
        from src.prompt.pipeline import build_messages
        from src.llm.registry import get_provider
        from src.utils.debug_logger import (
            log_ase_check, log_ase_speak, log_ase_error, log_llm_call, log_llm_response,
        )

        app = self._app
        config = app.state.config
        ase_cfg = config.get_ase_config()
        runtime = getattr(app.state, "agent_runtime", None)
        autonomy = getattr(runtime, "autonomy", None)
        manager = getattr(app.state, "session_manager", None)
        view_revision = getattr(manager, "view_revision", 0)
        group_revision = getattr(autonomy, "view_revision", 0)
        revision = getattr(getattr(runtime, "store", None), "revision", None)
        history_changing = getattr(runtime, "history_changing", None)
        history_revision = revision(session.profile_id) if callable(revision) else None
        from src.core.session import chat_context
        context = chat_context(app, session)
        if context is None:
            return

        def last_activity():
            return max(getattr(session, "last_user_message_time", 0) or 0,
                       getattr(app.state, "last_user_message_time", 0.0))

        last_activity_at_start = last_activity()

        get_recent = getattr(session.conversation_store, "get_recent", None)
        if callable(get_recent):
            # A proactive turn has no result from the delegated task. Wait for a
            # proper reply or a newer user turn instead of answering from speculation.
            answered_runs = set()
            for row in reversed(get_recent(4)):
                run_id = row.get("agent_run_id")
                if row["role"] == "user":
                    if run_id and run_id not in answered_runs:
                        logger.info("[ASE] session=%s waiting for a delegated chat reply", session.id)
                        return
                    break
                if run_id and row.get("generation_status") == "completed":
                    answered_runs.add(run_id)

        def turn_valid():
            if memory_valid and not memory_valid(chunk=True):
                return False
            return (chat_context(app, session) == context
                    and getattr(manager, "view_revision", 0) == view_revision
                    and getattr(autonomy, "view_revision", 0) == group_revision
                    and not getattr(autonomy, "group_view", False)
                    and (not callable(history_changing) or not history_changing(session.profile_id))
                    and (history_revision is None or revision(session.profile_id) == history_revision)
                    and last_activity() <= last_activity_at_start
                    and session.id not in getattr(app.state, "chat_streaming_sessions", set()))

        # ── Optional VLM screenshot ───────────────────────────────────────────
        from src.core.screen_observation import as_context, observer, screen_mode
        vlm_description = ""
        scene = None
        policy = screen_mode(app)
        if policy == "smart":
            scene = await observer(app).observe(session, valid=turn_valid)
            vlm_description = as_context(scene)
        elif policy == "legacy":
            if ase_cfg.get("vlm_mode") == "always" or random.random() < 0.4:
                vlm_description = await self._request_screenshot_and_describe(session)
            else:
                observer(app).legacy_event(session, "skipped")
        if vlm_description:
            from src.usage.context import exclude_diagnostics
            exclude_diagnostics()
        if not turn_valid():
            return

        # ── Message config (game mode can override) ───────────────────────────
        from src.config.effective_config import get_effective_max_history_turns
        msg_cfg = mode_cfg.get("message_config") or {}
        n_history = int(msg_cfg.get("n_history_turns") or get_effective_max_history_turns(app, session.profile_id))
        max_facts = msg_cfg.get("max_facts_in_prompt")  # None = use global default
        extra_behavior = (msg_cfg.get("extra_behavior") or "").strip()
        if not extra_behavior:
            from src.config.prompt_loader import get_dict, get_locale
            _eb_section = get_dict(f"ase.mode_extra_behavior", locale=get_locale())
            extra_behavior = (_eb_section.get(mode_name) or "").strip()

        # ── Heartbeat context injected into system message ────────────────────
        reflection_state["_check_time"] = time.time()
        profile_state = self._state.get(session.profile_id, {})
        last_ase_content, live_speech = _live_proactive_speech(profile_state, session.conversation_store)
        last_speak_time = profile_state.get("last_speak_time")
        last_user_ts = getattr(session, "last_user_message_time", None)
        if last_user_ts is None and hasattr(session, "conversation_store") and session.conversation_store:
            user_name = getattr(getattr(self._app, "state", None) and getattr(self._app.state, "config", None), "user_name", "用户") or "用户"
            last_user_ts = session.conversation_store.last_user_message_time(user_name)
        if last_speak_time is not None and last_user_ts is not None and last_user_ts > last_speak_time:
            last_ase_content = ""
        # Deduplicate what was actually spoken, not only the reflection's planned
        # topic anchor. Fallback speech has no source/item ID and otherwise
        # bypasses topic-source dedup entirely.
        recent_proactive = [entry["content_excerpt"] for entry in live_speech[-5:]]

        from datetime import datetime as _dt
        now = time.time()
        ref_cfg = _get_reflection_config_for_profile(session.profile_id)
        global_last = getattr(app.state, "last_user_message_time", 0.0)
        effective_last = max(last_user_ts or 0, global_last)
        silent_seconds = now - effective_last

        # 情境段落（内置 + 自定义，统一按 trigger_mode/trigger_param 与人格 Prompt 一致）
        ase_state = _load_ase_state(session.storage_root)
        hint_last_used = ase_state.get("hint_last_used") or {}
        last_user_ts_float = (last_user_ts if isinstance(last_user_ts, (int, float)) else None)
        segment_texts, injected_builtin_ids = _compute_ase_segment_injections(
            silent_seconds, session.profile_id, hint_last_used, ase_cfg,
            last_user_ts=last_user_ts_float,
        )
        greeting_hint = "\n".join(segment_texts) if segment_texts else ""

        # extra_system: only per-mode extra_behavior (behavioral guidance is now a segment)
        extra_system = extra_behavior or ""

        # 主动话题发现：解析自省选定的话题，开口前现拉完整新鲜素材
        chosen_topic = self._resolve_chosen_topic(session)
        discovery = (chosen_topic or {}).get("evidence")
        if discovery:
            # The grounded speaker uses its own source contract, not local topic markers.
            chosen_topic = None
        elif ((reflection_state or {}).get("chosen_topic") or {}).get("source") == "web_research":
            return

        # ── Build messages ────────────────────────────────────────────────────
        store = session.conversation_store

        # Ensure MemoryManager exists so memory segments can access it
        # （复用 memory API 的工厂：旧实现 MemoryManager(profile_id, mem_cfg) 参数错位，
        #   mem_cfg 被当成 storage_root，记忆段落静默失效）
        try:
            from src.api.memory import get_or_create_manager_for_session
            get_or_create_manager_for_session(app, session)
        except Exception:
            pass

        preset = config.get_active_llm_preset()
        from src.llm.registry import preset_config_missing
        if preset_config_missing(preset):
            logger.warning("[ASE] LLM not configured, skipping speak")
            return

        messages = build_messages(
            session,
            "",  # empty user_msg — scene context injected via ase_scene_context segment
            store,
            n_history_turns=n_history,
            preset=preset,
            app=app,
            extra_system=extra_system,
            max_facts_override=max_facts,
            pipeline_mode="ase",
            extra_context={
                "ase_vlm_description": vlm_description,
                "ase_screen_historical": bool(scene and scene.get("status") != "confirmed"),
                "ase_last_content": last_ase_content,
                "ase_recent_proactive": recent_proactive,
                "ase_greeting_hint": greeting_hint,
                "ase_chosen_topic": chosen_topic,
                "ase_silent_seconds": silent_seconds,
                "ase_grounded_topics": True,
                "ase_thought": (reflection_state or {}).get("thought", ""),
            },
        )

        # Remove empty user messages (if pipeline produced any before scene context)
        messages = [
            m for m in messages
            if not (m["role"] == "user" and not m["content"].strip())
        ]

        research_topic = {}
        research_turn = False

        def research_valid():
            if not (turn_valid() and autonomy and autonomy.research_enabled(session)):
                return False
            if discovery:
                live = runtime.store.pending_discovery(session.profile_id, discovery["run_id"])
                return bool(live and live["run_id"] == discovery["run_id"])
            return True

        # A deferred discovery must not trigger a second search merely
        # because a different topic won the next reflection.
        pending_lookup = getattr(getattr(runtime, "store", None), "pending_discovery", None)
        pending = bool(not discovery and callable(pending_lookup) and pending_lookup(session.profile_id))
        llm = get_provider(preset)
        gen_kwargs = {
            k: preset.get(k)
            for k in ("temperature", "top_p", "presence_penalty", "frequency_penalty")
            if preset.get(k) is not None
        }
        log_llm_call(
            messages=messages,
            model=preset.get("model", ""),
            gen_kwargs=gen_kwargs,
            session_id=session.id,
        )

        # ── Stream generation + broadcast ─────────────────────────────────────
        t0 = time.time()
        full_response = ""
        vlm_used = bool(vlm_description)
        try:
            # Hold tokens back while the reply could still be a bare silence marker or a provider
            # error string: the frontend renders tokens as they arrive and starts TTS on "done",
            # so neither may ever be pushed. Ordinary replies are released after a few characters.
            holding = True
            late_error = ""
            if memory_valid and not memory_valid():
                return
            if discovery:
                from src.core.proactive_research import stream_grounded_reply
                from src.prompt.segments.reflection.topic_candidates import recently_used_refs
                if not research_valid():
                    return
                recent = recently_used_refs(session.storage_root, 10)
                research_turn = True
                tokens = stream_grounded_reply(llm, messages, discovery, research_valid, recent, research_topic)
            elif not pending and research_valid():
                from src.core.proactive_research import stream_reply
                from src.prompt.segments.reflection.topic_candidates import recently_used_refs

                recent = recently_used_refs(session.storage_root, 10)
                research_turn = True
                if not hasattr(session, "_deferred_research"):
                    session._deferred_research = {}
                tokens = stream_reply(llm, messages, lambda query: autonomy.research(session, query, now),
                                      research_valid, recent, research_topic,
                                      catalog=getattr(autonomy, "public_topics", None),
                                      fallback=ase_cfg.get("research_fallback", "personal"),
                                      deferred=session._deferred_research)
            else:
                tokens = without_time_labels(llm.stream_chat(messages))
            speech = TopicSpeech()
            visible_tokens = speech.visible(tokens) if chosen_topic else tokens
            async for token in speech_only(visible_tokens):
                if not turn_valid():
                    if not holding:
                        await broadcast.push(session.id, {"type": "proactive_stream_discard"})
                    return
                if not holding and token.lstrip().startswith(_LLM_ERROR_PREFIX):
                    late_error = token
                    await broadcast.push(session.id, {"type": "proactive_stream_discard"})
                    break
                full_response += token
                if holding:
                    if could_become_silence_reply(full_response) or could_be_llm_error(full_response):
                        continue
                    holding = False
                    token = full_response
                await broadcast.push(session.id, {"token": token, "done": False})

            # A proposal is not a receipt. Unmarked speech never opens a
            # review, consumes the source or starts its cooldown.
            if not speech.used or research_topic:
                chosen_topic = None
            invalid_source = False
            if chosen_topic and chosen_topic["source_id"] in ("conversation_recall", "user_todo_review", "project", "user_life"):
                current = self._resolve_chosen_topic(session)
                invalid_source = not current or any(
                    current[key] != chosen_topic[key] for key in ("source_id", "item_id", "material")
                )
            if not turn_valid() or invalid_source or (research_topic and not research_valid()):
                if not holding:
                    await broadcast.push(session.id, {"type": "proactive_stream_discard"})
                return
            raw_response = full_response
            full_response = full_response.replace("**", "").strip()

            is_llm_error = bool(late_error) or (holding and full_response.startswith(_LLM_ERROR_PREFIX))
            if is_llm_error or (holding and (not full_response or is_silence_reply(full_response))):
                # The model chose not to speak, returned nothing, or the request failed. Nothing
                # is stored, broadcast or spoken, and no proactive counter, cooldown or segment
                # trigger is updated. As with a low-urgency skip, the loop simply waits for its
                # next check. Urgency is cleared, as after a real speak, so that check does not
                # call the model again on the same reflection state (and a failing provider is not
                # retried on every check); the next reflection sets it afresh.
                if is_llm_error:
                    skip_reason = "llm_error"
                    log_ase_error(session_id=session.id, error=(late_error or full_response)[:500])
                else:
                    skip_reason = "silence_reply" if full_response else "empty_reply"
                log_llm_response(
                    session_id=session.id,
                    response=raw_response,
                    model=preset.get("model", ""),
                )
                log_ase_check(
                    session_id=session.id,
                    mode=mode_name,
                    urgency=reflection_state.get("urgency", 0.0),
                    threshold=float(mode_cfg.get("urgency_threshold", 0.35)),
                    silent_seconds=silent_seconds,
                    decision="skip",
                    skip_reason=skip_reason,
                )
                logger.info(
                    "[ASE] session=%s model chose not to speak (%s); nothing sent or stored",
                    session.id, skip_reason,
                )
                if session.reflection_state:
                    session.reflection_state["urgency"] = 0.0
                    session.save_runtime_state()
                return

            if holding:
                # The whole reply was held back and turned out not to be silence: send it now.
                await broadcast.push(session.id, {"token": raw_response, "done": False})

            # Save only the assistant response (no user trigger message)
            if research_topic:
                run_id = research_topic["run_id"]
                assistant_message_id = store.append("assistant", full_response, sender=session.display_name or "",
                                                    agent_run_id=run_id)
                try:
                    runtime.store.bind_messages(run_id, assistant_message_id=assistant_message_id)
                except Exception:
                    logger.warning("[ASE] Could not attach research task to proactive message")
                if discovery:
                    try:
                        runtime.store.forget_discovery(session.profile_id, run_id)
                    except Exception:
                        logger.warning("[ASE] discovery cleanup failed")
                chosen_topic = research_topic
            else:
                run_id = None
                assistant_message_id = store.append("assistant", full_response, sender=session.display_name or "")
            notice = {"message_id": assistant_message_id, "timestamp": time.time()}
            session.last_proactive_message = notice

            await broadcast.push(session.id, {
                "type": "new_message",
                "message_id": assistant_message_id,
                "role": "assistant",
                "content": full_response,
                "timestamp": time.time(),
                "client_id": "",
                "sender": session.display_name or "",
                **({"agent_run_id":run_id} if run_id else {}),
            })
            await broadcast.push(session.id, {
                "token": "", "done": True,
                "message_id": assistant_message_id, "message_role": "assistant",
            })

            duration_ms = int((time.time() - t0) * 1000)
            log_llm_response(
                session_id=session.id,
                response=full_response,
                model=preset.get("model", ""),
            )
            log_ase_speak(
                session_id=session.id,
                mode=mode_name,
                urgency=reflection_state.get("urgency", 0.0),
                vlm_used=vlm_used,
                vlm_description_len=len(vlm_description),
                response_chars=len(full_response),
                duration_ms=duration_ms,
            )
            logger.info(
                "[ASE] session=%s spoke (%d chars, vlm=%s)",
                session.id, len(full_response), vlm_used
            )

            # ── Update ASE state and persist ───────────────────────────────────
            state = self._state.setdefault(session.profile_id, {})
            state["last_speak_time"] = time.time()
            state.pop("last_speak_content", None)
            # 先按 24h 窗口裁剪再追加，否则过期时间戳会在磁盘上无限累积
            _now = time.time()
            _cutoff = _now - 86400
            state["timestamps_24h"] = [t for t in state.get("timestamps_24h", []) if t > _cutoff]
            state["timestamps_24h"].append(_now)
            state["consecutive_speaks"] = state.get("consecutive_speaks", 0) + 1
            if injected_builtin_ids:
                state["hint_last_used"] = _hint_last_used_after_speak(
                    state.get("hint_last_used") or {},
                    injected_builtin_ids,
                )
            # Deduplicate the actual message even when the proposed topic was declined.
            speak_reason = reflection_state.get("speak_reason", "none") if reflection_state else "none"
            topic_anchor = reflection_state.get("topic_anchor", "") if reflection_state else ""
            if reflection_state and reflection_state.get("chosen_topic") and (not chosen_topic or research_topic):
                speak_reason, topic_anchor = "none", ""
            log_entry = {
                "timestamp": time.time(),
                "message_id": assistant_message_id,
                "topic_anchor": topic_anchor[:80],
                "speak_reason": speak_reason,
                "urgency": reflection_state.get("urgency", 0.0) if reflection_state else 0.0,
            }
            # 主动话题发现：记录来源与条目 ID，供后续候选去重；并通知来源标记已用
            if chosen_topic:
                log_entry["source"] = chosen_topic["source_id"]
                log_entry["item_id"] = chosen_topic["item_id"]
                if chosen_topic["source_id"] == "web_research":
                    log_entry["speak_reason"] = "web_research"
                if chosen_topic["source_id"] == "conversation_recall":
                    from src.prompt.segments.reflection.topic_candidates import remember_recall_spoken

                    remember_recall_spoken(state, chosen_topic["item_id"], log_entry["timestamp"])
                if chosen_topic.get("_source"):
                    try:
                        chosen_topic["_source"].mark_used(
                            chosen_topic["item_id"], chosen_topic["_tctx"])
                    except Exception as e:
                        logger.debug("[ASE] topic mark_used 失败: %s", e)
            proactive_log = [
                {key: value for key, value in entry.items() if key != "content_excerpt"}
                for entry in state.get("proactive_log", [])
            ]
            proactive_log.append(log_entry)
            state["proactive_log"] = proactive_log[-15:]  # keep last 15
            _save_ase_state(session.storage_root, state)

            # Reset urgency and save the notification only after a real message exists.
            if session.reflection_state:
                session.reflection_state["urgency"] = 0.0
            session.save_runtime_state()
            await broadcast.push_all({"type": "proactive_message", "session_id": session.id, **notice})

            # Trigger TTS if enabled (fire-and-forget via broadcast already handles it)
            # The frontend SSE handler for "new_message" will initiate TTS if enabled

        except Exception as e:
            # A broken research handoff or fallback must not replay this turn on the next tick.
            if ((research_turn or isinstance(e, ProviderStreamError))
                    and session.reflection_state is reflection_state and reflection_state):
                session.reflection_state["urgency"] = 0.0
                session.save_runtime_state()
            logger.error("[ASE] session=%s speak error: %s", session.id, e)
            log_ase_error(session_id=session.id, error=str(e))
            try:
                if full_response:
                    await broadcast.push(session.id, {"type": "proactive_stream_discard"})
            except Exception:
                pass

    async def _request_screenshot_and_describe(self, session) -> str:
        """Request a screenshot from the frontend, wait, then call VLM."""
        from src.core.broadcast import broadcast

        app = self._app
        config = app.state.config
        vlm_cfg = config.get_vlm_config()
        preset = config.get_vlm_model_preset()
        from src.core.screen_observation import screen_mode, observer
        if screen_mode(app) != "legacy" or not preset or not preset.get("api_key"):
            return ""
        wait_secs = int(vlm_cfg.get("ase_wait_seconds", 3))

        service = observer(app)
        service.legacy_event(session, "checking")
        # Discard a response if the character or capture policy changes while waiting.
        manager = getattr(app.state, "session_manager", None)
        view = getattr(manager, "view_revision", None)
        def valid():
            return (screen_mode(app) == "legacy" and config.get_vlm_model_preset() is preset
                    and getattr(manager, "view_revision", None) == view
                    and (manager is None or manager.get_current() is session))

        if not valid():
            return ""
        session.last_screenshot_b64 = None

        # Ask frontend to take a screenshot
        await broadcast.push(session.id, {"type": "heartbeat_screenshot_request"})
        logger.debug("[ASE] sent heartbeat_screenshot_request to session=%s", session.id)

        # Wait for frontend to capture and upload
        await asyncio.sleep(wait_secs)

        b64 = getattr(session, "last_screenshot_b64", None)
        session.last_screenshot_b64 = None
        if not b64:
            service.legacy_event(session, "timeout")
            logger.debug("[ASE] no screenshot received within %ds, proceeding without VLM", wait_secs)
            return ""

        # Describe the screenshot
        try:
            if not valid():
                return ""
            from src.api.vlm import _call_vlm
            service.legacy_event(session, "recognizing")
            from src.usage.context import diagnostic_scope
            with diagnostic_scope(exclude=True):
                description = await _call_vlm(preset, b64, session_id=session.id)
            if not valid():
                return ""
            service.legacy_event(session, "fresh" if description else "failed", description)
            return description
        except Exception as e:
            service.legacy_event(session, "failed")
            logger.warning("[ASE] VLM call failed: %s", e)
            return ""

    def _count_24h(self, profile_id: str) -> int:
        """Count proactive speaks in the last 24 hours."""
        state = self._state.get(profile_id, {})
        timestamps = state.get("timestamps_24h", [])
        cutoff = time.time() - 86400
        # Prune old timestamps in-place
        recent = [t for t in timestamps if t > cutoff]
        state["timestamps_24h"] = recent
        return len(recent)
