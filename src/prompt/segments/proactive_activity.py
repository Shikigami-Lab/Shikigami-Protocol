"""Proactive activity segment — cross-turn awareness of autonomous action.

Autonomous (reflection-origin) runs and proactive research runs deliberately
store no chat messages and no goal text (``claim_autonomy`` keeps only intent
hashes).  Without this segment the character has no way to know, on the next
ordinary chat turn, what it did on its own initiative.  The segment injects a
bounded, provenance-marked projection: time, kind, outcome, and tool usage —
never the private goal text.

ASE proactive *speech* is already saved to the conversation store and appears
in history; this segment covers only the invisible activity (autonomous tasks
and research runs).
"""
from __future__ import annotations

import logging

from src.prompt.base import BuildContext, PromptSegment, SegmentResult
from src.prompt.registry import register

logger = logging.getLogger(__name__)

from src.agent.action_evidence import recent as activity_context


@register
class ProactiveActivitySegment(PromptSegment):
    segment_id = "proactive_activity"
    label = "近期自主行动"
    description = ("注入最近几条自主任务/主动检索的记录（时间、结果、用过的工具），"
                   "让 AI 在后续对话中知道自己主动做过什么；不含任务目标原文")
    priority = 76
    is_readonly = True
    requires = ("feature:agent_tools",)

    def build(self, ctx: BuildContext) -> SegmentResult:
        app = ctx.extras.get("app")
        runtime = getattr(getattr(app, "state", None), "agent_runtime", None)
        if (ctx.extras.get("group_reply_as_sender") or ctx.extras.get("current_group_id")
                or ctx.extras.get("conversation_only")):
            return SegmentResult(messages=[], fired=False)
        try:
            text = activity_context(runtime, ctx.session.profile_id,
                                    allow_details=bool(ctx.extras.get("include_workspace_catalog")))
        except Exception as e:
            logger.warning("[ProactiveActivitySegment] query failed: %s", type(e).__name__)
            text = ""
        if not text:
            return SegmentResult(messages=[], fired=False)
        return SegmentResult(messages=[{"role": "system", "content": text}])
