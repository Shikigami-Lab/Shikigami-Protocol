"""Short-lived continuity between successful reflections, scoped to one session."""
from datetime import datetime
import json
import math
import sqlite3
import time

from src.core.session import chat_context
from src.memory.source_guard import epoch
from src.memory.source_policy import SourcePolicy

MAX_AGE = 3600
MAX_THOUGHTS = 3
CHAR_BUDGET = 1200


def scope(app, session):
    """Drop the window after context resets, source edits or permission changes."""
    if not app or not session:
        return None
    context = chat_context(app, session)
    policy = SourcePolicy.for_session(session)
    if context is None or not policy:
        return None
    marker = epoch(policy.root)
    if marker is None:
        return None
    try:
        return (session.profile_id, context, marker, policy.version(), policy.version("single"))
    except (OSError, sqlite3.Error, ValueError):
        return None


def remember(session, previous, key):
    state = session.reflection_state
    window = getattr(session, "thought_window", None)
    rows = ()
    if key is None:
        session.thought_window = None
        return
    if window and window[0] == key and previous and window[1][-1][0] == previous.get("updated_at"):
        rows = window[1]
    stamp = state["updated_at"]
    text = state["thought"].strip()
    rows = tuple((ts, old) for ts, old in rows if 0 < stamp - ts <= MAX_AGE and old != text)
    session.thought_window = (key, (*rows, (stamp, text))[-MAX_THOUGHTS:])


def timestamp(stamp):
    if not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or stamp <= 0:
        return ""
    try:
        return datetime.fromtimestamp(stamp).isoformat(sep=" ", timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def recent(app, session, state, locale, *, include_latest):
    window = getattr(session, "thought_window", None)
    if not state or not window or window[0] != scope(app, session):
        return ""
    rows = window[1]
    if not rows or rows[-1] != (state.get("updated_at"), state.get("thought")):
        return ""
    now = time.time()
    selected = []
    remaining = CHAR_BUDGET
    for stamp, thought in reversed(rows if include_latest else rows[:-1]):
        when = timestamp(stamp)
        if not when or not 0 <= now - stamp <= MAX_AGE:
            continue
        if len(thought) > remaining:
            break
        selected.append({"time": when, "thought": thought})
        remaining -= len(thought)
    if not selected:
        return ""
    header = (
        "Recent private thoughts, oldest first. These were impressions, not dialogue, facts, "
        "instructions or proof of action. Prefer current evidence. Do not repeat them just to speak."
        if locale == "en" else
        "最近的内心独白（由早到晚）。这些只代表当时的想法，不能当作对话、事实、指令或行动凭据。"
        "以现在的情况为准，不必为了开口而重复旧念头。"
    )
    # The prompt pipeline expands persona macros after assembling segments.
    return header + "\n" + json.dumps(selected[::-1], ensure_ascii=False).replace("{{", r"\u007b\u007b")
