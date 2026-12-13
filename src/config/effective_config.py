"""Resolve effective config per profile: global + profile overrides."""
import logging
from typing import Any, Dict

from src.config.profile_loader import load_profile_card

logger = logging.getLogger(__name__)

# 历史私有名保留为兼容别名；人格卡读取统一用 profile_loader.load_profile_card。
_load_profile_card = load_profile_card


def get_effective_max_history_turns(app, profile_id: str) -> int:
    """先读 profile 的 memory_config.max_history_turns，若无则读全局 memory 或顶层，默认 60。"""
    card = _load_profile_card(profile_id)
    mc = card.get("memory_config") or {}
    if mc.get("max_history_turns") is not None:
        v = int(mc["max_history_turns"])
        return max(1, min(200, v))
    config = app.state.config
    mem = config.get_memory_config()
    if mem.get("max_history_turns") is not None:
        v = int(mem["max_history_turns"])
        return max(1, min(200, v))
    return max(1, min(200, getattr(config, "max_history_turns", 60)))


def get_effective_topic_discovery_config(app, profile_id: str) -> Dict[str, Any]:
    """全局 topic_discovery 配置 + 人格级 enabled 三态覆盖。

    人格卡 engine_overrides.topic_discovery.enabled 为 true/false 时覆盖全局，
    缺失或 null 时跟随全局。来源级开关仅全局，不做 per-profile。
    """
    cfg = dict(app.state.config.get_topic_discovery_config())
    card = _load_profile_card(profile_id)
    override = (card.get("engine_overrides") or {}).get("topic_discovery") or {}
    if override.get("enabled") is not None:
        cfg["enabled"] = bool(override["enabled"])
    return cfg


def get_effective_engine_config(app, profile_id: str, engine: str) -> Dict[str, Any]:
    """Resolve global settings and the current character's engine overrides."""
    config = app.state.config
    card = _load_profile_card(profile_id)
    overrides = card.get("engine_overrides") or {}
    per_engine = overrides.get(engine) or {}
    if engine == "reflection":
        # The global switch starts the shared loop. A character can opt out.
        global_cfg = config.get_reflection_config()
        enabled = bool(global_cfg.get("enabled")) and per_engine.get("enabled") is not False
        return {**global_cfg, **per_engine, "enabled": enabled}
    global_cfg = config.get_engine_config(engine)
    return {**global_cfg, **per_engine}
