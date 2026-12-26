"""Resolve persona context without importing reflection instructions into other tasks."""
from __future__ import annotations

from typing import Any, Dict


def authored_persona(profile: Dict[str, Any]) -> str:
    """Only the current author-editable fields, never an older model projection."""
    return "\n\n".join(part.strip() for key in ("base_prompt", "style_constraint")
                       if (part := profile.get(key)) and part.strip())


def self_body(profile, own):
    """Legacy rows contain the whole body. New rows contain only growth."""
    from src.config.prompt_loader import get_prompt
    growth = own.get("self", "").strip()
    if not own.get("layered"):
        return growth
    base = authored_persona(profile)
    if not growth or growth == base:
        return base
    return "\n\n".join(filter(None, (base, get_prompt("self_evolution.growth_heading") + "\n" + growth)))


def self_persona(profile: Dict[str, Any]) -> str:
    """The anchor and the rest of the persona, once the character writes the latter itself."""
    from src.memory.source_guard import current_self
    own = current_self(profile)
    if not own:
        return ""
    from src.config.prompt_loader import get_prompt
    return "\n\n".join((get_prompt("self_evolution.heading") + "\n" + own["anchor"].strip(),
                        get_prompt("self_evolution.body_heading") + "\n" + self_body(profile, own)))


def persona_prompt_parts(profile: Dict[str, Any]) -> list[str]:
    """Return the complete authored persona used in chat, without chat-only instructions."""
    from src.memory.source_guard import current_evolution
    evolved = current_evolution(profile)
    current = evolved if evolved.get("enabled", True) else {}
    own = self_persona(profile)
    base = own or current.get("base_prompt") or profile.get("base_prompt") or ""
    # A self-written persona already says how the character speaks.
    style = "" if own else current.get("style_constraint") or profile.get("style_constraint") or ""
    expression = profile.get("code_expression_constraint") or ""
    parts = [text.strip() for text in (base, style, expression) if text.strip()]
    # A periodic revision keeps its anchor separately from the editable text.
    anchor = (current.get("core_anchor") or "").strip()
    if not own and anchor and anchor not in "\n\n".join(parts):
        from src.config.prompt_loader import get_prompt
        parts.append(get_prompt("self_evolution.heading") + "\n" + anchor)
    return parts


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
    max_chars: int | None = None,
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

    if max_chars is None or len(text) <= max_chars:
        return text

    return text[: max_chars - 1].rstrip() + "…"
