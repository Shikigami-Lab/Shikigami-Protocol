"""Read-only V3 recall. All channels operate on the same authorized projection."""
from collections import Counter
from math import log1p
import re
import time

from .. import activation, source_guard
from ..engine import StaleEngine
from ..fact_operations import normalize
from ..long_term_store import LongTermFact
from ..recall import _rrf_merge
from ..recall_ranking import terms
from ..source_policy import SourcePolicy
from . import topics, visibility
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
            and f.status_on() not in ("cancelled", "postponed", "unconfirmed")
            and all(r["source"] == "single" and r.get("speaker_role", r.get("role")) == "user"
                    for r in f.evidence))


_FILLER = re.compile(
    r"最近|上次|一次|当时|那时|之前|后来|还记得|记得|关于|什么|时候|怎么|多少|"
    r"\b(?:remember|recently|last time|tell|please|many|much)\b", re.I)
_WHEN = re.compile(r"何时|什么时候|哪天|哪年|几月|几号|日期|哪次|上次|最近一次|\b(?:when|date|last time)\b", re.I)


def _keywords(text):
    return terms(_FILLER.sub(" ", text))


def _bm25(bags, query):
    """Binary term frequency on the existing bilingual recall vocabulary."""
    qt = _keywords(query)
    if not qt or not bags:
        return []
    df = Counter(t for bag in bags.values() for t in bag & qt)
    n = len(bags)
    avg = max(1, sum(map(len, bags.values())) / n)
    weight = {t: log1p((n - freq + .5)/(freq + .5)) for t, freq in df.items()}
    score = {k: sum(weight[t] for t in sorted(bag & qt)) / (1 + 1.5*(.25 + .75*len(bag)/avg))
             for k, bag in bags.items() if bag & qt}
    return sorted(score, key=lambda k: (-score[k], k))


_DATE = re.compile(r"(\d{4})[-年/](\d{1,2})[-月/](\d{1,2})")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _exact(query, allowed):
    dates = {f"{y}-{int(m):02}-{int(d):02}" for y, m, d in _DATE.findall(query)}
    numbers = set(_NUMBER.findall(query))
    exact = set()
    for f in allowed:
        if (query in (f.id, f.timeline.get("id"))
                or dates.intersection((f.event_date, f.occurred_from, f.occurred_to))
                or (not dates and numbers and numbers.intersection(_NUMBER.findall(f.content)))):
            exact.add(f.id)
    return dates, exact


def _neighbors(db, facts, seeds, trace):
    refs = {f"{r['source']}:{r['id']}#{r.get('start_char')}-{r.get('end_char')}"
            for f in facts.values() for r in f.evidence if r.get("quote_hash")}
    for key in seeds[:3]:
        seed = facts[key]
        for edge in topics.edges(db, key):
            other = edge["to_id"]
            f = facts.get(other)
            if (not f or f.archived or f.subject != seed.subject or seed.archived
                    or edge["relation"] not in ("related_to", "continues", "caused_by")
                    or not edge["evidence"] or not refs.issuperset(edge["evidence"])
                    or f.status_on() in ("unconfirmed", "postponed", "cancelled")
                    or f.character_only != seed.character_only):
                continue
            trace["links"].setdefault(other, {"anchor": key, "via": edge["relation"]})
            if len(trace["links"]) == 2:
                return


def _diverse(facts, bags, scores, exact, limit, trace):
    remaining = sorted(scores, key=lambda k: (k not in exact, -scores[k], k))[:max(40, limit*3)]
    seen, chosen = set(), []
    while remaining and len(chosen) < limit:
        def utility(k):
            f = facts[k]
            similarity = max((len(bags[k] & bags[p.id]) / max(1, len(bags[k] | bags[p.id]))
                              for p in chosen if f.event_date == p.event_date
                              and f.status_on() == p.status_on()), default=0)
            return k in exact, scores[k] * (1 - .55*similarity)

        key = max(remaining, key=utility)
        remaining.remove(key)
        f = facts[key]
        event = f.timeline.get("id") or f.timeline.get("event_id")
        identity = (f.subject, event or (normalize(f.content), f.event_date, f.status_on()))
        if identity in seen:
            trace["skipped"].append({"id": key, "reason": "duplicate"})
            continue
        seen.add(identity)
        chosen.append(f)
    return chosen


def ranked(manager, query, *, limit, context="", proactive=False, details=False, preview=False, allow_remote=False,
           exclude=(), directory=None):
    """Return facts, related digest paragraphs and body-free diagnostics."""
    trace = dict(links={}, skipped=[], reasons={}, summaries=[], channels={})
    query = normalize(query)
    if limit <= 0 or (not query and not context and not proactive):
        return [], [], trace
    if not proactive and query in ("你好", "您好", "嗨", "早安", "晚安", "hi", "hello", "hey"):
        return [], [], trace
    original = visibility.authorized(manager, active=not details)
    allowed = [f for f in original if _personal(f)] if proactive else original
    active = [f for f in allowed if not f.archived and f.id not in exclude]
    vectors, topic_vectors = [], []
    chat = details and not proactive
    vector_slots = max(0, int(manager._cfg.get("semantic_fact_quota", 2))) if chat else limit
    if query and allowed and not preview and vector_slots and manager._cfg.get("vector_enabled"):
        try:
            if details and not proactive:
                from .vectors import recall_hits
                vectors, topic_vectors = (recall_hits(manager, query, active, allow_remote=True)
                                          if allow_remote else recall_hits(manager, query, active))
            elif active:
                from .vectors import hits
                vectors = list(hits(manager, query, active, allow_remote=True)
                               if allow_remote else hits(manager, query, active))
        except Exception:
            trace["vector_fallback"] = True
        # Optional encoders can outlast an edit or expiry. Never reuse old ranks.
        if visibility.authorized(manager, active=not details) != original:
            return [], [], dict(trace, invalidated=True)

    dates, exact = _exact(query, allowed)
    facts = {f.id: f for f in allowed if f.id not in exclude and not (proactive and f.archived) and
             (f.id in exact or (not dates and not f.archived))}
    exact.intersection_update(facts)
    # Topic labels and tags can repeat the directory verbatim. Require independent evidence.
    bags = {k: terms(" ".join([f.content, *(f.timeline.get(field) or "" for field in ("entity", "activity"))]))
            for k, f in facts.items()}
    direct = _bm25(bags, query)
    words = _keywords(_NUMBER.sub(" ", _DATE.sub(" ", query)))
    overlap = {k: len(bag & words) for k, bag in bags.items()}
    best_match = max(overlap.values(), default=0)
    if best_match >= 3:
        direct = [k for k in direct if overlap[k] > 1 or k in exact]
    scores = Counter()
    reasons = trace["reasons"]
    channels = {}

    def fuse(keys, reason, weight=1.0):
        for rank, key in enumerate(dict.fromkeys(keys), 1):
            if key in facts:
                scores[key] += weight/(60 + rank)
                reasons.setdefault(key, reason)
                channels.setdefault(key, {})[reason] = rank

    fuse(direct, "keyword")
    semantic = [k for k in vectors if k in facts and not facts[k].archived]
    fuse(semantic[:vector_slots] if chat else semantic, "vector")
    # A previous subject can break ties, but cannot fill the remaining slots
    # when a new question has its own content. Keep elliptical follow-ups.
    followup = not words or not chat
    context_hits = _bm25(bags, context)
    fuse((k for k in context_hits if followup or k in scores), "context", .5)
    summaries = []
    with manager.facts._connection(write=False) as db:
        entries, _, members = topics._catalog(db, allowed)
        if directory is not None:
            directory.extend((tid, e["name"]) for tid, e in entries.items())
        names = {tid: terms(" ".join([e["name"], e["scope"], *e["aliases"]]))
                 for tid, e in entries.items()}
        named = _bm25(names, query)
        matched = _rrf_merge(named, [t for t in topic_vectors if t in entries])
        related = _bm25(names, context)
        for channel, reason in ((matched, "topic"), (related, "context_topic")):
            fuse((k for tid in channel for k in sorted(members[tid] & facts.keys(),
                  key=lambda k: (-facts[k].updated_at, k)) if k in scores), reason, .2)
        if details and (not dates or proactive):
            parts = {(tid, i): part.strip() for tid, e in entries.items()
                     for i, part in enumerate(e["summary"].splitlines()) if part.strip()}
            summary_bags = {key: terms(s) for key, s in parts.items()}
            keys = _bm25(summary_bags, query)
            if followup:
                keys.extend(_bm25(summary_bags, context))
            keys.extend(k for k in parts if k[0] in matched or (followup and k[0] in related))
            summaries = [(tid, entries[tid]["name"], parts[tid, i]) for tid, i in dict.fromkeys(keys)]
        # A matching number in another subject must not win through context.
        # A named topic breaks ties only after matching the date/number and body.
        topical = {k for tid in named for k in members[tid]} if exact else set()
        relevance = {k: (overlap[k], k in topical) for k in exact}
        best = max(relevance.values(), default=(0, False))
        if any(best):
            joint = {k for k in exact if relevance[k] == best}
            for k in exact - joint:
                scores.pop(k, None)
            exact = joint
        if not exact and not dates and best_match:
            _neighbors(db, facts, [k for k in direct if overlap[k] == best_match], trace)
    for k in trace["links"]:
        if k not in scores:
            scores[k], reasons[k] = .009, "linked"
    if chat and not dates and not exact:
        # Recency is an additional ranking channel for matching facts only.
        quota = min(limit, max(0, int(manager._cfg.get("recent_fact_quota", 3))))
        cutoff = time.time() - 86400 * int(manager._cfg.get("recent_days", 3))
        recent = [k for k in scores if k in channels and facts[k].updated_at >= cutoff and not facts[k].archived]
        recent.sort(key=lambda k: (-scores[k], -facts[k].updated_at, k))
        fuse(recent[:quota], "recent", .25)
    if proactive and not query and not context:
        fuse(sorted(facts, key=lambda k: (-facts[k].weight, -facts[k].updated_at, k)), "recent")
    # Separate the current question from context and recency. Reward coverage
    # independently of document length, including dated evidence for time questions.
    when = _WHEN.search(query)
    for k in direct:
        if k in scores and best_match:
            scores[k] += .025 * overlap[k] / best_match
            f = facts[k]
            if when and overlap[k] == best_match and (f.event_date or f.occurred_from or f.occurred_to):
                scores[k] += .02
    if scores and (chat or proactive):
        # Feedback's inferred "used" flag is not confirmation. Only cool recent exposures.
        exposures = {key: [(samples[0][0], False)] for key, samples in activation.history(manager).items()
                     if samples}
        now = time.time()
        if exposures:
            for k in scores.keys() - exact:
                scores[k] *= activation.multiplier(facts[k], exposures, now, proactive=proactive)
    for k in exact:
        scores[k] += .02
        reasons[k] = "exact"
    trace["candidates"] = len(scores)
    selected = _diverse(facts, bags, scores, exact, limit, trace)
    trace["reasons"] = {f.id: reasons[f.id] for f in selected}
    trace["channels"] = {f.id: channels[f.id] for f in selected if f.id in channels}
    return selected, summaries, trace


def select(manager, query, *, limit=8, context='', proactive=False, allow_remote=False) -> list[LongTermFact]:
    result = guarded(manager, lambda: ranked(manager, query, limit=limit, context=context,
                                            proactive=proactive, allow_remote=allow_remote))
    return result[0] if result else []
