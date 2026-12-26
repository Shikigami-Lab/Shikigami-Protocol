"""Read-only V3 recall. All channels operate on the same authorized projection."""
from collections import Counter
from copy import deepcopy
from itertools import islice
import time

from src.config.memory_v3 import DEFAULTS

from .. import source_guard
from ..engine import StaleEngine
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


def shareable(f):
    # Private project entries have a separate sharing grant and resolution path.
    return not (f.timeline.get("hidden") or f.timeline.get("project_id"))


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


def prompt_slots(view, matches, trace, limit, excluded):
    """Supplement search results only for the prompt, never for search tools."""
    active = [f for f in view.allowed if not f.archived and f.id not in excluded]
    seen = set()

    def unique(rows):
        for f in rows:
            key = (f.subject, topics._event(f) or f.id)
            if key not in seen or trace["reasons"].get(f.id) == "exact":
                seen.add(key)
                yield f

    pins = [f for f in active if f.pinned]
    seen.update((f.subject, topics._event(f) or f.id) for f in pins)
    cfg = view.settings
    exact = "exact" in trace["reasons"].values()
    match_limit = limit if exact else min(limit, cfg.get("semantic_fact_quota", DEFAULTS["semantic_fact_quota"]))
    matched = list(islice(unique(matches), match_limit))
    places = limit - len(matched)
    now = time.time()
    window = cfg.get("recent_days", DEFAULTS["recent_days"]) * 86400
    candidates = (f for f in active if not f.pinned and 0 <= now - f.updated_at < window)
    # A small scene override should retain a query match even for a topic-only query.
    reserve = int(not matched and bool(view.topic_candidates))
    quota = 0 if exact else min(places - reserve, cfg.get("recent_fact_quota", DEFAULTS["recent_fact_quota"]))
    recent = list(islice(unique(sorted(candidates, key=lambda f: (-f.updated_at, f.id))), quota))
    extra = 0 if exact else min(places - len(recent), cfg.get("topic_member_limit", DEFAULTS["topic_member_limit"]))
    members = list(islice(unique(view.topic_candidates), extra))
    selected = pins + matched + recent + members
    for f in pins:
        trace["reasons"].setdefault(f.id, "pinned")
    for f in recent:
        trace["reasons"][f.id] = "recent"
    for f in members:
        trace["reasons"][f.id] = "member"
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
        self.topic_candidates = []
        self.manager = manager
        self.store = manager.facts
        self.stamp = read_stamp(manager)
        self.settings = deepcopy(manager._cfg)
        self.original = visibility.authorized(manager, active=not details)
        self.allowed = [f for f in self.original if shareable(f)] if proactive else self.original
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
        view.topic_candidates = []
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
    elif not details or view.manager is not manager:
        raise ValueError("Incompatible chat view")
    allowed = view.allowed
    active = [f for f in allowed if not f.archived and f.id not in exclude]
    chat = details and not proactive
    pins = {f.id for f in active if f.pinned} if separate_pins else set()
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
            manager, view, active, query, chat, proactive, limit, preview, allow_remote, trace, pins, separate_pins)
        if view.settings.get("vector_enabled") and not preview and not view.current(manager, verify=True):
            return [], [], dict(trace, invalidated=True)
        topic_vectors = lexical.topic_hits(view.entries.values(), query, topic_vectors, matched=lexical_topics)
    settings = view.settings if chat or proactive else {}
    previous = []
    if context and settings.get("context_turns", 2) and not (exact or topic):
        previous = lexical.fact_hits(active, context)
        for tid in lexical.topic_hits(view.entries.values(), context, [], matched=lexical_topics):
            if tid not in topic_vectors:
                topic_vectors.append(tid)
    seeds = list(dict.fromkeys([*_rrf_merge(direct, semantic), *previous]))
    current_topics = [topic] if topic else topic_vectors
    prior = _context_scores(context, seeds, current_topics[:limit], view, facts) if (chat or proactive) and not exact else {}
    # Previous turns contribute an independent, lower-ranked channel even
    # with weak current hits. Never give that channel a remote embedding.
    prior_candidates = set(previous[:limit])
    if previous:
        prior = dict(prior)
        for key in previous[:limit]:
            if key in facts and key not in pins:
                prior.setdefault(key, 1.0)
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
    result = _rank_channels(facts, exact, direct, semantic, current_topics, view,
                            not query and not context,
                            limit, details, proactive, trace, view.settings, prior, lexical_topics, prior_candidates,
                            for_prompt=separate_pins)
    if not view.current(manager, verify=bool(trace["links"])):
        return [], [], dict(invalidated=True)
    result[2]["reasons"].update(dict.fromkeys(exact_pins, "exact"))
    view.topic_hits = topic_vectors
    if directory is not None:
        directory.extend((tid, e["name"]) for tid, e in view.entries.items())
    return result


def _semantic(manager, view, active, query, chat, proactive, limit, preview, allow_remote, trace, pins, for_prompt):
    vectors, topic_vectors = [], []
    vector_slots = max(0, int(manager._cfg.get("semantic_fact_quota", DEFAULTS["semantic_fact_quota"]))) if chat or proactive else limit
    topic_search = for_prompt and view.settings.get("topic_member_limit", DEFAULTS["topic_member_limit"])
    if query and view.allowed and not preview and (vector_slots or topic_search) and manager._cfg.get("vector_enabled"):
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
        if not for_prompt and key not in pins:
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
                   limit, details, proactive, trace, settings, prior, lexical_topics, prior_candidates=(), *, for_prompt=False):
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
    # Keep prior-turn matches distinct from evidence for the current query.
    for rank, (key, strength) in enumerate(prior.items(), 1):
        if key in facts and key not in body and key in prior_candidates:
            scores[key] += .15 * strength / (rrf_offset + rank)
            reasons[key] = "context"
            channels.setdefault(key, {})["context"] = rank
        elif key in body:
            scores[key] += .15 * strength / (rrf_offset + 1)
            channels[key]["context"] = rank
    member_limit = min(limit, settings.get("topic_member_limit", DEFAULTS["topic_member_limit"]) if chat or proactive else 3)
    topic_rank = {}
    def member_order(key):
        return -prior.get(key, 0), -facts[key].updated_at, key

    summaries = []
    for rank, tid in enumerate(topic_hits[:limit], 1):
        entry = view.entries[tid]
        if details:
            summaries.extend((tid, entry["name"], part.strip())
                             for part in entry["summary"].splitlines() if part.strip())
        pool = view.members[tid] & facts.keys()
        if for_prompt:
            # The same fact may belong to several topics. Reuse its query score
            # and the best matching topic without another vector request.
            if body and tid not in lexical_topics:
                pool &= prior.keys() | body
            for key in pool:
                topic_rank.setdefault(key, rank)
        elif not body:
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
    if for_prompt and member_limit:
        ordered = sorted(topic_rank, key=lambda k: (-scores[k], topic_rank[k], member_order(k)))
        view.topic_candidates = [facts[k] for k in ordered]
    for k in trace["links"]:
        if k not in scores:
            scores[k], reasons[k] = .009, "linked"
    if proactive and unprompted and not details:
        fuse(sorted(facts, key=lambda k: (-facts[k].updated_at, k))[:limit], "recent")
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
