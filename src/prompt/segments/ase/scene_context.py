"""ase_scene_context — Scene/situation context for ASE proactive speech.

target="user" — this segment's content goes into the final user message
(narrator-style scene description) so the AI reads it as "what's happening
now" rather than "what the user said to me".

Includes: style_hint, continuation of last speech, time notes, VLM,
thought, topic_anchor, and speak_reason.
"""
from src.prompt.base import BuildContext, PromptSegment, SegmentResult
from src.prompt.registry import register
from src.config.prompt_loader import get_prompt, get_locale, render, get_raw

# Below this silence duration the absence-uncertainty hint is not injected: game mode's
# min_silent_seconds is only 90 s, the user is at the screen, and reminding the model on
# every message that it doesn't know whether they are there is just noise.
ABSENCE_HINT_MIN_SECONDS = 300


def _get_time_ctx(hour: int, locale: str) -> str:
    periods = get_raw("ase.time_periods") or {}
    mapping = [
        (range(5, 9), "dawn"), (range(9, 12), "morning"),
        (range(12, 14), "midday"), (range(14, 18), "afternoon"),
        (range(18, 22), "evening"),
    ]
    for hr_range, key in mapping:
        if hour in hr_range:
            entry = periods.get(key, {})
            return entry.get(locale) or entry.get("zh") or key
    entry = periods.get("night", {})
    return entry.get(locale) or entry.get("zh") or ("night" if locale == "en" else "深夜")


@register
class AseSceneContextSegment(PromptSegment):
    segment_id = "ase_scene_context"
    inject_into = "ase"
    is_readonly = True
    is_core = True
    priority = 88          # just before history (90), after behavioral guidance (85)
    label = "场景上下文"
    label_en = "Scene Context"
    description = "将当前内心状态、话题、VLM 画面、发言动机等以旁白形式注入，作为主动发言的情境依据"
    description_en = "Injects current inner state, topic, VLM, speak reason as narrator-style scene context for proactive speech"
    default_trigger_mode = "always"

    def build(self, ctx: BuildContext) -> SegmentResult:
        session = ctx.session
        reflection_state = getattr(session, "reflection_state", None) or {}
        extras = ctx.extras or {}
        locale = get_locale()

        thought = reflection_state.get("thought", "")
        style_hint = (reflection_state.get("style_hint") or "").strip()
        speak_reason = reflection_state.get("speak_reason", "none")
        vlm_description = extras.get("ase_vlm_description", "")
        last_ase_content = extras.get("ase_last_content", "")
        greeting_hint = extras.get("ase_greeting_hint", "")
        chosen_topic = extras.get("ase_chosen_topic")   # 主动话题发现：自省选定的话题

        from datetime import datetime
        hour = datetime.now().hour
        time_ctx = _get_time_ctx(hour, locale)

        parts = [(
            "Only proactively bring up a past event when a Conversation Recall source is supplied. "
            "Base it on what the user said in the original conversation, and keep its original date and meaning. "
            "Stay with that one event. Do not add unrelated old details or progress from the dialogue history. "
            "Thoughts, plans, and an old countdown do not establish that an event happened. "
            "Give an exact date or duration for a personal event only if the supplied original user messages "
            "establish it. Never reconstruct a missing date from a previous assistant reply or a reflection."
            if locale == "en" else
            "主动提起旧事要有已选定的「对话回忆」原话素材。按当时的日期和意思来聊。"
            "只聊这件旧事，别从对话历史带入无关细节或旧进度。自省联想、计划或旧倒计时都不能当作已发生的事实。"
            "用户原话能够确认时才说个人事件的具体日期或天数；不要根据旧的角色回复或自省猜补日期。"
        )]

        # Style tendency (first, sets the tone)
        if style_hint:
            parts.append(render("ase.style_hint_prefix", locale=locale,
                                default=("Current tendency: $style_hint" if locale == "en"
                                         else "角色此刻倾向：$style_hint"),
                                style_hint=style_hint))

        # Recent actual proactive messages are evidence for semantic dedup, not
        # an instruction to continue. An unanswered message does not justify
        # repeating the same event, task, promise or punchline in new words.
        recent_proactive = extras.get("ase_recent_proactive") or []
        recent_proactive = [str(text).strip() for text in recent_proactive if str(text).strip()]
        if not recent_proactive and last_ase_content and last_ase_content.strip():
            recent_proactive = [last_ase_content.strip()]
        if recent_proactive:
            snippets = "\n".join(
                f"{index}. {text[:300]}" for index, text in enumerate(recent_proactive[-5:], 1)
            )
            parts.append(render(
                "ase.recent_spoke_dedup", locale=locale,
                default=(
                    "[Recent Proactive Speech — Deduplicate]\n$snippets\n"
                    "These are things you already said, not tasks you must continue; without new information, "
                    "do not repeat the same event, task, promise or punchline in different words. No reply "
                    "does not mean you should keep nudging. Speak only if you have something genuinely new; "
                    "otherwise reply only \"(silence)\"."
                    if locale == "en" else
                    "【近期主动发言去重】你最近主动说过：\n$snippets\n"
                    "这些是已经说出口的内容，不是必须延续的任务。同一事件、待办、承诺或俏皮话，"
                    "没有新信息就不要重复或换措辞再说；对方未回复也不等于要继续催促。"
                    "有真正的新内容才开口，否则只回复「（静默）」。"
                ),
                snippets=snippets,
            ))

        # Greeting hint (from ASE segment injections like morning_greeting)
        if greeting_hint and greeting_hint.strip():
            parts.append(greeting_hint.strip())

        # Time note (only late night / early dawn)
        night_labels = {
            get_prompt("ase.time_periods.night", locale=locale,
                       default=("night" if locale == "en" else "深夜")),
            get_prompt("ase.time_periods.dawn", locale=locale,
                       default=("dawn" if locale == "en" else "清晨")),
        }
        if time_ctx in night_labels and not vlm_description:
            parts.append(render("ase.time_note", locale=locale,
                                default=("It's $time_ctx right now." if locale == "en"
                                         else "此刻是$time_ctx。"),
                                time_ctx=time_ctx))

        # Speak reason label
        if not reflection_state.get("chosen_topic") and not chosen_topic and speak_reason and speak_reason != "none":
            labels = (get_raw("ase.speak_reason_labels") or {}).get(locale) or \
                     (get_raw("ase.speak_reason_labels") or {}).get("zh") or {}
            reason_label = labels.get(speak_reason, "")
            if reason_label:
                parts.append(render("ase.speak_reason_context", locale=locale,
                                    default=("You feel like speaking because: $reason_label"
                                             if locale == "en"
                                             else "你此刻想开口，是因为：$reason_label"),
                                    reason_label=reason_label))

        # Absence uncertainty: state how long it has been and allow the model to skip speaking.
        # Must come before thought / chosen_topic: reflection often produces plans with a
        # precondition such as "say it once they're back", and only a nearby statement that
        # they haven't appeared yet stops the model from treating that precondition as met.
        silent_seconds = float(extras.get("ase_silent_seconds") or 0)
        if silent_seconds >= ABSENCE_HINT_MIN_SECONDS:
            from src.prompt.segments.time_context import human_delta as _human_delta
            parts.append(render(
                "ase.absence_uncertainty", locale=locale,
                default=(
                    "They last spoke $delta and haven't appeared since. You don't know whether "
                    "they're there right now, or what they're doing. If what you want to say "
                    "depends on something being true — for example, that they're already back "
                    "with you — and you can't confirm it, don't treat it as true. Either say "
                    "something that holds right now, or just reply \"(silence)\"."
                    if locale == "en"
                    else "对方上次说话是 $delta，此后没有再出现。你不知道对方此刻在不在、在做什么。"
                         "若你想说的话依赖某个前提（例如对方已经回到你身边），而你无法确认它成立，"
                         "就不要当作它已经成立——换一个此刻就成立的说法，或直接回复「（静默）」。"
                ),
                delta=_human_delta(silent_seconds, locale),
            ))

        # ── Scene context: additive, not mutually exclusive ──────────────
        has_scene_content = False

        # VLM 画面
        if vlm_description and extras.get("ase_screen_historical"):
            has_scene_content = True
            parts.append(vlm_description)
        elif vlm_description:
            has_scene_content = True
            parts.append(render("ase.vlm_notice", locale=locale,
                                default=("You notice on their screen — $vlm_description"
                                         if locale == "en"
                                         else "你注意到对方的屏幕上——$vlm_description"),
                                vlm_description=vlm_description))

        # thought（永远注入，这是 reflection 最核心的产出）
        if thought:
            from src.core.recent_thoughts import timestamp
            stamp = timestamp(reflection_state.get("updated_at"))
            if stamp:
                parts.append(("Latest reflection · " if locale == "en" else "最近一次自省 · ") + stamp)
            has_scene_content = True
            if vlm_description:
                parts.append(render("ase.thought_after_vlm", locale=locale,
                                    default=("That makes you think of: $thought"
                                             if locale == "en"
                                             else "这让你想起了：$thought"),
                                    thought=thought))
            else:
                parts.append(render("ase.thought_alone", locale=locale,
                                    default=("You've been keeping in mind: $thought"
                                             if locale == "en"
                                             else "你一直留意着：$thought"),
                                    thought=thought))

        # The speaking model can decline a proposal, including its planned segue.
        if chosen_topic:
            has_scene_content = True
            material = (chosen_topic.get("material") or "").strip()
            guidance = (
                "[Optional Local Inspiration] Read the recent conversation, including your last reply. "
                "Would changing the subject help or interrupt? You can ignore this suggestion, "
                "continue naturally, share another thought, or reply only (silence). "
                "Only if you actually use this topic, wrap the relevant sentence once in "
                "<ase-topic>...</ase-topic>. For a todo, mark only a real check-in about that item."
                if locale == "en" else
                "【可选的本地灵感】看最近的对话，特别是你上一句如何收尾。现在转话题有什么帮助，会打断什么？"
                "可以完全放下这条建议，延续当下的交流、说自己的其他感受，或只回复「（静默）」。"
                "仅当确实聊起这条素材时，用 <ase-topic>...</ase-topic> 包住对应的一句话，限一次。"
                "待办仅标记实际询问该事项进展的那句话。"
            )
            parts.append(guidance + "\n" + material)
        # 兜底：什么场景信息都没有时
        if not has_scene_content:
            parts.append(render("ase.silence_generic", locale=locale,
                                default=("It's $time_ctx now, and it's quiet around."
                                         if locale == "en"
                                         else "现在是$time_ctx，四周很静。"),
                                time_ctx=time_ctx))

        # Date hint
        parts.append(get_prompt("ase.date_hint", locale=locale,
                                default=(
                                    "The current date/holiday is shown in the time context above; "
                                    "if it fits naturally, you may mention a brief holiday/date-related line."
                                    if locale == "en"
                                    else "当前日期与节日见上方时间上下文；若自然可带出节日或日期相关的一句。"
                                )))

        if not parts:
            return SegmentResult(fired=False)

        content = "\n\n".join(parts)
        return SegmentResult(
            messages=[{"role": "system", "content": content}],
            target="user",
        )
