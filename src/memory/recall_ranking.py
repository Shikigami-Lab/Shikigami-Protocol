"""Bounded, read-time relationships. Links never change the authoritative facts."""

import re
from collections import Counter, defaultdict
from math import log

from src.memory.activation import history, multiplier
from src.memory.fact_operations import _terms, normalize

_GENERIC = {
    "what",
    "how",
    "when",
    "then",
    "which",
    "where",
    "why",
    "about",
    "with",
    "that",
    "什么",
    "后来",
    "那个",
    "没有",
    "时候",
    "之前",
    "怎么",
    "我们",
    "记得",
}


def terms(text):
    return (_terms(text) | set(re.findall(r"\d+(?:\.\d+)?", text))) - _GENERIC


def labels(fact):
    t = fact.timeline
    return [s for s in (t.get("topic"), t.get("activity"), t.get("entity"), *t.get("aliases", [])) if s]


def rank(manager, pool, sources, query, ranked, limit, *, trace=None, proactive=False, emotion=""):
    """Rerank RRF hits, expand from strong anchors, then diversify distinct events."""
    if not sources or not query.strip() or limit <= 0:
        return []
    q = normalize(query)
    qt = terms(q)
    facts = {pool.resolve(k).id: pool.resolve(k) for k in sources}
    docs, bags, inverted = {}, {}, defaultdict(set)
    for key, f in facts.items():
        docs[key] = normalize(" ".join([f.content, *map(str, f.tags), *labels(f), f.event_date or ""]))
        bags[key] = terms(docs[key])
        if f.is_active(pool.now):
            for name in ("id", "topic", "entity"):
                if f.timeline.get(name):
                    inverted[f.subject, name, f.timeline[name]].add(key)
            for other in f.related_ids:
                if other in facts and facts[other].subject == f.subject:
                    inverted[f.subject, "edge", other].add(key)
    df = Counter(t for bag in bags.values() for t in (bag & qt))
    weights = {t: log(1 + (len(facts) + 1) / (df[t] + 1)) for t in qt}
    scores = {}
    reasons = {}
    hits = {key: i for i, key in enumerate(ranked) if key in facts}
    entities = {
        f.timeline["entity"] for f in facts.values() if f.timeline.get("entity") and f.timeline["entity"] in q
    }
    numeric = {t for t in qt if t[0].isdigit()}
    joint = set()
    for bag in bags.values():
        if (bag & qt) - numeric:
            joint.update(bag & numeric)
    for key, fact in facts.items():
        if entities and fact.timeline.get("entity") and fact.timeline["entity"] not in entities:
            continue
        common = bags[key] & qt
        numbers = {t for t in common if t[0].isdigit()}
        exact_number = bool(numbers)
        if numbers and common == numbers and numbers.issubset(joint):
            continue
        phrase = any(len(s) >= 2 and s in q for s in labels(fact))
        if key not in hits and not (phrase or (fact.is_active(pool.now) and common)):
            continue
        if key not in hits and not fact.is_active(pool.now):
            continue
        match = sum(weights[t] for t in sorted(common))
        score = (2 / (1 + hits[key] / 5) if key in hits else 0) + min(6, match)
        score += 4 * exact_number + 1.0 * phrase
        if fact.event_date and fact.event_date in q:
            score += 6
        scores[key] = score
        reasons[key] = "exact" if exact_number else "label" if phrase else "lexical" if common else "rank"
    direct = sorted(scores, key=lambda k: (-scores[k], k))
    links = {}
    # Only one hop. Never propagate through excluded, expired, cold or foreign records.
    for key in direct[:3]:
        seed = facts[key]
        if not seed.is_active(pool.now):
            continue
        neighbors = [(x, "edge") for x in seed.related_ids]
        for name in ("id", "entity", "edge", "topic"):
            value = key if name == "edge" else seed.timeline.get(name)
            if not value:
                continue
            related = inverted.get((seed.subject, name, value), ())
            closest = sorted(related, key=lambda x: (facts[x].event_date or "", x), reverse=True)
            neighbors.extend((other, name) for other in closest[:5] + closest[-1:])
        for other, kind in neighbors:
            f = facts.get(other)
            if not f or other == key or f.subject != seed.subject or not f.is_active(pool.now):
                continue
            if entities and f.timeline.get("entity") and f.timeline["entity"] not in entities:
                continue
            if other not in links:
                links[other] = {"anchor": key, "via": kind}
            if other not in scores:
                scores[other] = min(2.5, scores[key] * (0.30 if kind == "topic" else 0.52))
                reasons[other] = "linked"
    feedback = history(manager)
    for key in scores:
        f = facts[key]
        scores[key] *= multiplier(f, feedback, pool.now, direct=reasons[key] == "exact", proactive=proactive)
        scores[key] *= 1 + min(0.12, max(0, f.weight - 1) * 0.06)
        if emotion and emotion in (f.emotional_note or ""):
            scores[key] *= 1.05
    remaining = sorted(scores, key=lambda k: (-scores[k], k))[: max(32, limit)]
    chosen = []
    while remaining and len(chosen) < limit:

        def utility(k):
            similarity = 0
            for prev in chosen:
                x, y = facts[k], facts[prev]
                if x.status_on() != y.status_on() or (x.event_date and x.event_date != y.event_date):
                    continue
                a, b = bags[k], bags[prev]
                similarity = max(similarity, len(a & b) / max(1, len(a | b)))
            return scores[k] * (1 - 0.55 * similarity)

        best = max(remaining, key=utility)
        chosen.append(best)
        remaining.remove(best)
    if trace is not None:
        trace.update(links=links, candidates=len(scores), reasons=reasons)
    return [facts[k] for k in chosen]


def write_candidates(facts, query, ranked, limit):
    """Reserve space for existing identities, not just the last messages mentioning them."""
    import time

    from src.memory.fact_operations import writable_target

    now = time.time()
    q = normalize(query)
    eligible = [
        f
        for f in facts
        if f.timeline and f.is_active(now) and not f.timeline.get("legacy") and writable_target(f, now)
    ]
    matched = [f for f in eligible if any(len(name) >= 2 and name in q for name in labels(f))]
    anchors = {(f.subject, f.timeline["topic"]) for f in matched + ranked[:3] if f.timeline}
    siblings = sorted(
        (f for f in eligible if (f.subject, f.timeline["topic"]) in anchors),
        key=lambda f: (f.event_date or "", f.id),
        reverse=True,
    )
    representatives = {}
    for f in matched + siblings:
        key = f.timeline["id"]
        representatives.setdefault(key, f)
        if len(representatives) >= 6:
            break
    result = [*ranked[:4], *representatives.values(), *ranked[4:]]
    return list({f.id: f for f in result}.values())[:limit]
