"""V3 settings shared by the manager and the settings preview. No card mutation."""
from src.config.app_config import DEFAULT_CURATION_ACTIVE_LIMIT, DEFAULT_CURATION_BATCH_SIZE, MAX_CURATION_BATCH_SIZE
from src.config.prompt_loader import get_prompt


DEFAULTS = {
    "curation_active_limit": DEFAULT_CURATION_ACTIVE_LIMIT, "curation_batch_size": DEFAULT_CURATION_BATCH_SIZE,
    "curation_interval_days": 1, "curation_run_at_hour": None, "curation_run_at_minute": None,
    "recent_days": 3, "recent_fact_quota": 5, "semantic_fact_quota": 20, "semantic_distance": 0.60,
    "max_history_turns": 60, "reflection_history_enabled": False,
    "diary_recent_days": 4, "diary_older_limit": 3,
    "context_turns": 2, "link_seed_limit": 3, "linked_fact_limit": 2, "topic_member_limit": 5,
    "topic_summary_limit": 2, "topic_directory_limit": 40, "v3_auto_rebuild": False,
    "rolling_summary_enabled": False, "rolling_summary_interval_turns": 60,
    "rolling_summary_keep_turns": 60, "rolling_summary_max_chars": 800,
    "day_summary_max_messages": 100, "day_summary_max_conv_chars": 12000,
    "group_chat_merge_into_history": True, "group_chat_self_recap_max_groups": 5,
    "enabled": False, "vector_enabled": False, "recall_budget": 384,
    "extraction_llm_preset": "", "day_summary_enabled": False,
    "daily_run_at_hour": 0, "daily_run_at_minute": 5,
    "v3_evolution_interval": 200, "v3_auto_enabled": True, "v3_min_turns": 10, "v3_idle_minutes": 30,
    "v3_force_turns": 60, "v3_max_requests": 8, "v3_page_chars": 32000,
    "v3_mandate_page_size": 10, "v3_daily_calls": None, "v3_daily_cost": None,
    "v3_total_calls": None, "v3_total_cost": None, "v3_diary_enabled": False,
    "v3_allow_forget": False, "v3_portrait_enabled": True, "v3_evolution_enabled": True,
    "v3_self_evolution_enabled": False, "v3_self_evolution_daily": 3,
}
GLOBAL_ONLY = {"v3_total_calls", "v3_total_cost", "daily_run_at_hour", "daily_run_at_minute"}
PROFILE_ONLY = {"group_chat_merge_into_history", "group_chat_self_recap_max_groups"}
REVIEW_CLOCK = {"curation_run_at_hour": "daily_run_at_hour", "curation_run_at_minute": "daily_run_at_minute"}
LANGS = ("zh", "en")
EDITABLE = ("management", "review", "daily_summary", "mandates", "organize", "evolution")
LEGACY_TASKS = {"review": "review_prompt", "daily_summary": "day_summary_prompt"}
PARTS = ("write", "topics", "maintenance")
TEMPLATES = (*EDITABLE, *PARTS, "portrait", "anchor", "day", "diary")
MAX_SAFE = 2**53 - 1
RECALL_BOUNDS = {
    "diary_recent_days": (0, 365),
    "diary_older_limit": (0, 50),
    "context_turns": (0, 200), "link_seed_limit": (0, 50),
    "linked_fact_limit": (0, 50), "topic_member_limit": (0, 50),
    "topic_summary_limit": (0, 50), "topic_directory_limit": (0, 500),
}
BOUNDS = {**RECALL_BOUNDS, "v3_evolution_interval": (0, 100000), "v3_self_evolution_daily": (1, 50), "daily_run_at_hour": (0, 23),
          "curation_active_limit": (1, 1_000_000), "curation_batch_size": (1, MAX_CURATION_BATCH_SIZE),
          "curation_interval_days": (1, 30), "curation_run_at_hour": (0, 23), "curation_run_at_minute": (0, 59),
          "recent_days": (1, 30), "recent_fact_quota": (0, 20), "semantic_fact_quota": (0, 20),
          "semantic_distance": (0, 1), "max_history_turns": (1, 200), "group_chat_self_recap_max_groups": (1, 20),
          "rolling_summary_interval_turns": (5, 200), "rolling_summary_keep_turns": (10, 200),
          "rolling_summary_max_chars": (200, 4000), "day_summary_max_messages": (10, 500),
          "day_summary_max_conv_chars": (2000, 100000),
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
    # The earlier global editor kept custom task text separately. Leave it
    # untouched for rollback, and inherit those values until overridden.
    prior = global_memory.get("task_prompts") or {}
    for task, field in LEGACY_TASKS.items():
        if isinstance(prior, dict) and isinstance(prior.get(field), str) and prior[field].strip():
            result[task] = dict.fromkeys(LANGS, prior[field].strip())
    for scope in (overrides(global_memory), own):
        for key, value in scope.items():
            # A pre-merge management string is only the first section.
            if key == "management" and isinstance(value, str):
                key = "legacy_management"
            if key in (*EDITABLE, "legacy_management"):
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


def forget_setting(global_memory, local):
    """Resolve each scope before inheriting. Only literal True grants permission."""
    # AppConfig supplies a synthetic daily_curation_enabled=False, so consult
    # it last. daily_forgetting_enabled was index cleanup, not model review.
    for source, scope in (("profile", local), ("global", global_memory)):
        for key in ("v3_allow_forget", "allow_forget", "daily_curation_enabled"):
            if scope.get(key) is not None:
                return scope[key] is True, source
    return False, "default"


RECALL_QUOTAS = ("semantic_fact_quota", "recent_fact_quota", "topic_member_limit")


def recall_capacity(cfg):
    """Ordinary V3 requests have no second, independently configurable ceiling."""
    return sum(cfg[k] for k in RECALL_QUOTAS)


def resolve_settings(global_memory, card):
    global_memory = global_memory or {}
    card = card or {}
    local = card.get("memory_config") or {}
    cfg = dict(DEFAULTS)
    cfg["v3_portrait_enabled"] = (card.get("user_portrait_config") or {}).get("enabled", True)
    cfg["v3_evolution_interval"] = (card.get("persona_evolved") or {}).get("min_interval_turns", 200)
    cfg["v3_evolution_enabled"] = (card.get("persona_evolved") or {}).get("enabled", True)
    for key in DEFAULTS:
        if key not in PROFILE_ONLY and global_memory.get(key) is not None:
            cfg[key] = global_memory[key]
        if key not in GLOBAL_ONLY and local.get(key) is not None:
            cfg[key] = local[key]
    cfg["max_facts_in_prompt"] = recall_capacity(cfg)
    cfg["v3_allow_forget"], _ = forget_setting(global_memory, local)
    # Only an explicit boolean may authorize automatic remote indexing.
    cfg["v3_auto_rebuild"] = cfg["v3_auto_rebuild"] is True
    for key, daily in REVIEW_CLOCK.items():
        if cfg[key] is None:
            cfg[key] = cfg[daily]
    cfg["day_summary_enabled"] = bool(cfg["day_summary_enabled"] or cfg["v3_diary_enabled"])
    cfg["v3_prompts"] = _combined(global_memory, local)
    return cfg


def task_instruction(cfg, key, locale):
    """Resolve exactly the editable rule. Protocols and persona stay separate."""
    if key not in EDITABLE:
        raise ValueError("Unknown memory task")
    path = {"evolution": "memory_cognition.evolution", "daily_summary": "memory.day_summary_task", "organize": "memory_organize.organize"}.get(
        key, "memory_v3." + key)
    return v3_override(cfg, key, locale) or get_prompt(path, locale=locale).strip()


def prompt_preview(global_memory, local, locale, *, profile=True):
    base = global_memory if profile else {"task_prompts": global_memory.get("task_prompts")}
    inherited = {"v3_prompts": _combined(base, {})}
    current = {"v3_prompts": _combined(global_memory, local)}
    own = overrides(local)
    result = {}
    for key in EDITABLE:
        default = task_instruction({}, key, locale)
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
        item["source"] = "profile" if profile and local_source else "global" if effective else "default"
        if not profile and key in LEGACY_TASKS and v3_override(inherited, key, locale):
            item["previous"] = True
            if not _text(overrides(global_memory).get(key), locale):
                item["source"] = "previous"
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
                if name in EDITABLE and isinstance(text, dict):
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
        elif key == "recall_budget" or key not in DEFAULTS or key in (GLOBAL_ONLY if profile else PROFILE_ONLY):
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
                allowed = (int, float) if key == "semantic_distance" else (int,)
                if type(value) not in allowed or not low <= value <= high:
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
