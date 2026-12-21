"""Compute the topic directory from visible members, without a second fact database."""

import hashlib
from collections import defaultdict

from src.memory.long_term_store import fact_action_revision
from src.memory.timeline_query import enabled, label


def _digest(manager, group, operation):
    parts = [manager._profile_id, operation]
    parts.extend(sorted(fact_action_revision(f) for f in group))
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _visible(f):
    return f.is_active() or f.archive_reason in {"consolidated", "event_history"}


def _can_import(f):
    return (
        not f.timeline
        and f.is_active()
        and not f.is_manual
        and not f.pinned
        and not f.curation_protected
        and f.source == "auto"
        and f.subject == "user"
        and f.kind in {"event", "experience"}
        and f.event_date
        and f.status_on() == "completed"
        and any(r.get("speaker_role") == "user" for r in f.evidence)
        and all(r.get("source") == "single" for r in f.evidence)
    )


def migrate(manager, expected=None, undo=False):
    """Explicit, reversible directory references. Do not infer that two old notes are two visits."""
    revision, cursors, facts, state = manager.facts.curation_snapshot()
    if undo:
        target = [f for f in facts if f.timeline.get("legacy") and _visible(f)]
    else:
        target = [f for f in facts if _can_import(f)]
    sig = _digest(manager, target, "undo" if undo else "index")
    if expected is not None:
        if sig != expected:
            raise ValueError("Inventory changed")
        for f in target:
            f.timeline = (
                {}
                if undo
                else {
                    "id": "legacy_" + f.id,
                    "topic": label(f.category or "other"),
                    "activity": "legacy",
                    "metrics": [],
                    "legacy": True,
                }
            )
        if target and not manager.facts.apply_curation(revision, facts, cursors, state):
            raise ValueError("Changed during migration")
    return {"revision": sig, "count": len(target)}


def relabel(manager, event_id, expected, name, undo):
    revision, cursors, facts, state = manager.facts.curation_snapshot()
    group = [f for f in facts if f.timeline.get("id") == event_id and _visible(f)]
    if not group or _digest(manager, group, event_id) != expected:
        raise ValueError("Event changed")
    for f in group:
        meta = f.timeline
        if undo:
            if "previous_topic" not in meta:
                raise ValueError("Missing prior topic")
            meta["topic"] = meta.pop("previous_topic")
        else:
            new = label(name)
            if new == meta["topic"]:
                raise ValueError("Same topic")
            meta["previous_topic"], meta["topic"] = meta["topic"], new
    # Reclassifying a whole event is not an edit of its evidence or membership.
    ids = {f.id for f in group}
    for receipt in state.get("event_groups", {}).values():
        if set(receipt["members"]).issubset(ids):
            receipt.pop("versions", None)
    if not manager.facts.apply_curation(revision, facts, cursors, state):
        raise ValueError("Concurrent edit")


def catalog(manager):
    if not enabled(manager._cfg) or not manager._cfg.get("enabled"):
        return {"topics": [], "unlinked": 0}
    topics = defaultdict(dict)
    groups = defaultdict(list)
    unlinked = 0
    for fact in manager.facts.get_all():
        if not _visible(fact):
            continue
        meta = fact.timeline
        if not meta:
            unlinked += 1
            continue
        groups[meta["id"]].append(fact)
        group = topics[(fact.subject, meta["topic"])]
        item = group.setdefault(
            meta["id"],
            {
                "event_id": meta["id"],
                "activity": meta["activity"],
                "entity": meta.get("entity"),
                "details": [],
            },
        )
        item["details"].append(
            {
                "id": fact.id,
                "content": fact.contextual_content(),
                "date": fact.event_date,
                "status": fact.status_on(),
                "metrics": meta.get("metrics", []),
                "archived": fact.archived,
                "invalid": meta.get("invalid_metrics", 0),
            }
        )
    rows = []
    for (subject, name), events in sorted(topics.items()):
        ordered = sorted(
            events.values(), key=lambda x: max(d["date"] or "" for d in x["details"]), reverse=True
        )
        for event in ordered:
            members = groups[event["event_id"]]
            event["revision"] = _digest(manager, members, event["event_id"])
            event["can_undo"] = all("previous_topic" in f.timeline for f in members)
            event["legacy"] = any(f.timeline.get("legacy") for f in members)
        rows.append({"subject": subject, "name": name, "event_count": len(ordered), "events": ordered})
    return {"topics": rows, "unlinked": unlinked}
