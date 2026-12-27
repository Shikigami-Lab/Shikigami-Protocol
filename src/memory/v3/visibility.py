"""Resolve citations under current authority before selecting text for a model."""
from collections import defaultdict
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import time

from ..extraction_batches import message_hash
from ..long_term_store import fact_action_revision
from ..source_guard import epoch
from ..source_policy import SourcePolicy, V3Extraction, intersects_mask


def revision(fact):
    """The command token covers the raw history, even on a redacted read."""
    return getattr(fact, "_action_revision", None) or fact_action_revision(fact)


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
    config = folder / "group_config.json"
    if str(folder.resolve()) != str(folder) or config.is_symlink():
        return None
    card = json.loads(config.read_text(encoding="utf-8"))
    if card.get("group_id", gid) != gid:
        return None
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
    select = ("SELECT id,timestamp,'assistant',content FROM thoughts WHERE " if reflection else
              "SELECT id,timestamp,role,content FROM messages WHERE generation_status='completed' AND ")
    keys = sorted(ids)
    matches = {}
    with ctx as db:
        ledger = not reflection and db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='v3_turns'").fetchone()
        audience = policy.instance
        if ledger and stream == "single":
            row = db.execute("SELECT instance FROM v3_identity WHERE singleton=1").fetchone()
            if not row:
                return {}
            audience = row[0]
            if getattr(manager.facts, "version", None) and audience != policy.instance:
                return {}
        for start in range(0, len(keys), 400):
            chunk = keys[start:start+400]
            slots = ",".join("?" for _ in chunk)
            turns = {}
            if ledger:
                # Membership today cannot confer access to an earlier audience.
                for mid, turn, speaker in db.execute(f"""
                    SELECT t.user_id,t.turn_id,NULL FROM v3_turns t JOIN v3_audience p USING(turn_id)
                    WHERE p.instance=? AND t.source=? AND t.user_id IN ({slots})
                    UNION ALL
                    SELECT r.message_id,t.turn_id,r.speaker FROM v3_replies r
                    JOIN v3_attempts a ON a.id=r.attempt JOIN v3_turns t USING(turn_id)
                    JOIN v3_audience p USING(turn_id) JOIN messages m ON m.id=t.user_id
                    WHERE p.instance=? AND t.source=? AND r.message_id IN ({slots})""",
                    (audience, stream, *chunk, audience, stream, *chunk)):
                    turns[mid] = (turn, speaker)
            for mid, ts, role, text in db.execute(select + f"id IN ({slots})", chunk):
                if reflection:
                    text = policy.filter_content(stream, mid, text, purpose=view)
                if ledger and stream.startswith("group:") and mid not in turns:
                    continue
                if text:
                    matches[mid] = (ts, role, message_hash(text), view.masks.get(mid), text, turns.get(mid))
    return matches


def _valid_ref(ref):
    return (isinstance(ref, dict) and isinstance(ref.get("source"), str)
            and type(ref.get("id")) is int and 0 < ref["id"] < 2**63)


def _permitted(ref, matches, profile):
    if not _valid_ref(ref):
        return False
    record = matches.get(ref["source"], {}).get(ref["id"])
    if not record:
        return False
    ts, role, digest, masks, text, turn = record
    if role not in ("assistant", "user") or ts != ref.get("timestamp") or role != ref.get("speaker_role", ref.get("role")):
        return False
    if ref.get("turn_id") and (not turn or ref["turn_id"] != turn[0]):
        return False
    if role == "assistant" and ref["source"].startswith("group:"):
        if not turn or turn[1] != profile or ref.get("speaker", profile) != profile:
            return False
    if not ref.get("content_hash") or (not masks and digest != ref["content_hash"]):
        return False
    if not masks and not any(k in ref for k in ("start_char", "end_char", "quote_hash")):
        return True
    # A new mask may change the whole-message hash. Only the exact original
    # interval can still prove a citation, never a second occurrence.
    start, end = ref.get("start_char"), ref.get("end_char")
    return (type(start) is int and type(end) is int and 0 <= start < end <= len(text)
            and not intersects_mask(masks, start, end)
            and message_hash(text[start:end]) == ref.get("quote_hash"))


_REF_FIELDS = frozenset(("source", "id", "timestamp", "speaker_role", "role", "assertion",
                         "start_char", "end_char", "content_hash", "quote_hash", "turn_id",
                         "local_date", "timezone", "speaker"))


def _project(fact, visible):
    # Keep record_version and the previous archive flag used by topics._matches.
    evidence = [{k: v for k, v in ref.items() if k in _REF_FIELDS} for ref in fact.evidence]
    related = [key for key in fact.related_ids if isinstance(key, str) and key in visible]
    if (not fact.versions and not fact.archive_note and not fact.review_note
            and evidence == fact.evidence and related == fact.related_ids):
        return fact
    versions = [{"archived": isinstance(v, dict) and v.get("archived") is True} for v in fact.versions]
    result = replace(fact, versions=versions, evidence=evidence, related_ids=related,
                     archive_note="", review_note="")
    result._action_revision = fact_action_revision(fact)
    return result


class _Projection(list):
    """Carry the read guard to the catalog without changing or serializing fact evidence."""

    def __init__(self, facts, verify):
        super().__init__(facts)
        self.verify = verify


def _verify(manager, policy, evidence, current, stamp, *, stored=False):
    """Batch the references of each independently releasable fact or command."""
    streams = defaultdict(set)
    for refs in evidence.values():
        for ref in refs:
            if _valid_ref(ref):
                streams[ref["source"]].add(ref["id"])
    initial = policy.stream_versions([*streams, "@merge"])
    matches = {}
    for stream, ids in streams.items():
        try:
            matches[stream] = _verify_stream(manager, policy, stream, ids)
        except (OSError, ValueError, AttributeError, TypeError, sqlite3.Error):
            matches[stream] = {}
    detached = policy.retained(streams.get("single", ())) if stored else set()

    def available(ref):
        if _permitted(ref, matches, policy.profile):
            return True
        return _valid_ref(ref) and policy.retains(ref, detached)

    valid = {key for key, refs in evidence.items() if all(available(r) for r in refs)}
    if not current() or policy.stream_versions(initial) != initial:
        return set()
    policy.track(initial, {r["source"] for key in valid for r in evidence[key]}, stamp)
    return valid


def blocked_digests(db, facts, *, management=False):
    """An extra consolidation quote is required even when all members remain visible."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_changes'").fetchone():
        return set()
    evidence = defaultdict(list)
    blocked = set()
    for did, raw, review in db.execute("""
            SELECT result_id,evidence,change_id FROM v3_changes
            JOIN topic_digest d ON d.id=result_id
            LEFT JOIN v3_review_undo ON change_id=operation_id
            WHERE action='consolidate' AND NOT d.stale"""):
        try:
            refs = json.loads(raw)
        except (ValueError, TypeError):
            refs = None
        if refs == [] and review:
            continue  # Host review relies solely on the checked coverage.
        if not isinstance(refs, list) or not refs or not all(map(_valid_ref, refs)):
            blocked.add(did)
        else:
            evidence[did].extend(refs)
    if evidence:
        if isinstance(facts, _Projection):
            blocked.update(evidence.keys() - facts.verify(evidence, stored=True))
        else:
            # Raw management reads have no authority to open group or reflection streams.
            blocked.update(did for did, refs in evidence.items()
                           if not management or any(r["source"] != "single" for r in refs))
    return blocked


def is_legacy_inherited(fact):
    """Presentation hint on an authorized copy only. Never a write credential."""
    return getattr(fact, "_legacy_inherited", False) is True


def _inherited(store, version, rules, stamp):
    with store._connection(write=False) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_legacy_inheritance'").fetchone():
            return {}
        return dict(db.execute("""SELECT fact_id,revision FROM v3_legacy_inheritance
            WHERE instance=? AND generation=? AND epoch=? AND policy_version=? AND source_epoch=?""",
            (version.profile_instance, version.generation, store.registry.generation_epoch(version), rules, stamp)))


def authorized(manager, *, active=False, history=False):
    """The only model-facing fact projection, including scoped legacy grants."""
    from .host import is_v3
    from .store import V3Store

    def permissions():
        cfg = getattr(manager, "_cfg", {})
        return (cfg.get("enabled", True), cfg.get("group_chat_merge_into_history"),
                cfg.get("reflection_history_enabled"))

    settings = permissions()
    if not is_v3(manager) or not settings[0] or type(active) is not bool or type(history) is not bool:
        return []
    version, store = manager.engine_version, manager.facts
    root, profile = manager._storage_root, manager._profile_id
    stamp = epoch(root)
    if stamp is None:
        return []
    policy = SourcePolicy(root, version.profile_instance, profile_id=profile)
    if not policy.permits_projection():
        return []
    if isinstance(store, V3Store):
        if store.version != version or version.profile_id != profile or store.registry.root != Path(root).absolute():
            return []
        token, facts = store.read_snapshot()
    else:
        facts = store.get_all()
    # An agent can record its own observations without attributing them to a user.
    # Imported notes still use the original import permissions.
    personal = {f.id for f in facts if f.source == "agent" and f.subject == "self" and not f.evidence}
    grants = {}
    if isinstance(store, V3Store) and any(not f.evidence and not f.is_manual for f in facts):
        if personal:
            from .legacy_topics import _has_ids
            with store._connection(write=False) as db:
                if _has_ids(db):
                    personal.difference_update(row[0] for row in db.execute("SELECT fact_id FROM v3_legacy_ids"))
        rules = policy.memory_version()
        grants = _inherited(store, version, rules, stamp)
    allowed = {"consolidated", "archived"} if history and not active else {"consolidated"}
    now = time.time()
    candidates = [f for f in facts if not f.merged_into and not f.timeline.get("hidden")
                  and (f.expires_at is None or f.expires_at > now)
                  and (f.evidence or f.id in personal or (f.is_manual and f.source == "manual")
                       or (not f.archived and not f.is_manual and f.id in grants
                           and (f.source != "reflection" or settings[2])
                           and grants[f.id] == fact_action_revision(f)))
                  and ((not f.archived and not f.archive_reason)
                       or (not active and f.archived and f.archive_reason in allowed))]

    def current():
        return (manager.engine_version == version and manager.facts is store and manager._profile_id == profile
                and manager._storage_root == root and epoch(root) == stamp and permissions() == settings
                and policy.permits_projection() and (not grants or policy.memory_version() == rules)
                and (not isinstance(store, V3Store) or store.snapshot_current(token)))

    checks = []

    def verify(evidence, *, stored=False):
        valid = _verify(manager, policy, evidence, current, stamp, stored=stored)
        checks.append((stored, {k: evidence[k] for k in valid if evidence[k]}))
        return valid

    def recheck():
        # Message bodies and digest quotations may lack a reliable change token.
        return current() and all(_verify(manager, policy, refs, current, stamp, stored=stored) == refs.keys()
                                 for stored, refs in checks if refs)

    visible = verify({f.id: f.evidence for f in candidates}, stored=True)
    projected = _Projection((_project(f, visible) for f in candidates if f.id in visible), verify)
    for f in projected:
        if not f.evidence and not f.is_manual and f.id in grants:
            f._legacy_inherited = True
    projected.recheck = recheck
    return projected
