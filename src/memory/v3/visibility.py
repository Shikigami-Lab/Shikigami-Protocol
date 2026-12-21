"""Resolve citations under current authority before selecting text for a model."""
from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from ..extraction_batches import message_hash
from ..source_policy import SourcePolicy, V3Extraction, intersects_mask


def _path(manager, stream):
    root = Path(manager._storage_root).resolve()
    if stream == "single":
        return root / "chat_records.db"
    if stream == "reflection":
        if not manager._cfg.get("reflection_history_enabled"):
            return None
        return manager.reflections.path
    if not (stream.startswith("group:") and root.parent.name == "profiles"
            and manager._cfg.get("group_chat_merge_into_history") is not False):
        return None
    gid = stream[6:]
    if not gid or gid in (".", "..") or any(c in gid for c in "/\\:\0"):
        return None
    folder = root.parent.parent / "groups" / gid
    if folder.resolve() != folder:
        return None
    card = json.loads((folder / "group_config.json").read_text(encoding="utf-8"))
    if not any(p.get("profile_id") == manager._profile_id for p in card.get("participants", [])):
        return None
    return folder / "chat_records.db"


def _verify_stream(manager, policy, stream, ids):
    path = _path(manager, stream)
    if not path or path.is_symlink() or not path.is_file():
        return {}
    reflection = stream == "reflection"
    view = V3Extraction()
    ctx = (closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) if reflection
           else policy.messages(path, stream, view))
    select = ("SELECT id, timestamp, 'assistant', content FROM thoughts" if reflection else
              "SELECT id, timestamp, role, content FROM messages")
    keys = sorted(ids)
    matches = {}
    with ctx as db:
        for start in range(0, len(keys), 400):
            chunk = keys[start:start+400]
            sql = select + " WHERE id IN (" + ",".join("?" for _ in chunk) + ")"
            for mid, ts, role, text in db.execute(sql, chunk):
                if reflection:
                    text = policy.filter_content(stream, mid, text, purpose=view)
                if text:
                    masks = view.masks.get(mid)
                    matches[mid] = (ts, role, message_hash(text), masks, text if masks else None)
    return matches


def authorized(manager, *, active=False):
    """Materialize the permitted snapshot. An unavailable stream grants no citations."""
    version = manager.engine_version
    policy = SourcePolicy(manager._storage_root, version.profile_instance, profile_id=manager._profile_id)
    facts = manager.facts.get_active() if active else manager.facts.get_all()
    candidates = [f for f in facts if f.is_active() or (not active and f.archive_reason == "consolidated")]
    streams = defaultdict(set)
    for fact in candidates:
        for ref in fact.evidence:
            if isinstance(ref, dict) and isinstance(ref.get("source"), str) and type(ref.get("id")) is int:
                streams[ref["source"]].add(ref["id"])
    initial = policy.stream_versions(streams)
    matches = {}
    for stream, ids in streams.items():
        try:
            matches[stream] = _verify_stream(manager, policy, stream, ids)
        except (OSError, ValueError, AttributeError, sqlite3.Error):
            matches[stream] = {}
    if policy.stream_versions(streams) != initial:
        return []

    def permitted(ref):
        if not isinstance(ref, dict):
            return False
        record = matches.get(ref.get("source"), {}).get(ref.get("id"))
        if not record:
            return False
        ts, role, digest, masks, text = record
        if ts != ref.get("timestamp") or role != ref.get("speaker_role", ref.get("role", "user")):
            return False
        if not masks:
            return digest == ref.get("content_hash", digest)
        # A closed page may never run again. Verify only the original position,
        # never a matching occurrence elsewhere in the newly authorized view.
        start, end = ref.get("start_char"), ref.get("end_char")
        return (not intersects_mask(masks, start, end) and 0 <= start < end <= len(text)
                and message_hash(text[start:end]) == ref.get("quote_hash"))

    return [f for f in candidates if all(permitted(ref) for ref in f.evidence)]
