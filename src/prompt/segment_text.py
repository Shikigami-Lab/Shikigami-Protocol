"""Localized settings copy for built-ins. Custom segments keep their authored text."""

_EN = {
    "active_timers": ("Active timers", "Include remaining time when a timer is running."),
    "todos": ("To-dos", "Include pending tasks at the configured reminder interval."),
    "persona": ("Core persona", "Use the character’s active persona and writing style."),
    "reflection_system": ("Reflection system prompt", "One instruction per language. Persona, speaking controls and response format are separate."),
    "reflection_persona": ("Reflection persona", "Use the active persona and style."),
    "reflection_user_persona": ("Your profile", "Include your name, introduction and the character’s portrait of you."),
    "health_mode": ("All-ages mode", "Keep replies age-appropriate and avoid harmful content."),
    "user_persona": ("Your profile", "Include your personal details and the character’s portrait of you."),
    "reflection_ase_config": ("When to speak", "Show the current proactive mode and its threshold for speaking."),
    "reflection_emotion": ("Current emotions", "Include the character’s current emotions in reflection."),
    "reflection_affinity": ("Relationship", "Include current affinity and relationship status."),
    "reflection_silence": ("Time since your last message", "Indicate how long it has been since you last spoke."),
    "reflection_user_engagement": ("Activity patterns", "Use your usual active hours to help choose when to speak."),
    "reflection_ase_context": ("Recent contact", "Include the last exchange and any messages initiated since then."),
    "emotion_state": ("Emotions", "Include active emotions and their effects on the character’s expression."),
    "reflection_proactive_log": ("Recent topics", "Help the character avoid repeating recent conversation starters."),
    "energy_state": ("Energy", "Include current energy and the corresponding style guidance."),
    "affinity_state": ("Affinity and relationship", "Adjust tone to reflect affinity and the relationship stage."),
    "reflection_memory_facts": ("Remembered details", "Let the character recall relevant long-term memories during reflection."),
    "time_context": ("Time and activity", "Provide timing, activity patterns and guidance on relative dates."),
    "proactive_activity": ("Recent actions", "Include recent independent tasks, searches, tools and outcomes."),
    "weather": ("Weather", "Include current weather conditions."),
    "reflection_recent_dialogue": ("Recent conversation", "Use the latest exchanges as context for reflection."),
    "lorebook": ("Lorebook", "Include always-on entries and entries triggered by keywords."),
    "reflection_topic_candidates": ("Conversation starters", "Offer possible topics from enabled sources during reflection."),
    "long_term_facts": ("Long-term facts", "Include relevant facts retained in memory."),
    "memory_directory": ("Memory topics", "Show accessible V3 topics and active commitments."),
    "workspace_catalog": ("Workspace files", "List up to 12 files and recall pinned excerpts relevant to the topic."),
    "rolling_summary": ("Rolling summary", "Summarize earlier conversation outside the recent message window."),
    "mid_term_memory": ("Recent days", "Include recent conversation themes and emotional context."),
    "current_context": ("Conversation context", "Distinguish this private conversation from group chat history."),
    "tool_capability": ("Available tools", "Describe available tools, timer usage and task delegation when allowed."),
    "tool_guard": ("Tools unavailable", "Prevent claims of actions when tools are unavailable."),
    "history": ("Chat history", "Include recent exchanges and, if enabled, recent group messages."),
}


def english_metadata(segment):
    label, description = _EN.get(segment.segment_id, ("", ""))
    return {"label_en": getattr(segment, "label_en", None) or label,
            "description_en": getattr(segment, "description_en", None) or description,
            "default_content_en": getattr(segment, "DEFAULT_CONTENT_EN", "")}


def hint_override(segment, meta):
    # Legacy forms saved the stock text on unrelated edits. Only the exact
    # stock string is inherited. Never translate or replace authored rules.
    text = (meta.content or "").strip() if meta else ""
    return "" if text == getattr(segment, "DEFAULT_CONTENT", "") else text


def default_hint(segment, locale):
    if locale == "en" and getattr(segment, "DEFAULT_CONTENT_EN", None):
        return segment.DEFAULT_CONTENT_EN
    return getattr(segment, "DEFAULT_CONTENT", "")
