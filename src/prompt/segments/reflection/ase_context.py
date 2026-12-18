"""Give reflection verified speech times and counts for the current period of silence."""

import time
from datetime import datetime

from src.config.prompt_loader import get_locale
from src.prompt.base import PromptSegment, ReflectionBuildContext, SegmentResult
from src.prompt.registry import register


_RECENT_CHECK_IN_SECONDS = 6 * 3600


def _elapsed(timestamp: float, now: float, english: bool) -> str:
    hours, minutes = divmod(int((now - timestamp) // 60), 60)
    if english:
        return f"{hours}h {minutes}m ago"
    return f"{hours} 小时 {minutes} 分钟前" if hours else f"{minutes} 分钟前"


def _time_fact(timestamp, now: float, english: bool) -> str:
    if timestamp is None:
        return "no verified record" if english else "暂无可核实记录"
    stamp = datetime.fromtimestamp(timestamp).astimezone().isoformat(sep=" ", timespec="minutes")
    return f"{stamp} ({_elapsed(timestamp, now, english)})"


@register
class ReflectionAseContextSegment(PromptSegment):
    segment_id = "reflection_ase_context"
    inject_into = "reflection"
    is_readonly = True
    is_core = False
    priority = 60
    label = "上次ASE发言"
    description = "提供用户与角色最近发言的时间，以及本次沉默期间实际发生的主动发言"

    def build(self, ctx) -> SegmentResult:
        if not isinstance(ctx, ReflectionBuildContext) or ctx.ase_context is None:
            return SegmentResult(messages=[])

        now = time.time()
        english = (ctx.locale or get_locale()) == "en"
        last_user = ctx.last_user_message_time
        if type(last_user) not in (int, float) or not 0 < last_user <= now:
            last_user = None

        # The ASE context already resolves entries to completed messages that
        # still exist. A cached time or counter can outlive a deleted message.
        speeches = [entry for entry in ctx.ase_context.get("proactive_log", [])
                    if type(entry.get("timestamp")) in (int, float)
                    and 0 < entry["timestamp"] <= now]
        last_speech = max((entry["timestamp"] for entry in speeches), default=None)
        cutoff = now - _RECENT_CHECK_IN_SECONDS
        since_user = [entry for entry in speeches if last_user is not None and entry["timestamp"] > last_user]
        recent_check_ins = sum(
            entry["timestamp"] >= cutoff
            and entry.get("speak_reason", entry.get("reason")) == "silence_concern"
            and entry.get("source") != "user_todo_review"  # previously stored under silence_concern
            for entry in since_user
        )

        last_user_fact = _time_fact(last_user, now, english)
        last_speech_fact = _time_fact(last_speech, now, english)
        current_time = datetime.fromtimestamp(now).astimezone().isoformat(sep=" ", timespec="minutes")
        responded = None if last_user is None or last_speech is None else last_user > last_speech
        # The preserved speech history is bounded to the last 15 messages.
        count = f"{len(since_user)}+" if len(since_user) >= 15 else str(len(since_user))
        if english:
            response_fact = {True: "yes", False: "no", None: "unknown"}[responded]
            lines = [
                "[Your Proactive Speech]",
                f"Current time: {current_time}",
                f"Last user message: {last_user_fact}.",
                f"Last actual proactive message: {last_speech_fact}.",
                f"User spoke after your last proactive message: {response_fact}.",
            ]
            if last_user is not None:
                lines.extend([
                    f"Proactive messages since the user's last message: {count}.",
                    f"Silence check-ins in the last 6 hours since then: {recent_check_ins}.",
                ])
            if recent_check_ins >= 2:
                lines.append("If you would only check in about their silence again, lower urgency to 0.0–0.2.")
        else:
            response_fact = {True: "是", False: "否", None: "未知"}[responded]
            lines = [
                "【你的主动发言】",
                f"当前时间：{current_time}",
                f"用户上次发消息：{last_user_fact}。",
                f"你上次实际主动发言：{last_speech_fact}。",
                f"用户在你上次主动发言后说过话：{response_fact}。",
            ]
            if last_user is not None:
                lines.extend([
                    f"自用户上次发消息以来，你实际主动发言 {count} 次。",
                    f"其中最近 6 小时内因用户沉默而问候 {recent_check_ins} 次。",
                ])
            if recent_check_ins >= 2:
                lines.append("如果这次还是想因为用户沉默而问候，请将 urgency 压低至 0.0～0.2。")

        return SegmentResult(messages=[{"role": "system", "content": "\n".join(lines)}])
