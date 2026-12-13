"""ase_initiation_frame — Sets "initiating" posture before persona is loaded.

Priority -1 ensures this appears first in the ASE system message, before
the persona segment (priority 0), framing the entire interaction as
"I am deciding whether to speak" rather than "I am responding to a user".
"""
from src.prompt.base import PromptSegment, SegmentResult
from src.prompt.registry import register
from src.config.prompt_loader import get_prompt, get_locale


@register
class AseInitiationFrameSegment(PromptSegment):
    segment_id = "ase_initiation_frame"
    inject_into = "ase"
    is_readonly = True
    is_core = True
    priority = -1
    label = "主动开口姿态"
    label_en = "Initiation Posture"
    description = '在 persona 之前注入姿态重置，建立"主动开口"而非"回应"的基准框架'
    description_en = "Injects posture reset before persona to establish 'initiating' rather than 'responding' frame"
    default_trigger_mode = "always"

    def build(self, ctx) -> SegmentResult:
        locale = get_locale()
        content = get_prompt("ase.initiation_frame", locale=locale,
                             default=(
                                 "Decide whether to initiate. Consider how you both left the conversation. Speak briefly if it fits, or reply only (silence)."
                                 if locale == "en"
                                 else "你正在考虑要不要主动开口。先看双方刚才如何收尾。可以顺着此刻的感受简短说话，也可以只回复「（静默）」。"
                             ))
        return SegmentResult(messages=[{"role": "system", "content": content}])
