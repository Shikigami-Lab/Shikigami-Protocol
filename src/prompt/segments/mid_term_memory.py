"""中期记忆 Segment（按天对话摘要）— priority=88

注入最近 3 天的对话摘要，同时展示对话日期和相对日期。
day_summary_enabled=False 时静默跳过。
"""
import logging
from datetime import date, datetime

from src.memory.recall import experience_links_by_day
from src.prompt.base import BuildContext, PromptSegment, SegmentResult
from src.prompt.registry import register

logger = logging.getLogger(__name__)


def _relative_date(date_str: str) -> str:
    """按日历日计算间隔，避免跨周和跨月的近似推断。"""
    try:
        target = datetime.strptime(date_str, "%Y-%m-%d").date()
    except Exception:
        return date_str
    today = date.today()
    diff = (today - target).days
    if diff < 0:
        return date_str
    if diff == 0:
        return "今天"
    if diff == 1:
        return "昨天"
    return f"{diff}天前"


@register
class MidTermMemorySegment(PromptSegment):
    segment_id = "mid_term_memory"
    priority = 88
    label = "中期记忆（对话摘要）"
    description = "注入最近几天的对话主题和情绪基调摘要"
    is_core = False
    requires = ("feature:memory",)
    default_trigger_mode = "always"

    def build(self, ctx: BuildContext) -> SegmentResult:
        app = ctx.extras.get("app")
        if not app:
            return SegmentResult(fired=False)

        mgr = _get_manager(app, ctx)
        from src.memory.v3.host import is_v3
        if not mgr or not (mgr._cfg.get("day_summary_enabled") or
                           (is_v3(mgr) and mgr._cfg.get("v3_diary_enabled"))):
            return SegmentResult(fired=False)

        if is_v3(mgr):
            from src.memory.recall_service import journal_context
            content = journal_context(ctx, mgr)
            if not content:
                return SegmentResult(fired=False)
            return SegmentResult(messages=[{"role": "system", "content": content}])
        from src.memory.timeline_query import enabled
        if enabled(mgr._cfg) and not (ctx.extras.get("ase_grounded_topics") or ctx.extras.get("current_group_id")):
            if not mgr._cfg.get("enabled"):
                return SegmentResult(fired=False)
            from src.memory.recall_service import journal_context
            content = journal_context(ctx, mgr)
            if not content:
                return SegmentResult(fired=False)
            return SegmentResult(messages=[{"role":"system", "content":content}])
        summaries = mgr.day_store.get_recent(n=3)
        if not summaries:
            return SegmentResult(fired=False)

        experiences = ctx.extras.get("recalled_experiences") or ()
        links = experience_links_by_day(experiences)
        lines = []
        for summary in summaries:
            day = summary.get("date", "")
            label = _relative_date(day)
            text = summary.get("summary", "")
            linked = links.get(day, set()) | set(summary.get("experience_ids") or ())
            for fact in experiences:
                if fact.id in linked and fact.content in text:
                    text = text.replace(fact.content, "（相关经历已在上文）")
            heading = day if label == day else f"{day}（{label}）"
            body = "\n".join(f"  {part}" for part in text.splitlines() if part.strip())
            lines.append(f"- {heading} 的对话：\n{body}")

        content = "【近期对话回顾】\n" + "\n".join(lines)
        return SegmentResult(messages=[{"role": "system", "content": content}])


def _get_manager(app, ctx: BuildContext):
    managers = getattr(app.state, "memory_managers", {})
    return managers.get(ctx.session.profile_id)
