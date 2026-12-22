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
# Keep an unfamiliar compound unit intact instead of matching its first character.
_QUANTITY = re.compile(
    r"(\d+(?:\.\d+)?)\s*(%|[a-z]+|(?:(?![吗呢的了和或是在有与到及后前，])[\u3400-\u9fff])+)?")
_CLAUSE = re.compile(r"[,，、;；]|以及|和|与|\band\b")
_ACTIVITY_MODIFIERS = re.compile(r"训练|练习|活动|项目|课程|任务|记录|比赛|分别|进行|参加|完成")
_ORDINAL = re.compile(r"第[一二三四五六七八九十百\d]+次")
_FOLLOWUP = re.compile(
    r"(?:那|然后)?(?:第[一二三四五六七八九十百\d]+次|上次|下次|那次|那天|后来|之后|再后来|接下来|"
    r"然后|还有|当时|什么时候|为什么|怎么了|what about the (?:first|second|third) one|and then)(?:呢|吗)?[?？]*")


def followup(text):
    return bool(_FOLLOWUP.fullmatch(normalize(text)))


def _ordinal_index(label):
    digits = "零一二三四五六七八九"
    value = label[1:-1]
    if value.isdecimal():
        return int(value) if len(value) <= 4 else 0
    if value in digits and len(value) == 1:
        return digits.index(value)
    tens, sep, ones = value.partition("十")
    if sep and len(tens) <= 1 and len(ones) <= 1 and tens in digits and ones in digits:
        return 10 * digits.index(tens or "一") + digits.index(ones or "零")
    return 0


def _ordinal_event(facts, query, label, primary_names):
    """Count distinct dated occurrences, never insertion order or vector rank."""
    index = _ordinal_index(label)
    query = _ACTIVITY_MODIFIERS.sub(" ", query)
    words = _keywords(re.sub(r"在哪儿|在哪里|在哪|哪里|哪儿|哪天|几号|地点|时间", " ", query))
    if not index or not words:
        return None
    subject = _query_subject(query) or "user"
    events, anchors, literal = {}, [], []
    for f in facts.values():
        if f.subject != subject or f.archived:
            continue
        topic = normalize(primary_names[f.id] or "")
        activity = normalize(f.timeline.get("activity") or "")
        body = terms(f.content)
        if label in f.content and words & body and f.kind not in ("event", "experience"):
            literal.append(f.id)
        if (f.kind not in ("event", "experience") or f.status_on() != "completed"
                or not f.event_date or f.date_basis not in ("explicit", "relative")):
            continue
        # Remove the shared title before comparing differently worded activities.
        activity = _ACTIVITY_MODIFIERS.sub(" ", activity)
        features = set(re.findall(r"[\u3400-\u9fff]|[a-z]+", activity.replace(topic, "") if topic else activity))
        units = {u for _, u in _quantities(f.content) if u}
        units.update(m["unit"] for m in f.timeline.get("metrics", []) if m.get("unit"))
        events[f.id] = (topic, features, units)
        if words & (terms(activity) | body):
            anchors.append(f.id)
    if not anchors:
        return literal[0] if len(literal) == 1 else None
    groups = {events[k][0] for k in anchors}
    if len(groups) != 1:
        return None
    peers = set(anchors)
    for key, (topic, features, units) in events.items():
        if topic and topic in groups and features:
            for anchor in anchors:
                other = events[anchor][1]
                common = len(features & other)
                # Weaker lexical similarity needs independent measurement support.
                supported = common >= 3 or (common >= 2 and units & events[anchor][2])
                if supported and common * 2 >= min(len(features), len(other)):
                    peers.add(key)
                    break
    ordered = {}
    for key in sorted(peers):
        f = facts[key]
        event = f.timeline.get("id") or f.timeline.get("event_id") or key
        if event in ordered and ordered[event][0] != f.event_date:
            return None
        ordered.setdefault(event, (f.event_date, key))
    rows = sorted(ordered.values())
    if index > len(rows):
        return None
    day, key = rows[index - 1]
    return key if sum(d == day for d, _ in rows) == 1 else None


def _quantities(text):
    return _QUANTITY.findall(_DATE.sub(" ", normalize(text)))


def _query_subject(query):
    if re.search(r"我们|咱们|\bwe\b", query):
        return "shared"
    elif re.search(r"我|\b(?:i|my)\b", query):
        return "user"
    elif re.search(r"你|\b(?:you|your)\b", query):
        return "self"
    return None


def _activity_words(text):
    text = _ACTIVITY_MODIFIERS.sub(" ", _QUANTITY.sub(" ", text))
    return _keywords(re.sub(
        r"哪次|花了|用了|消耗|记得|是不是|我们|咱们|情况|如何|做了什么|[我你了的日吗呢]|\b(?:did|was|my|your)\b",
        " ", text))


def _requests(query):
    """Bind each requested activity to its own date, speaker and measures."""
    dates = list(_DATE.finditer(query))
    prefix = query[:dates[0].start()] if dates else ""
    chunks = []
    for i, match in enumerate(dates):
        y, m, d = match.groups()
        end = dates[i + 1].start() if i + 1 < len(dates) else len(query)
        chunks.append((f"{y}-{int(m):02}-{int(d):02}", query[match.end():end]))
    if not chunks:
        chunks = [(None, query)]
    # Parallel lists share the activity only if the counts agree.
    if len(chunks) > 1 and all(not _activity_words(t) and not _quantities(t) for _, t in chunks[:-1]):
        tail = chunks[-1][1]
        if "分别" in tail and _quantities(tail):
            parts = [t for t in _CLAUSE.split(tail) if _quantities(t)]
            if len(parts) != len(chunks):
                return
            common = parts[0] if all(not _activity_words(t) for t in parts[1:]) else ""
            chunks = [(day, _QUANTITY.sub(" ", common) + part)
                      for (day, _), part in zip(chunks, parts)]
        else:
            chunks = [(day, tail) for day, _ in chunks]
    subject = _query_subject(prefix)
    for day, text in chunks:
        parts = [p for p in _CLAUSE.split(text.strip("日 ,，")) if p.strip()]
        for part in parts or [""]:
            subject = _query_subject(part) or subject
            activity = prefix + " " + part
            measures = _quantities(activity)
            if (day or measures) and (measures or not _quantities(text)):
                yield day, subject, activity, measures


def _evidence(f, day, subject, measures):
    """Return eligible text spans before scoring, keeping values local to their action."""
    if subject and f.subject != subject:
        return []
    if day and day not in (f.event_date, f.occurred_from, f.occurred_to):
        return []
    if not measures:
        return [None]
    parts = _CLAUSE.split(normalize(f.content))
    spans = []
    for part in parts:
        values = _quantities(part)
        if all(any(n == value and (not unit or unit == u) for value, u in values)
               for n, unit in measures):
            # Only a single clause can safely inherit fact-wide activity metadata.
            spans.append(terms(part) if len(parts) > 1 else None)
    return spans


def pair_reference(text):
    """Only expand prior subjects when a comparison explicitly refers back."""
    return bool(re.search(r"(?:这|那)两(?:个|项|件|次|者)|二者|它们|\b(?:the two|both of them)\b",
                          normalize(text)))


def _headings(entry):
    for label in (entry["name"], *entry["aliases"]):
        name = normalize(label)
        yield name
        # A title may be followed by a description in the stored heading.
        yield from re.findall(r"《([^《》]{2,})》", name)


def _topic_request(query, entry):
    # A complete label inside a directory-style request, not a partial label
    # or a more specific question that happens to mention the topic.
    for name in _headings(entry):
        if name and name in query and re.fullmatch(
                r"(?:关于|说说|看看|查看|我的|请|都|全部|所有|一共|有哪些|有什么|记录|情况|总结|的|呢|what|are|the|records|for|[ ?？,，])*",
                query.replace(name, " ")):
            return True
    return False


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


def _diverse(facts, bags, scores, exact, limit, trace, preferred):
    remaining = sorted(scores, key=lambda k: (k not in preferred, k not in exact, -scores[k], k))[:max(40, limit*3)]
    seen, chosen = set(), []
    while remaining and len(chosen) < limit:
        def utility(k):
            f = facts[k]
            similarity = max((len(bags[k] & bags[p.id]) / max(1, len(bags[k] | bags[p.id]))
                              for p in chosen if f.event_date == p.event_date
                              and f.status_on() == p.status_on()), default=0)
            return k in preferred, k in exact, scores[k] * (1 - .55*similarity)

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
    ordinal = _ORDINAL.search(query) if details and not proactive else None
    if details and not proactive and followup(query):
        # An elliptical turn has no standalone vector intent. Keep prior text local.
        if not context:
            return [], [], trace
        query, context, preview = _ORDINAL.sub(" ", normalize(context)).strip(), "", True
    if ordinal:
        if len(_ORDINAL.findall(query)) > 1:
            return [], [], trace
        query = _ORDINAL.sub(" ", query).strip()
        preview = True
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

    ids = {f.id for f in allowed if query in (f.id, f.timeline.get("id"))}
    dates = not ids and bool(_DATE.search(query))
    quantities = [] if ids else _quantities(query)
    requests = list(_requests(query)) if dates or quantities else []
    pools = [{} for _ in requests]
    facts, exact, preferred = {}, set(), set()
    for f in allowed:
        if f.id in exclude or (proactive and f.archived):
            continue
        if dates or quantities:
            for pool, (day, subject, _, measures) in zip(pools, requests):
                if spans := _evidence(f, day, subject, measures):
                    pool[f.id] = spans
                    exact.add(f.id)
            if f.id not in exact:
                continue
        elif f.id in ids:
            exact.add(f.id)
        elif f.archived:
            continue
        facts[f.id] = f
    if ordinal:
        with manager.facts._connection(write=False) as db:
            primary_names = topics.primary_names(db, allowed)
        key = _ordinal_event(facts, query, ordinal.group(), primary_names)
        if key is None:
            return [], [], trace
        trace.update(candidates=1, reasons={key: "exact"})
        return [facts[key]], [], trace
    # Topic labels and tags can repeat the directory verbatim. Require independent evidence.
    bags = {k: terms(" ".join([f.content, *(f.timeline.get(field) or "" for field in ("entity", "activity"))]))
            for k, f in facts.items()}
    direct = _bm25(bags, query)
    words = _activity_words(_DATE.sub(" ", query)) if quantities else _keywords(_DATE.sub(" ", query))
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
    # when a new question has its own content.
    context_hits = _bm25(bags, context)
    fuse((k for k in context_hits if not chat or k in scores), "context", .5)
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
        if chat and not dates and not quantities and not exact:
            # Resolve exactly two named topics, then prefer a shared fact and
            # one distinct recent fact per side. Never infer a link by proximity.
            reference = normalize(context) if pair_reference(query) else query
            pair = [tid for tid, entry in entries.items()
                    if any(len(name) >= 2 and name in reference for name in _headings(entry))]
            if len(pair) == 2 and (pair_reference(query) or re.search(
                    r"关系|联系|区别|对比|分别|各自|\b(?:compare|connection|difference)\b", query)):
                left, right = (members[tid] & facts.keys() for tid in pair)
                for pool in (left & right, left - right, right - left):
                    if pool:
                        chosen = max(pool, key=lambda k: (facts[k].updated_at, k))
                        preferred.add(chosen)
                        fuse([chosen], "comparison")
        listing = None
        if not proactive and not dates and not quantities and not exact:
            for tid, entry in entries.items():
                if _topic_request(query, entry):
                    if listing is None:
                        listing = set()
                    listing.update(members[tid])
                    representatives = sorted(members[tid] & facts.keys(),
                                             key=lambda k: (-facts[k].updated_at, k))
                    # For an explicit topic listing the configured fact count
                    # is the bound; do not silently hide older occurrences.
                    fuse(representatives[:limit], "member", .5)
        for channel, reason in ((matched, "topic"), (related, "context_topic")):
            fuse((k for tid in channel for k in sorted(members[tid] & facts.keys(),
                  key=lambda k: (-facts[k].updated_at, k)) if k in scores), reason, .2)
        if details and not quantities and (not dates or proactive):
            parts = {(tid, i): part.strip() for tid, e in entries.items()
                     for i, part in enumerate(e["summary"].splitlines()) if part.strip()}
            summary_bags = {key: terms(s) for key, s in parts.items()}
            keys = _bm25(summary_bags, query)
            if not chat:
                keys.extend(_bm25(summary_bags, context))
            keys.extend(k for k in parts if k[0] in matched or (not chat and k[0] in related))
            summaries = [(tid, entries[tid]["name"], parts[tid, i]) for tid, i in dict.fromkeys(keys)]
        if dates or quantities:
            winners = set()
            for pool, (_, _, clause, measures) in zip(pools, requests):
                required = _activity_words(clause)
                def supported(key, words):
                    return any(words <= (bags[key] if span is None else span) for span in pool[key])

                peers = {k for k in pool if supported(k, required)}
                for tid in named:
                    for label in _headings(entries[tid]):
                        if label and label in clause:
                            rest = _activity_words(clause.replace(label, " "))
                            peers.update(k for k in pool.keys() & members[tid] if supported(k, rest))
                if not peers and not quantities and len(pool) == 1 and len(_DATE.findall(query)) > 1:
                    # A unique dated paraphrase can supply context, never a measurement.
                    key = next(iter(pool))
                    if any(len(word) == 2 and word[0] in facts[key].content for word in required):
                        exact.discard(key)
                        fuse([key], "date_context")
                        preferred.add(key)
                if peers:
                    winners.update(peers)
                    if len(requests) > 1:
                        preferred.add(min(peers, key=lambda k: (k in preferred, -scores[k], k)))
            for k in exact - winners:
                scores.pop(k, None)
            exact = winners
        if listing is not None and not details:
            # A tool listing is scoped to membership, even when other text names the topic.
            for key in scores.keys() - listing:
                scores.pop(key)
        elif not exact and not dates and not quantities and best_match:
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
    selected = _diverse(facts, bags, scores, exact, limit, trace, preferred)
    trace["reasons"] = {f.id: reasons[f.id] for f in selected}
    trace["channels"] = {f.id: channels[f.id] for f in selected if f.id in channels}
    return selected, summaries, trace


def select(manager, query, *, limit=8, context='', proactive=False, allow_remote=False) -> list[LongTermFact]:
    result = guarded(manager, lambda: ranked(manager, query, limit=limit, context=context,
                                            proactive=proactive, allow_remote=allow_remote))
    return result[0] if result else []
