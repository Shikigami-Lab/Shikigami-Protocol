"""Invalidate generated persona text conservatively on destructive source edits."""
from pathlib import Path
import os
import uuid


def epoch(root):
    try:
        return (Path(root) / ".memory-generation").read_text("ascii").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        return None


def revoke(root):
    token = uuid.uuid4().hex
    temp = Path(root) / (".memory-generation-" + token)
    temp.write_text(token, "ascii")
    os.replace(temp, Path(root) / ".memory-generation")


class LoadedCard(dict):
    """Keep storage location out of serialized profiles and model messages."""


def bind_card(card, root):
    result = LoadedCard(card)
    result.memory_root = root
    return result


def current_evolution(card, root=None):
    data = card.get("persona_evolved") or {}
    root = root or getattr(card, "memory_root", None)
    if not root or not (data.get("evolved_at") or data.get("evolution_count") or "memory_generation" in data):
        return data
    version = epoch(root)
    if version is not None and data.get("memory_generation", "") == version:
        return data
    return {k: v for k, v in data.items()
            if k not in ("base_prompt", "style_constraint", "core_anchor", "memory_generation")}


def current_self(card, root=None):
    """The anchor and the character's own text, only while the sources behind them are current."""
    data = card.get("persona_self") or {}
    root = root or getattr(card, "memory_root", None)
    if not data.get("anchor") or not root:
        return {}
    if not data.get("self") and not (data.get("layered") and card.get("base_prompt")):
        return {}
    version = epoch(root)
    return data if version is not None and data.get("memory_generation", "") == version else {}


def source_days(fact):
    """Date is the finest provenance retained by a daily summary."""
    from datetime import datetime
    for row in [*fact.versions, {"evidence": fact.evidence}]:
        if not isinstance(row, dict):
            continue
        for ref in row.get("evidence") or ():
            try:
                yield datetime.fromtimestamp(ref["timestamp"]).date().isoformat()
            except (KeyError, TypeError, ValueError, OSError, OverflowError):
                continue


def exclude_diaries(state, removed):
    days = set(state.get("excluded_diary_dates", ()))
    for fact in removed:
        days.update(source_days(fact))
    if days:
        state["excluded_diary_dates"] = sorted(days)
