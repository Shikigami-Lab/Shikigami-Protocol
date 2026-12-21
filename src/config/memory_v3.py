"""V3 settings shared by the manager and the settings preview. No card mutation."""
from src.config.prompt_loader import get_prompt


DEFAULTS = {
    "enabled": False, "vector_enabled": False, "recall_budget": 384,
    "extraction_llm_preset": "", "day_summary_enabled": False,
    "daily_run_at_hour": 0, "daily_run_at_minute": 5,
    "v3_auto_enabled": True, "v3_min_turns": 10, "v3_idle_minutes": 30,
    "v3_force_turns": 60, "v3_max_requests": 8, "v3_page_chars": 32000,
    "v3_mandate_page_size": 10, "v3_daily_calls": None, "v3_daily_cost": None,
    "v3_total_calls": None, "v3_total_cost": None, "v3_diary_enabled": False,
    "v3_allow_forget": False, "v3_portrait_enabled": True, "v3_evolution_enabled": True,
}
GLOBAL_ONLY = {"v3_total_calls", "v3_total_cost", "daily_run_at_hour", "daily_run_at_minute"}
LANGS = ("zh", "en")
DAILY = ("management", "mandates")
PARTS = ("write", "topics", "maintenance")
TEMPLATES = (*DAILY, "organize", *PARTS, "portrait", "evolution", "anchor", "day", "diary")
MAX_SAFE = 2**53 - 1
BOUNDS = {"recall_budget": (96, 4096), "daily_run_at_hour": (0, 23),
          "daily_run_at_minute": (0, 59), "v3_idle_minutes": (0, MAX_SAFE)}


def _text(value, lang):
    if isinstance(value, dict):
        value = value.get(lang)
    return value.strip() if isinstance(value, str) else ""


def overrides(memory):
    raw = memory.get("v3_prompts")
    if not isinstance(raw, dict):
        return {}
    result = {}
    for key in ("legacy_management", *TEMPLATES):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()
        elif isinstance(value, dict):
            localized = {lang: t for lang in LANGS if (t := _text(value, lang))}
            if localized:
                result[key] = localized
    return result


def _profile_merge(global_memory, own, lang):
    """A complete global rule replaces global sections only."""
    raw = global_memory.get("v3_prompts")
    base = raw.get("management") if isinstance(raw, dict) else None
    if not isinstance(base, dict) or not (text := _text(base, lang)):
        return ""
    if _text(own.get("legacy_management"), lang) or isinstance(own.get("management"), str):
        return ""
    parts = [t for k in PARTS if (t := _text(own.get(k), lang))]
    return "\n\n".join([text, *parts]) if parts else ""


def _combined(global_memory, local):
    result = {}
    own = overrides(local)
    for scope in (overrides(global_memory), own):
        for key, value in scope.items():
            # A pre-merge management string is only the first section.
            if key == "management" and isinstance(value, str):
                key = "legacy_management"
            if key in (*DAILY, "legacy_management"):
                for lang in LANGS:
                    if text := _text(value, lang):
                        result.setdefault(key, {})[lang] = text
                        if key == "legacy_management" and "management" in result:
                            result["management"].pop(lang, None)
            else:
                result[key] = value
    for lang in LANGS:
        if not _text(own.get("management"), lang) and (merged := _profile_merge(global_memory, own, lang)):
            result["management"][lang] = merged
    return result


def _merged(prompts, lang):
    base = _text(prompts.get("legacy_management"), lang)
    if isinstance(prompts.get("management"), str):
        base = _text(prompts["management"], lang) or base
    parts = [t for k in PARTS if (t := _text(prompts.get(k), lang))]
    if not parts:
        return base
    return "\n\n".join([base or get_prompt("memory_v3.management", locale=lang).strip(), *parts])


def v3_override(cfg, key, locale):
    """Read a resolved memory config. Empty means use the caller's default."""
    lang = "en" if locale == "en" else "zh"
    prompts = cfg.get("v3_prompts") or {}
    value = prompts.get(key)
    if key == "management":
        if isinstance(value, dict) and (text := _text(value, lang)):
            return text
        return _merged(prompts, lang)
    return _text(value, lang)


def resolve_settings(global_memory, card):
    global_memory = global_memory or {}
    card = card or {}
    local = card.get("memory_config") or {}
    cfg = dict(DEFAULTS)
    cfg["v3_portrait_enabled"] = (card.get("user_portrait_config") or {}).get("enabled", True)
    cfg["v3_evolution_enabled"] = (card.get("persona_evolved") or {}).get("enabled", True)
    cfg["v3_allow_forget"] = local.get("allow_forget", global_memory.get("allow_forget", False))
    for key in DEFAULTS:
        if global_memory.get(key) is not None:
            cfg[key] = global_memory[key]
        if key not in GLOBAL_ONLY and local.get(key) is not None:
            cfg[key] = local[key]
    cfg["day_summary_enabled"] = bool(cfg["day_summary_enabled"] or cfg["v3_diary_enabled"])
    cfg["v3_prompts"] = _combined(global_memory, local)
    return cfg


def prompt_preview(global_memory, local, locale, *, profile=True):
    inherited = {"v3_prompts": _combined(global_memory, {}) if profile else {}}
    current = {"v3_prompts": _combined(global_memory, local)}
    own = overrides(local)
    result = {}
    for key in (*DAILY, "organize"):
        namespace = "memory_organize" if key == "organize" else "memory_v3"
        default = get_prompt(f"{namespace}.{key}", locale=locale).strip()
        effective = v3_override(current, key, locale)
        local_source = bool(_text(own.get(key), locale))
        item = result[key] = {"default": default, "inherited": v3_override(inherited, key, locale) or default,
                              "effective": effective or default}
        if key == "management":
            prompts = current["v3_prompts"]
            if any(_text(prompts.get(k), locale) for k in PARTS):
                item["merged"] = _profile_merge(global_memory, own, locale) or _merged(prompts, locale)
                local_source |= any(_text(own.get(k), locale) for k in PARTS)
            if not _text(prompts.get(key), locale):
                local_source |= bool(_text(own.get("legacy_management"), locale))
        item["source"] = "profile" if local_source else "global" if effective else "default"
    return result


def _patch_languages(prompts, name, edits):
    old = prompts.get(name)
    localized = dict(old) if isinstance(old, dict) else {}
    if isinstance(old, str) and old.strip():
        if name == "management":
            # Do not treat the untouched language as a complete replacement.
            prompts["legacy_management"] = dict.fromkeys(LANGS, old)
        else:
            localized = dict.fromkeys(LANGS, old)
    for lang, entry in edits.items():
        if lang not in LANGS or (entry is not None and not isinstance(entry, str)):
            raise ValueError("v3_prompts")
        if entry and entry.strip():
            localized[lang] = entry.strip()
        else:
            # Clearing a complete override restores the previous sections.
            # Only an explicit reset of the visible old text clears that text.
            removed = localized.pop(lang, None)
            if not removed and name == "management" and "legacy_management" in prompts:
                legacy = dict(prompts["legacy_management"])
                legacy.pop(lang, None)
                if legacy:
                    prompts["legacy_management"] = legacy
                else:
                    prompts.pop("legacy_management")
    if localized:
        prompts[name] = localized
    else:
        prompts.pop(name, None)


def update_settings(memory, changes, *, profile):
    """Validate a sparse patch, retaining unknown extensions and retired originals."""
    for key, value in changes.items():
        if key == "v3_prompts":
            if not isinstance(value, dict):
                raise ValueError(key)
            prompts = dict(memory.get(key) or {})
            for name, text in value.items():
                if name in DAILY and isinstance(text, dict):
                    if text:
                        _patch_languages(prompts, name, text)
                    continue
                if name not in TEMPLATES or (text is not None and not isinstance(text, str)):
                    raise ValueError(key)
                if text and text.strip():
                    prompts[name] = text.strip()
                else:
                    prompts.pop(name, None)
            value = prompts or None
        elif key not in DEFAULTS or (profile and key in GLOBAL_ONLY):
            raise ValueError("unknown setting")
        elif value is not None:
            if key == "extraction_llm_preset":
                if not isinstance(value, str):
                    raise ValueError(key)
                value = value.strip()
            elif isinstance(DEFAULTS[key], bool):
                if type(value) is not bool:
                    raise ValueError(key)
            else:
                low, high = BOUNDS.get(key, (1, MAX_SAFE))
                if type(value) is not int or not low <= value <= high:
                    raise ValueError(key)
        if value is None:
            memory.pop(key, None)
        else:
            memory[key] = value
    if "day_summary_enabled" in changes and "v3_diary_enabled" not in changes:
        if changes["day_summary_enabled"] is None or not profile:
            memory.pop("v3_diary_enabled", None)
        else:
            memory["v3_diary_enabled"] = False


def check_turns(global_memory, card):
    cfg = resolve_settings(global_memory, card)
    if not 1 <= cfg["v3_min_turns"] <= cfg["v3_force_turns"]:
        raise ValueError("turn_bounds")
