"""Proactive topic discovery: the TopicSource abstraction.

Reflection collects local candidates from get_enabled_sources(). ASE resolves material
by ID with get_source(). ASE may also research on demand when no saved finding is selected.
"""
from src.core.topics.base import (TopicCandidate, TopicMaterial, TopicSource,
                                  TopicSourceContext, topic_id_hash)
from src.core.topics.registry import (all_source_ids, get_enabled_sources,
                                      get_source, register_topic_source)
import src.core.topics.sources  # noqa: F401  触发所有来源注册

# topic_pick source → 程序派生的 speak_reason（待办复盘单独记录）。
SOURCE_TO_SPEAK_REASON = {
    "conversation_recall": "memory_recall",
    "ai_self":             "emotional_overflow",
    "user_life":           "silence_concern",
    "project":             "emotional_overflow",
    "web_research":         "web_research",
    "random_api":          "none",
    "user_todo_review":    "todo_review",
}

__all__ = [
    "TopicCandidate", "TopicMaterial", "TopicSource", "TopicSourceContext",
    "topic_id_hash", "register_topic_source", "get_source",
    "get_enabled_sources", "all_source_ids", "SOURCE_TO_SPEAK_REASON",
]
