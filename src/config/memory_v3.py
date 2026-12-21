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
TEMPLATES = {
    "organize": "memory_organize",
    **dict.fromkeys(("management", "write", "topics", "maintenance", "mandates"), "memory_v3"),
    **dict.fromkeys(("portrait", "evolution", "anchor"), "memory_cognition"),
    **dict.fromkeys(("day", "diary"), "memory_day"),
}
MAX_SAFE = 2**53 - 1
BOUNDS = {"recall_budget": (96, 4096), "daily_run_at_hour": (0, 23),
          "daily_run_at_minute": (0, 59), "v3_idle_minutes": (0, MAX_SAFE)}


def overrides(memory):
    raw = memory.get("v3_prompts")
    if not isinstance(raw, dict):
        return {}
    return {key: raw[key].strip() for key in TEMPLATES
            if isinstance(raw.get(key), str) and raw[key].strip()}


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
    cfg["v3_prompts"] = {**overrides(global_memory), **overrides(local)}
    return cfg


def prompt_preview(global_memory, local, locale):
    inherited, own = overrides(global_memory), overrides(local)
    result = {}
    for key, namespace in TEMPLATES.items():
        default = get_prompt(f"{namespace}.{key}", locale=locale).strip()
        result[key] = {"default": default, "inherited": inherited.get(key, default),
                       "effective": own.get(key, inherited.get(key, default)),
                       "source": "profile" if key in own else "global" if key in inherited else "default"}
    return result


def update_settings(memory, changes, *, profile):
    """Validate a sparse patch, retaining unknown extensions and retired originals."""
    for key, value in changes.items():
        if key == "v3_prompts":
            if not isinstance(value, dict):
                raise ValueError(key)
            prompts = dict(memory.get(key) or {})
            for name, text in value.items():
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


def check_turns(global_memory, card):
    cfg = resolve_settings(global_memory, card)
    if not 1 <= cfg["v3_min_turns"] <= cfg["v3_force_turns"]:
        raise ValueError("turn_bounds")
