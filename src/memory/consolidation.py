"""Lossless, reversible consolidation of completed event details."""
from collections import defaultdict
from src.memory.timeline_query import enabled


def eligible_groups(facts, config=None):
    if not enabled(config):
        return {}
    buckets = defaultdict(list)
    for f in facts:
        if f.timeline and f.is_active():
            buckets[f.timeline["id"]].append(f)
    return {key: tuple(sorted(f.id for f in group))
            for key, group in buckets.items()
            if 2 <= len(group) <= 12 and len({f.event_date for f in group}) == 1
            and sum(len(f.content) for f in group) <= 900
            and all(f.subject == "user" and f.event_date and f.status_on() == "completed"
                    and f.evidence and all(r.get("source") == "single" for r in f.evidence)
                    and not (f.pinned or f.is_manual or f.curation_protected) for f in group)}


def propose(batch, decisions):
    """Only unanimous whole-event decisions may move source facts into history."""
    grouped = {i for ids in batch.groups for i in ids}
    for ids in batch.groups:
        selected = [(f, item) for (f, _), item in zip(batch.pairs, decisions) if f.id in ids]
        if len(selected) != len(ids) or not all(item["action"] == "consolidate" for _, item in selected):
            continue
        if set(ids) & batch.representatives:
            continue
        representative = max(selected, key=lambda pair: (pair[0].weight, pair[0].id))[0]
        for f, item in selected:
            item["members"] = ids
            item["representative"] = representative.id
            if f.id != representative.id:
                item.update(action="archive", archive_reason="consolidated")
    for (f, _), item in zip(batch.pairs, decisions):
        if "members" in item:
            if item["action"] == "consolidate":
                item["action"] = "keep"
        elif (f.timeline and item["action"] == "archive" and f.id not in grouped
              and f.status_on() == "completed" and f.event_date):
            # Explicit history retains completed events after daily context retirement.
            item["archive_reason"] = "event_history"
        elif (f.timeline and item["action"] == "archive" and f.id not in grouped
              and f.status_on() not in ("planned", "postponed", "unconfirmed")):
            # Independent, non-measured details follow ordinary archive decisions.
            continue
        elif f.timeline and item["action"] != "keep":
            item.update(action="keep", target_id=None, archive_reason=None,
                        reason="Preserve independent event evidence")
        elif item["action"] == "consolidate":
            raise ValueError("Expected a complete event")


def register(facts, items, state, revision, conflict, config=None):
    if not any("members" in i for i in items):
        return
    eligible = set(eligible_groups(facts, config).values())
    selected = {i["fact_id"]: i for i in items}
    for item in items:
        if "members" not in item:
            continue
        ids = tuple(item["members"])
        if ids not in eligible or not all(selected.get(i, {}).get("members") == ids for i in ids):
            raise conflict("Apply a complete, unchanged event")
        if item["fact_id"] == item["representative"]:
            state.setdefault("event_groups", {})[item["representative"]] = dict(
                members=list(ids), revision=revision)


def undo(fact, facts, state, conflict):
    if fact.archive_reason != "consolidated":
        return [fact]
    lookup = {f.id:f for f in facts}
    for rep, entry in state.get("event_groups", {}).items():
        if fact.id not in entry["members"]:
            continue
        members = [lookup.get(i) for i in entry["members"] if i != rep]
        if rep not in lookup or not lookup[rep].is_active() or any(
            f is None or f.archive_revision != entry["revision"] or f.archive_reason != "consolidated"
            for f in members
        ):
            raise conflict("Some event sources changed")
        del state["event_groups"][rep]
        return members
    raise conflict("Missing event receipt")


def render(facts, selected, config=None):
    """Rebuild the event from valid members; never persist a duplicate body."""
    from copy import deepcopy
    if not enabled(config):
        return selected
    result = []
    for f in selected:
        if not f.timeline:
            result.append(f)
            continue
        extra = [r for r in facts if r.archive_reason == "consolidated"
                 and r.timeline.get("id") == f.timeline["id"] and r.archived]
        if extra:
            f = deepcopy(f)
            f.content = " · ".join(dict.fromkeys([f.content]+[r.content for r in extra]))
        result.append(f)
    return result


def reconcile_groups(facts, state):
    """Dissolve a stale aggregate on source edits, retaining only valid siblings."""
    from src.memory.long_term_store import fact_action_revision
    groups = state.get("event_groups")
    if not groups:
        return
    lookup = {f.id:f for f in facts}
    for rep, entry in list(groups.items()):
        current = {i:fact_action_revision(lookup[i]) for i in entry["members"] if i in lookup}
        if "versions" not in entry:
            entry["versions"] = current
            continue
        if current == entry["versions"]:
            continue
        for i in entry["members"]:
            f = lookup.get(i)
            if f and f.archive_reason == "consolidated":
                f.archived = False
                f.archive_reason = f.archive_revision = f.archive_note = ""
        del groups[rep]
        state["index_cleanup_pending"] = entry["revision"]
