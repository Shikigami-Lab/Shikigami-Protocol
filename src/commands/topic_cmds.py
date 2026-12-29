"""topic_cmds.py — material picking shared by the /topic command and its natural-language trigger.

No extra LLM calls: collecting candidates, picking one and resolving the material are all
deterministic. The result is injected into this reply's prompt as context_for_llm, so the AI
brings up the topic within the same generation.

Prefer local random inspiration when enabled, then the user's life, conversation recall,
and the AI's own state.
"""
import logging
import random
from typing import Optional

from src.commands.base import CommandResult
from src.config.prompt_loader import get_locale

logger = logging.getLogger(__name__)

_SOURCE_ORDER = ["random_api", "user_life", "conversation_recall", "ai_self"]

# /topic <sub> selects a source
_SUB_TO_SOURCE = {
    "recall": "conversation_recall", "回忆": "conversation_recall",
    "life": "user_life", "生活": "user_life",
    "self": "ai_self", "自己": "ai_self",
    "random": "random_api", "随机": "random_api",
}


def _build_tctx(session, app, td_cfg):
    """Build a TopicSourceContext (same shape as in ase._resolve_chosen_topic)."""
    import json
    import os
    from src.core.topics.base import TopicSourceContext
    from src.config.profile_loader import load_profile_card
    from src.prompt.segments.reflection.topic_candidates import recently_used_refs

    profile = load_profile_card(session.profile_id)
    emotion = None
    try:
        epath = os.path.join(session.storage_root, "emotion_state.json")
        if os.path.exists(epath):
            with open(epath, encoding="utf-8") as f:
                emotion = json.load(f)
    except Exception:
        pass
    mm = None
    try:
        mm = getattr(app.state, "memory_managers", {}).get(session.profile_id)
    except Exception:
        pass
    rs = getattr(session, "reflection_state", None) or {}
    window = int(td_cfg.get("recent_used_window", 10))

    return TopicSourceContext(
        locale=get_locale(),
        profile_id=session.profile_id,
        storage_root=session.storage_root,
        profile=profile,
        config=td_cfg,
        recently_used=recently_used_refs(session.storage_root, window),
        reflection_thought=(rs.get("thought") or ""),
        emotion=emotion,
        memory_manager=mm,
        session=session,
        app=app,
    )


def pick_topic_material(session, app, want_source: str = "") -> Optional[dict]:
    """Collect candidates → pick one by preference → resolve material → mark_used. Deterministic, no LLM call.

    Returns {source_id, source_label, material, framing_hint}, or None when no material is available.
    """
    from src.core.topics import get_enabled_sources
    try:
        from src.config.effective_config import get_effective_topic_discovery_config
        td_cfg = get_effective_topic_discovery_config(app, session.profile_id)
    except Exception:
        td_cfg = {}
    if not td_cfg.get("enabled", True):
        return None  # topic discovery is switched off; reflection and ASE honour the same flag

    sources = {s.source_id: s for s in get_enabled_sources(td_cfg)}
    if not sources:
        return None
    tctx = _build_tctx(session, app, td_cfg)

    if want_source:
        order = [want_source]
    else:
        order = _SOURCE_ORDER
    # Candidates are shuffled within each source so repeated requests don't keep landing on the same item
    locale = tctx.locale

    for sid in order:
        src = sources.get(sid)
        if src is None:
            continue
        try:
            candidates = list(src.get_candidates(tctx) or [])
        except Exception as e:
            logger.debug("[topic_cmds] 来源 %s 取候选失败: %s", sid, e)
            continue
        random.shuffle(candidates)
        for cand in candidates:
            try:
                material = src.resolve(cand.item_id, tctx)
            except Exception as e:
                logger.debug("[topic_cmds] resolve 失败 (%s:%s): %s", sid, cand.item_id, e)
                continue
            if material is None:
                continue
            try:
                src.mark_used(cand.item_id, tctx)
            except Exception:
                pass
            label = getattr(src, "label_en" if locale == "en" else "label", sid)
            return {
                "source_id": sid,
                "source_label": label,
                "material": material.material,
                "framing_hint": src.get_framing_hint(locale),
            }
    return None


def _format_context(picked: Optional[dict], trigger_text: str) -> str:
    """Format the picked material as system context injected into this reply."""
    locale = get_locale()
    if picked is None:
        if locale == "en":
            return (f"[Command result · {trigger_text}]\n"
                    "The user asked you to bring up a new topic. Start one of your own from "
                    "your shared memories or your current state.")
        return (f"[命令执行结果 · {trigger_text}]\n"
                "用户想让你起一个新话题。请从你们的回忆或你自己的近况里主动起一个话题。")
    if locale == "en":
        return (f"[Command result · {trigger_text}]\n"
                f"The user asked you to bring up a new topic. Material picked for you "
                f"(source: {picked['source_label']}):\n{picked['material']}\n\n"
                f"How to frame it: {picked['framing_hint']}\n"
                f"Respond briefly to the request first, then lead into the topic naturally, "
                f"in your own voice.")
    return (f"[命令执行结果 · {trigger_text}]\n"
            f"用户想让你起一个新话题。为你选好的素材（来源：{picked['source_label']}）：\n"
            f"{picked['material']}\n\n"
            f"切入方式：{picked['framing_hint']}\n"
            f"先简短回应用户的请求，再用你自己的口吻自然引出这个话题，不要念稿。")


async def handle_topic(sub: str, args: str, session, app) -> CommandResult:
    """/topic [回忆|生活|自己|随机] — have the AI bring up a new topic right away."""
    want_source = _SUB_TO_SOURCE.get((sub or "").strip().lower(), "")
    picked = pick_topic_material(session, app, want_source=want_source)
    cmd_text = f"/topic {sub}".strip()
    return CommandResult(context_for_llm=_format_context(picked, cmd_text))
