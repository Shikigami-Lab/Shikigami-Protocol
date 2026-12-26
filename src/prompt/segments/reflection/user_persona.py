"""reflection_user_persona — 向自省引擎注入主角（用户）信息。

让 AI 在内心独白时用真实姓名和角色认知来思念或描述用户，而非泛指「用户」。
优先级 1，紧跟自省人格 (priority=0) 之后。

新 schema：name + introduction + portrait（来自 ReflectionBuildContext.user_persona/profile）
"""
from src.core.user_portrait import address_facts_allowed, format_mutual_address_facts
from src.prompt.base import PromptSegment, ReflectionBuildContext, SegmentResult
from src.prompt.registry import register
from src.utils.memory_time import read_time_notice


@register
class ReflectionUserPersonaSegment(PromptSegment):
    segment_id   = "reflection_user_persona"
    inject_into  = "reflection"
    is_readonly  = True
    is_core      = False
    priority     = 1
    label        = "主角信息（自省）"
    description  = "向自省引擎注入主角姓名、用户自我介绍与 AI 画像"

    def build(self, ctx) -> SegmentResult:
        if not isinstance(ctx, ReflectionBuildContext):
            return SegmentResult(messages=[])

        up = ctx.user_persona or {}
        name = (up.get("name") or ctx.user_name or "").strip()
        introduction = (up.get("introduction") or "").strip()

        profile = getattr(ctx, "profile", None) or {}
        manager = ctx.memory_manager
        from src.memory.v3.host import is_v3
        if is_v3(manager) and getattr(profile, "memory_engine", None) != "v3":
            from src.memory.v3.cognition import effective
            profile = effective(manager, profile)
        portrait_block = profile.get("user_portrait") or {}
        portrait_cfg = profile.get("user_portrait_config") or {}
        portrait_enabled = portrait_cfg.get("enabled", True)
        portrait_text = (portrait_block.get("content") or "").strip() if portrait_enabled else ""

        addresses = []
        if address_facts_allowed(profile) and manager and manager._cfg.get("enabled"):
            addresses = [f for f in manager.get_address_facts() if address_facts_allowed(profile, f)]

        usage = ""
        if portrait_enabled and portrait_cfg.get("address_forms_enabled", True):
            usage = format_mutual_address_facts(portrait_block=portrait_block, locale=ctx.locale)
        if not any([name, introduction, portrait_text, addresses, usage]):
            return SegmentResult(messages=[])

        lines = ["【你所认识的人】"]
        if name:
            lines.append(f"他叫{name}。")
        if introduction:
            lines.append(introduction)

        if usage:
            lines.append(usage)
        if addresses:
            lines.append("Address preferences and context" if ctx.locale == "en" else "称呼偏好与适用情境")
            lines.extend(fact.contextual_content() for fact in addresses)

        if portrait_text:
            lines.append("")
            lines.append("【你对他的整体印象】")
            lines.append(read_time_notice(getattr(ctx, 'locale', None) or 'zh'))
            lines.append(portrait_text)

        return SegmentResult(
            messages=[{"role": "system", "content": "\n".join(lines)}]
        )
