"""Read-only V3 recall. All channels operate on the same authorized projection."""
from collections import Counter
from copy import deepcopy
import time

from .. import activation, source_guard
from ..engine import StaleEngine
from ..fact_operations import normalize
from ..long_term_store import LongTermFact
from ..source_policy import SourcePolicy
from . import lexical, topics, visibility
from ..recall import _rrf_merge
from .host import is_v3


def guarded(manager, read, *, session=None, app=None):
    """Discard the whole read (including its diagnostics) on an authority change."""
    from .queries import read_stamp
    if not is_v3(manager) or not manager._cfg.get("enabled"):
        return None
    version, root, store = manager.engine_version, manager._storage_root, manager.facts
    profile = manager._profile_id
    policy = SourcePolicy(root, version.profile_instance, profile_id=profile)
    if not policy.permits_projection():
        return None
    snapshot = policy.snapshot("single")
    stamp = source_guard.epoch(root)

    def current():
        return (manager.engine_version == version and manager.facts is store
                and manager._profile_id == profile and manager._storage_root == root
                and manager._cfg.get("enabled") and source_guard.epoch(root) == stamp
                and (session is None or (session.profile_id == profile and not getattr(session, "retired", False)))
                and (app is None or app.state.memory_managers.get(profile) is manager))

    if stamp is None or not current():
        return None
    try:
        before = read_stamp(manager)
        with snapshot.capture():
            result = read()
        if current() and snapshot.current() and read_stamp(manager) == before:
            # Preserve the outer delivery guard when nested inside chat assembly.
            policy.track(snapshot.versions, set(snapshot.versions), stamp)
            return result
    except (StaleEngine, ValueError):
        pass
    return None


def _personal(f):
    # Project material has a separate, permission-checked sharing channel.
    return (f.subject == "user" and f.source == "auto" and f.evidence
            and normalize(f.category) not in ("project", "personal_project", "ai_insight")
            and not f.timeline.get("project_id") and not f.timeline.get("hidden")
            and f.status_on() not in ("planned", "cancelled", "postponed", "unconfirmed")
            and all(r["source"] == "single" and r.get("speaker_role", r.get("role")) == "user"
                    for r in f.evidence))


def _neighbors(db, facts, seeds, trace, verify=None, *, seed_limit=3, link_limit=2, pins=()):
    if not seed_limit or not link_limit:
        return
    matched = set(seeds)
    rows = (edge for src in seeds[:seed_limit] for edge in db.execute(
        "SELECT src,dst,relation,version,evidence FROM topic_edge WHERE src=? AND active", (src,)))
    for key, other, relation, _ in topics.supported_edges(db, facts, rows, verify):
        seed, f = facts[key], facts[other]
        if (other in matched or other in pins or f.archived or f.subject != seed.subject or seed.archived
                or relation not in ("related_to", "continues", "caused_by")
                or f.status_on() in ("unconfirmed", "postponed", "cancelled")
                or f.character_only != seed.character_only):
            continue
        trace["links"].setdefault(other, {"anchor": key, "via": relation})
        if len(trace["links"]) >= link_limit:
            return


def _select_events(facts, scores, exact, limit, trace):
    seen, chosen = set(), []
    for key in sorted(scores, key=lambda k: (k not in exact, -scores[k], k)):
        if len(chosen) >= limit:
            break
        f = facts[key]
        identity = (f.subject, topics._event(f) or f.id)
        if identity in seen:
            trace["skipped"].append({"id": key, "reason": "duplicate"})
            continue
        seen.add(identity)
        chosen.append(f)
    return chosen


def prompt_slots(view, matches, trace, limit, excluded, *, ase=False):
    """Supplement search results only for the prompt, never for search tools."""
    active = [f for f in view.allowed if not f.archived and f.id not in excluded]
    if ase:
        # Pinning does not turn a plan, third-party statement or project into
        # a safe conversation starter. Only use enduring first-party context.
        active = [f for f in active if f.kind in ("", "stable")
                  and not (f.event_date or f.occurred_from or f.occurred_to or f.event_status
                           or f.expires_at or f.timeline.get("project_id"))
                  and (_personal(f) or (f.pinned and f.is_manual and f.source == "manual"
                       and not f.evidence and f.subject == "user"
                       and normalize(f.category) not in ("project", "personal_project", "ai_insight")))]
    seen = set()

    def unique(rows):
        for f in rows:
            key = (f.subject, topics._event(f) or f.id)
            if key not in seen or trace["reasons"].get(f.id) == "exact":
                seen.add(key)
                yield f

    pins = [f for f in active if f.pinned]
    seen.update((f.subject, topics._event(f) or f.id) for f in pins)
    matched = list(unique(matches))
    now = time.time()
    window = view.settings.get("recent_days", 3) * 86400
    # Keep the strongest current hit even under a one-row override.
    available = max(0, limit - int(bool(matched)))
    # An explicit fact/event lookup gets only the selected record and independent pins.
    quota = 0 if "exact" in trace["reasons"].values() else min(
        available, view.settings.get("recent_fact_quota", 3))
    candidates = (f for f in active if not f.pinned and (
        f.category in ("habit", "preference", "taboo") if ase else 0 <= now - f.updated_at < window))
    recent = []
    if quota:
        for f in unique(sorted(candidates, key=lambda f: (-f.weight, -f.updated_at, f.id))):
            recent.append(f)
            if len(recent) == quota:
                break
    selected = pins + matched[:limit - len(recent)] + recent
    for f in pins + recent:
        reason = "pinned" if f.pinned else "stable" if ase else "recent"
        trace["reasons"].setdefault(f.id, reason)
    keys = {f.id for f in selected}
    for name in ("reasons", "channels"):
        trace[name] = {k: v for k, v in trace[name].items() if k in keys}
    return selected


class RecallView:
    """A single audience and read scope. No open transaction during encoding."""

    def __init__(self, manager, *, details, proactive=False):
        from .queries import read_stamp
        from .read_guard import bind_expiry
        self.topic_hits = []
        self.manager = manager
        self.store = manager.facts
        self.stamp = read_stamp(manager)
        self.settings = deepcopy(manager._cfg)
        self.original = visibility.authorized(manager, active=not details)
        self.allowed = [f for f in self.original if _personal(f)] if proactive else self.original
        self.expiry = min((f.expires_at for f in self.allowed if f.expires_at is not None),
                          default=float("inf"))
        bind_expiry(manager, self.expiry)
        with manager.facts._connection(write=False) as db:
            self.versions = self._versions(db)
            self.entries, self.roots, self.members = topics._catalog(db, self.allowed)

    @staticmethod
    def _versions(db):
        from .store import projection_revisions
        return projection_revisions(db)

    def current(self, manager, *, verify=False, stamp=None):
        from .queries import read_stamp
        if (manager is not self.manager or manager.facts is not self.store
                or manager._cfg != self.settings or time.time() >= self.expiry):
            return False
        if stamp is not None and stamp != self.stamp:
            return False
        # Compare both snapshots. A fact write between authorization and
        # directory capture must not be hidden by the later counter.
        stamp = read_stamp(manager, include_catalog=True)
        if (stamp[1] != self.versions
                or (stamp[0], self.versions[0], *stamp[2:]) != self.stamp):
            return False
        if verify and self.original and not self.original.recheck():
            return False
        return time.time() < self.expiry


def ranked(manager, query, *, limit, context="", proactive=False, details=False, preview=False, allow_remote=False,
           exclude=(), directory=None):
    return _ranked(manager, query, limit=limit, context=context, proactive=proactive, details=details,
                   preview=preview, allow_remote=allow_remote, exclude=exclude, directory=directory)


def _ranked(manager, query, *, limit, context="", proactive=False, details=False, preview=False,
            allow_remote=False, exclude=(), directory=None, view=None, separate_pins=False):
    """Return facts, related digest paragraphs and body-free diagnostics."""
    trace = dict(links={}, skipped=[], reasons={}, summaries=[], channels={})
    if view is not None:
        view.topic_hits = []
    query = query.strip()
    if limit <= 0:
        if proactive and directory is not None and manager._cfg.get("topic_directory_limit", 40):
            catalog = RecallView(manager, details=details, proactive=True)
            if not catalog.current(manager, verify=True):
                return [], [], dict(trace, invalidated=True)
            directory.extend((tid, e["name"]) for tid, e in catalog.entries.items())
        return [], [], trace
    if not query and not context and not proactive:
        return [], [], trace
    if view is None:
        view = RecallView(manager, details=details, proactive=proactive)
    elif not details or proactive or view.manager is not manager:
        raise ValueError("Incompatible chat view")
    allowed = view.allowed
    active = [f for f in allowed if not f.archived and f.id not in exclude]
    chat = details and not proactive
    pins = {f.id for f in active if f.pinned} if separate_pins and chat else set()
    facts = {f.id: f for f in active}
    exact = set()
    for f in allowed:
        if query and query in (f.id, f.timeline.get("id"), f.timeline.get("event_id")) and f.id not in exclude:
            facts[f.id] = f
            exact.add(f.id)
    topic = None if exact else view.roots.get(query)
    direct, semantic, topic_vectors = [], [], []
    lexical_topics = set()
    if not exact and topic is None:
        direct = lexical.fact_hits(active, query)
        semantic, topic_vectors = _semantic(
            manager, view, active, query, chat, proactive, limit, preview, allow_remote, trace, pins)
        if view.settings.get("vector_enabled") and not preview and not view.current(manager, verify=True):
            return [], [], dict(trace, invalidated=True)
        topic_vectors = lexical.topic_hits(view.entries.values(), query, topic_vectors, matched=lexical_topics)
    settings = view.settings if chat or proactive else {}
    # Reflection can end with a content-free acknowledgement. Fall back to
    # local evidence only; never embed prior messages or displace a new topic.
    if proactive and context and settings.get("context_turns", 2) and not (
            exact or topic or direct or semantic or topic_vectors):
        previous = lexical.fact_hits(active, context)
        earlier_topics = lexical.topic_hits(view.entries.values(), context, [], matched=lexical_topics)
        if previous or earlier_topics:
            direct, topic_vectors = previous, earlier_topics
    seeds = _rrf_merge(direct, semantic)
    current_topics = [topic] if topic else topic_vectors
    prior = _context_scores(context, seeds, current_topics[:limit], view, facts) if (chat or proactive) and not exact else {}
    if seeds and settings.get("linked_fact_limit", 2) and settings.get("link_seed_limit", 3):
        with manager.facts._connection(write=False) as db:
            _neighbors(db, facts, seeds, trace, getattr(view.original, "verify", None),
                       seed_limit=settings.get("link_seed_limit", 3), link_limit=settings.get("linked_fact_limit", 2),
                       pins=pins)
    # Pins can find neighbors, but prompt_slots already supplies them. Reserve
    # the topic, event and output slots for additional facts.
    exact_pins = exact & pins
    if pins:
        for key in pins:
            facts.pop(key)
        exact -= pins
        direct = [k for k in direct if k not in pins]
        semantic = [k for k in semantic if k not in pins]
    history = activation.history(manager) if chat or proactive else {}
    result = _rank_channels(facts, exact, direct, semantic, current_topics, view,
                            not query and not context,
                            limit, details, proactive, trace, history, view.settings, time.time(), prior, lexical_topics)
    if not view.current(manager, verify=bool(trace["links"])):
        return [], [], dict(invalidated=True)
    result[2]["reasons"].update(dict.fromkeys(exact_pins, "exact"))
    view.topic_hits = topic_vectors
    if directory is not None:
        directory.extend((tid, e["name"]) for tid, e in view.entries.items())
    return result


def _semantic(manager, view, active, query, chat, proactive, limit, preview, allow_remote, trace, pins):
    vectors, topic_vectors = [], []
    vector_slots = max(0, int(manager._cfg.get("semantic_fact_quota", 2))) if chat or proactive else limit
    if query and view.allowed and not preview and vector_slots and manager._cfg.get("vector_enabled"):
        try:
            from .vectors import RecallInput
            active = RecallInput(active, view)
            if chat or proactive:
                from .vectors import recall_hits
                vectors, topic_vectors = (recall_hits(manager, query, active, allow_remote=True)
                                          if allow_remote else recall_hits(manager, query, active))
            elif active:
                from .vectors import hits
                vectors = list(hits(manager, query, active, allow_remote=True)
                               if allow_remote else hits(manager, query, active))
            if not all(isinstance(ids, (list, tuple)) and all(isinstance(k, str) for k in ids)
                       for ids in (vectors, topic_vectors)):
                raise ValueError("invalid vector hits")
        except Exception:
            trace["vector_error"] = True
            return [], []
    permitted = {f.id for f in active}
    hits = []
    for key in dict.fromkeys(vectors):
        if key not in permitted:
            continue
        if key not in pins:
            if not vector_slots:
                continue
            vector_slots -= 1
        hits.append(key)
    return hits, topic_vectors


def _context_scores(context, seeds, topics_hit, view, facts):
    """Rank only current evidence and members of current topics. No history leaves this process."""
    if not context or not view.settings.get("context_turns", 2) or not (seeds or topics_hit):
        return {}
    pool = set(seeds)
    for tid in topics_hit:
        pool.update(view.members[tid] & facts.keys())
    if not pool:
        return {}
    labels = {}
    for tid, members in view.members.items():
        for key in pool & members:
            labels.setdefault(key, []).append(view.entries[tid]["name"])
    documents = ((k, " ".join([facts[k].content, *labels.get(k, ())])) for k in sorted(pool))
    matches = lexical.scored_hits(documents, context)
    if not matches:
        return {}
    best = matches[0][1]
    return {key: score / best for key, score in matches}


def _rank_channels(facts, exact, direct, semantic, topic_hits, view, unprompted,
                   limit, details, proactive, trace, history, settings, now, prior, lexical_topics):
    chat = details and not proactive
    scores = Counter()
    reasons = trace["reasons"]
    channels = {}

    rrf_offset = 60

    def fuse(keys, reason, weight=1.0):
        for rank, key in enumerate(dict.fromkeys(keys), 1):
            if key in facts:
                scores[key] += weight / (rrf_offset + rank)
                reasons.setdefault(key, reason)
                channels.setdefault(key, {})[reason] = rank

    fuse(semantic, "vector")
    fuse(direct, "bm25")
    body = set(scores)
    # Previous messages may break ties, never introduce a new subject on their own.
    for rank, (key, strength) in enumerate(prior.items(), 1):
        if key in body:
            scores[key] += .15 * strength / (rrf_offset + 1)
            channels[key]["context"] = rank
    member_limit = min(limit, settings.get("topic_member_limit", 3) if chat or proactive else 3)
    def member_order(key):
        return -prior.get(key, 0), -facts[key].updated_at, key

    summaries = []
    for rank, tid in enumerate(topic_hits[:limit], 1):
        entry = view.entries[tid]
        if details:
            summaries.extend((tid, entry["name"], part.strip())
                             for part in entry["summary"].splitlines() if part.strip())
        pool = view.members[tid] & facts.keys()
        if not body:
            representatives = sorted(pool, key=member_order)
            fuse(representatives[:member_limit], "member", 1 / rank)
        elif (chat or proactive) and member_limit:
            # A topic embedding alone can be broad. Require corroboration from
            # the conversation before adding non-matching members as background.
            extra = pool - scores.keys()
            if tid not in lexical_topics:
                extra &= prior.keys()
            ordered = sorted(extra, key=member_order)
            fuse(ordered[:member_limit], "member", .35 / rank)
        fuse(sorted(pool & (body if body else scores.keys())), "topic", .2 / rank)
    for k in trace["links"]:
        if k not in scores:
            scores[k], reasons[k] = .009, "linked"
    if chat and not exact:
        # Rank matching facts here. Independent background is added by prompt_slots.
        quota = min(limit, max(0, int(settings.get("recent_fact_quota", 3))))
        cutoff = now - 86400 * int(settings.get("recent_days", 3))
        recent = [k for k in scores if k in channels and facts[k].updated_at >= cutoff and not facts[k].archived]
        recent.sort(key=lambda k: (-scores[k], -facts[k].updated_at, k))
        fuse(recent[:quota], "recent", .25)
    if proactive and unprompted:
        quota = settings.get("recent_fact_quota", 3) if details else limit
        fuse(sorted(facts, key=lambda k: (-facts[k].weight, -facts[k].updated_at, k))[:quota], "recent")
    if scores and (chat or proactive):
        # Feedback's inferred "used" flag is not confirmation. Only cool recent exposures.
        exposures = {key: [(samples[0][0], False)] for key, samples in history.items()
                     if samples}
        if exposures:
            for k in scores.keys() - exact:
                scores[k] *= activation.multiplier(facts[k], exposures, now, proactive=proactive)
    # Preserve provenance and plan labels without interpreting the question.
    for k in scores.keys() - exact:
        f = facts[k]
        role = {"user": "user", "self": "assistant"}.get(f.subject)
        if f.status_on() == "planned" or (not f.is_manual and f.evidence and not any(
                role and r.get("speaker_role", r.get("role")) == role for r in f.evidence)):
            reasons[k] = "related"
    for k in exact:
        scores[k] += .02
        reasons[k] = "exact"
    selected = _select_events(facts, scores, exact, limit, trace)
    return _result(selected, summaries, scores, reasons, channels, trace)


def _result(selected, summaries, scores, reasons, channels, trace):
    trace["candidates"] = len(scores)
    trace["reasons"] = {f.id: reasons[f.id] for f in selected}
    trace["channels"] = {f.id: channels[f.id] for f in selected if f.id in channels}
    return selected, summaries, trace


def select(manager, query, *, limit=8, context='', proactive=False, allow_remote=False) -> list[LongTermFact]:
    result = guarded(manager, lambda: ranked(manager, query, limit=limit, context=context,
                                            proactive=proactive, allow_remote=allow_remote))
    return result[0] if result else []
