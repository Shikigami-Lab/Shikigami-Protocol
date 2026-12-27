"""Publish new cards only after their empty memory store is ready."""
from contextlib import closing
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from src.memory.conversation_store import ConversationStore
from src.memory.engine import EngineRegistry
from src.memory.v3.turns import TurnLedger
from src.memory.v3.store import V3Store


def create_card(directory, profile_id, card):
    parent = Path(directory).absolute()
    if not profile_id or profile_id in (".", "..") or Path(profile_id).name != profile_id:
        raise ValueError("Invalid profile ID")
    parent.mkdir(parents=True, exist_ok=True)
    root = parent / profile_id
    target = parent / (profile_id + ".json")
    if os.path.lexists(root) or os.path.lexists(target):
        raise FileExistsError(profile_id)
    with TemporaryDirectory(dir=parent) as tmp:
        stage = Path(tmp) / profile_id
        registry = EngineRegistry(stage, profile_id)
        version = registry.initialize_new()
        store = V3Store(registry, version)
        if card.get("persona_evolved"):
            from src.memory.v3.cognition import record_initial_persona
            record_initial_persona(store, card)
        # Backups must work even before the first chat opens the lazy store.
        with closing(ConversationStore(str(stage), max_turns=0)) as chat:
            if TurnLedger(chat).instance != version.profile_instance:
                raise ValueError("Mismatched chat identity")
        draft = Path(tmp) / target.name
        draft.write_text(json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")
        # A competing creator must win the directory before publishing its card.
        stage.rename(root)
        if os.path.lexists(target):
            raise FileExistsError(profile_id)
        draft.replace(target)
