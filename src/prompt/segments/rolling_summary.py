"""会话内滚动摘要 Segment — priority=87

注入滚动压缩摘要（最近 keep_turns 轮原文之前、已被压缩的部分）。
仅标明原对话范围；rolling_summary_enabled=False、无摘要、
或段在 prompt 设置里被禁用时静默跳过。
"""
import logging
from src.memory.rolling_blocks import day_span, load_blocks

from src.prompt.base import BuildContext, PromptSegment, SegmentResult
from src.prompt.registry import register

logger = logging.getLogger(__name__)


@register
class RollingSummarySegment(PromptSegment):
    segment_id = "rolling_summary"
    priority = 87
    label = "会话内滚动摘要"
    description = "注入对话较早部分的压缩摘要（窗口外旧对话）"
    is_core = False
    is_readonly = True
    requires = ("feature:memory",)
    default_trigger_mode = "always"
    inject_into = "chat"

    def build(self, ctx: BuildContext) -> SegmentResult:
        app = ctx.extras.get("app")
        if not app:
            return SegmentResult(fired=False)

        mgr = _get_manager(app, ctx)
        if not mgr or not mgr._cfg.get("rolling_summary_enabled"):
            return SegmentResult(fired=False)

        store = getattr(ctx.session, "conversation_store", None)
        data = mgr.rolling_data_for(store) if store is not None else mgr.rolling.get()
        if not data or not data.get("summary"):
            return SegmentResult(fired=False)

        blocks = load_blocks(data)
        coverage = ""
        if not data.get("merge_pending") and not any(b.get("dirty") for b in blocks):
            coverage = day_span(blocks, store, describe=True)
        coverage = coverage or "日期范围未知"
        content = (
            f"【早些时候的对话摘要】（原对话{coverage}，并非事件日期；"
            f"未注明日期的旧事不能推定为今天，可回查原话）\n{data['summary']}"
        )
        return SegmentResult(messages=[{"role": "system", "content": content}])


def _get_manager(app, ctx: BuildContext):
    managers = getattr(app.state, "memory_managers", {})
    return managers.get(ctx.session.profile_id)
