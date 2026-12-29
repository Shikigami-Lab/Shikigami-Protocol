"""Global task instructions for memory extraction, review, and diaries."""

from src.config.prompt_loader import get_prompt

TASK_PROMPT_KEYS = {
    "extraction_prompt": "memory.extraction_task",
    "day_summary_prompt": "memory.day_summary_task",
    "review_prompt": "memory.review_task",
}


def memory_preset(config, name):
    """Only an unbound memory model follows the active chat model."""
    preset = config.llm_presets.get(name) if name else config.get_active_llm_preset()
    if not preset:
        raise ValueError("Memory model unavailable. Select a model in Memory settings.")
    return preset


def profile_memory_settings(memory: dict) -> dict:
    """Keep profile settings and extension fields, excluding retired prompts and global-only embedding settings."""
    return {key: value for key, value in (memory or {}).items()
            if key not in ("extraction_prompt", "day_summary_prompt", "embedding", "embedding_provider")}


def memory_prompt_settings(memory: dict) -> dict:
    stored = memory.get("task_prompts")
    stored = stored if isinstance(stored, dict) else {}
    overrides = {}
    for key in TASK_PROMPT_KEYS:
        value = stored.get(key)
        overrides[key] = value if isinstance(value, str) and value.strip() else None
    defaults = {key: get_prompt(template).strip() for key, template in TASK_PROMPT_KEYS.items()}
    defaults["day_summary_prompt"] += get_prompt("memory.day_plain_output")
    return {
        "defaults": defaults,
        "overrides": overrides,
    }


def memory_task_prompt(memory: dict, key: str) -> str:
    settings = memory_prompt_settings(memory)
    return settings["overrides"][key] or settings["defaults"][key]
