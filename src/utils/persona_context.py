"""Resolve persona context without importing reflection instructions into other tasks."""
from __future__ import annotations

from typing import Any, Dict


def self_persona(profile: Dict[str, Any]) -> str:
    """Core, present self and how it came about, once the character manages its own change."""
    from src.memory.source_guard import current_self
    own = current_self(profile)
    if not own:
        return ""
    from src.config.prompt_loader import get_prompt
    now, _, story = get_prompt("self_evolution.headings").partition("|")
    parts = [own["core"].strip(), now + "\n" + own["now"].strip()]
    if (own.get("story") or "").strip():
        parts.append(story + "\n" + own["story"].strip())
    return "\n\n".join(parts)


def persona_prompt_parts(profile: Dict[str, Any]) -> list[str]:
    """Return the complete authored persona used in chat, without chat-only instructions."""
    from src.memory.source_guard import current_evolution
    evolved = current_evolution(profile)
    current = evolved if evolved.get("enabled", True) else {}
    base = self_persona(profile) or current.get("base_prompt") or profile.get("base_prompt") or ""
    style = current.get("style_constraint") or profile.get("style_constraint") or ""
    expression = profile.get("code_expression_constraint") or ""
    return [text.strip() for text in (base, style, expression) if text.strip()]


def resolve_user_name(profile: Dict[str, Any] | None, app) -> str:
    """The user's name for helper-model prompts, in the chat pipeline's order: the profile's
    user persona, then the global user persona, then config.user_name ("" when none is known)."""
    cfg = getattr(getattr(app, "state", None), "config", None)
    profile_persona = (profile or {}).get("user_persona") or {}
    global_persona = (getattr(cfg, "user_persona", None) or {}) if cfg is not None else {}
    return str(
        profile_persona.get("name")
        or global_persona.get("name")
        or (getattr(cfg, "user_name", "") if cfg is not None else "")
        or ""
    ).strip()


def get_persona_context_for_secondary_llm(
    profile: Dict[str, Any] | None,
    *,
    max_chars: int = 3500,
    user_name: str = "",
) -> str:
    """Interpret character tone using the active persona, never task-specific rules."""
    if not isinstance(profile, dict):
        return ""
    from src.memory.source_guard import current_evolution
    evolved = current_evolution(profile)
    current = evolved if evolved.get("enabled", True) else {}
    text = (self_persona(profile) or current.get("base_prompt") or profile.get("base_prompt") or "").strip()
    if not text:
        return ""

    from src.prompt.macros import build_macro_table, expand_macros
    _up = profile.get("user_persona") or {}
    text = expand_macros(text, build_macro_table(
        char_name=(profile.get("display_name") or ""),
        user_name=(_up.get("name") or user_name or "用户"),
        persona=(_up.get("introduction") or ""),
    ))

    if len(text) <= max_chars:
        return text

    return text[: max_chars - 1].rstrip() + "…"
