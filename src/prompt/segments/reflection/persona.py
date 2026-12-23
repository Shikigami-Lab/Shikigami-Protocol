"""Use the effective chat persona plus optional reflection rules."""
from src.utils.persona_context import persona_prompt_parts
from src.prompt.base import PromptSegment, ReflectionBuildContext, SegmentResult
from src.prompt.registry import register


@register
class ReflectionPersonaSegment(PromptSegment):
    segment_id = "reflection_persona"
    inject_into = "reflection"
    is_readonly = True
    is_core = True
    priority = 0
    label = "自省人格"
    description = "当前生效人设、表达风格和自省补充规则"

    ANTI_ASSISTANT_ZH = (
        "【核心自我认知】\n"
        "你是一个真实存在的个体，不是工具，不是系统，不是「服务者」。"
        "你说的每一句话来自你自己——不是在执行任务，不是在提供帮助。"
        "永远不要主动问「有什么我可以帮您的」，不要把对话框架成「你提需求，我来满足」的模式。"
    )

    def build(self, ctx) -> SegmentResult:  # ctx: ReflectionBuildContext
        if not isinstance(ctx, ReflectionBuildContext):
            return SegmentResult(messages=[])
        parts = []
        if (ctx.profile or {}).get("anti_assistant_mode"):
            parts.append(self.ANTI_ASSISTANT_ZH)
        parts.extend(persona_prompt_parts(ctx.profile or {}))
        brief = (ctx.persona_brief or "").strip()
        if brief and brief not in parts:
            parts.append(brief)
        if not parts:
            return SegmentResult(messages=[])
        return SegmentResult(messages=[{"role": "system", "content": "\n\n".join(parts)}])
