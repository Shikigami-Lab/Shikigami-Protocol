"""Share recent thoughts, keeping urgency calibration exclusive to reflection."""
import time

from src.core.recent_thoughts import recent
from src.prompt.base import PromptSegment, ReflectionBuildContext, SegmentResult
from src.prompt.registry import register
from src.config.prompt_loader import get_locale, get_prompt, render


@register
class ReflectionPrevThoughtSegment(PromptSegment):
    segment_id = "reflection_prev_thought"
    inject_into = "reflection_ase"
    is_readonly = True
    is_core = False
    priority = 20
    label = "最近的自省"
    label_en = "Recent reflections"
    description = "自省参考近一小时内最近三次想法和上次发言意愿。主动发言在当前想法之外参考前两次。"
    description_en = "Reflection uses up to three thoughts from the past hour. Proactive speech adds up to two earlier thoughts to the current one."

    def build(self, ctx) -> SegmentResult:  # ctx: ReflectionBuildContext
        if not isinstance(ctx, ReflectionBuildContext):
            state = getattr(ctx.session, "reflection_state", None)
            text = recent(ctx.extras.get("app"), ctx.session, state, get_locale(), include_latest=False)
            if not text:
                return SegmentResult(messages=[], fired=False)
            return SegmentResult(messages=[{"role": "system", "content": text}])
        prev = ctx.prev_reflection
        if not prev:
            return SegmentResult(messages=[])
        locale = ctx.locale or get_locale()
        urgency = prev.get("urgency")
        topic = (prev.get("topic_anchor") or prev.get("topic_hint") or "").strip()
        # An optional review may have been declined. The candidate list
        # supplies fresh facts and the speech log records actual questions.
        if (prev.get("chosen_topic") or {}).get("source") in ("user_todo_review", "user_life", "conversation_recall"):
            topic = ""
        updated_at = prev.get("updated_at") or 0
        thoughts = recent(ctx.app, ctx.session, prev, locale, include_latest=True)
        if not topic and urgency is None:
            if not thoughts:
                return SegmentResult(messages=[])
            return SegmentResult(messages=[{"role": "system", "content": thoughts}])

        line = get_prompt("reflection.prev_reflection_header", locale=locale,
                          default=("[Your Last Reflection]" if locale == "en" else "【你上一轮自省】"))
        if topic:
            line += render("reflection.prev_topic", locale=locale,
                           default=("Your last noted topic was: $topic" if locale == "en"
                                    else "你上次在意的话题是：$topic"), topic=topic)
        if urgency is not None:
            line += render("reflection.prev_urgency", locale=locale,
                           default=("; urgency was $urgency" if locale == "en"
                                    else "；urgency 为 $urgency"), urgency=round(urgency, 1))
        if updated_at > 0:
            elapsed = time.time() - updated_at
            if elapsed < 60:
                time_ago = render("reflection.silence_tier.just_spoke", locale=locale,
                                  default=("less than 1 minute" if locale == "en" else "不到1分钟"))
            elif elapsed < 3600:
                time_ago = render("time_context.human_delta.minutes", locale=locale,
                                  default=("$minutes minutes" if locale == "en" else "$minutes 分钟"),
                                  minutes=int(elapsed / 60))
            elif elapsed < 86400:
                time_ago = render("time_context.human_delta.hours", locale=locale,
                                  default=("$hours hours" if locale == "en" else "$hours 小时"),
                                  hours=int(elapsed / 3600))
            else:
                time_ago = render("time_context.human_delta.days", locale=locale,
                                  default=("$days days" if locale == "en" else "$days 天"),
                                  days=int(elapsed / 86400))
            line += render("reflection.prev_elapsed", locale=locale,
                           default=("; $time_ago has passed since your last reflection" if locale == "en"
                                    else "；距离上次自省已经过去 $time_ago"), time_ago=time_ago)
        if thoughts:
            line += "\n" + thoughts
        return SegmentResult(messages=[{"role": "system", "content": line}])
