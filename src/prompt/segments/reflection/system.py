"""Mandatory reflection framing with a separately editable system instruction."""
from src.config.reflection_prompt import resolve, system_text
from src.prompt.base import PromptSegment, SegmentResult
from src.prompt.registry import register


@register
class ReflectionSystemSegment(PromptSegment):
    segment_id = "reflection_system"
    inject_into = "reflection"
    is_core = True
    is_readonly = True  # Generic segment edits cannot replace the response contract.
    priority = 0
    label = "系统自省 Prompt"
    description = "只使用当前语言的一份正文。人格、发言机制和输出格式独立加载。"

    def build(self, ctx):
        instruction = resolve(ctx.reflection_cfg, ctx.profile, ctx.locale)["effective"]
        text = system_text(ctx.persona_name or "AI", ctx.locale, instruction, ctx.context_notes)
        return SegmentResult(messages=[{"role": "system", "content": text}])
