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
