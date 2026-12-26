"""Recall uses record limits. Token estimates are diagnostic only."""

import re
import time
from datetime import timedelta

from src.config.prompt_loader import get_locale
from src.memory.consolidation import render
from src.memory.fact_operations import normalize
from src.memory.recall import (
    RecallCandidates,
    rank_query_facts,
    search_vectors,
    semantic_version,
)
from src.memory.recall_ranking import terms


def estimate(text):
    # A local estimate, independent of provider or optional tokenizers.
    return len(re.findall(r"[^\x00-\x7f]|[A-Za-z]{1,4}|\d{1,3}|[^A-Za-z0-9 \t]", text))


def trace_for(ctx, manager):
    return ctx.extras.setdefault(
        "memory_trace",
        {
            "profile": ctx.session.profile_id,
            "estimated_tokens": 0,
            "chosen": [],
            "skipped": [],
            "reasons": {},
            "links": {},
            "journals": [],
        },
    )


def pack(trace, header, rows):
    lines = [header]
    for fact, line, reason in rows:
        lines.append(line)
        if fact is None:
            trace["journals"].append(reason)
        else:
            trace["chosen"].append({"id": fact.id, "reason": reason, "version": semantic_version(fact)})
    content = "\n".join(lines) if len(lines) > 1 else ""
    trace["estimated_tokens"] += estimate(content)
    return content


def journal_rows(manager, query, *, permitted=None, limit=3):
    if limit <= 0:
        return
    qt = terms(query)
    blocked = manager.facts.excluded_diary_dates()
    days = [row for row in manager.day_store.get_all() if row["date"] not in blocked
            and (permitted is None or permitted(row))]
    matches = []
    for pos, row in enumerate(days):
        day = row["date"]
        for part in re.split(r"(?<=[。！？!?])|(?<=\. )|\n", row["summary"]):
            text = part.strip()
            if not text:
                continue
            common = terms(text) & qt
            score = len(common) + 3 * any(t[0].isdigit() for t in common) + 6 * (day in query)
            if score or (not qt and pos >= len(days) - 3):
                matches.append((score, day, text, row.get("field", "")))
    matches.sort(key=lambda row: (row[0], row[1]), reverse=True)
    seen = set()
    count = 0
    for score, day, text, field in matches:
        if (day, field) in seen or text in seen:
            continue
        if matches[0][0] and not score:
            break
        seen.update(((day, field), text))
        yield None, f"{day} {field}{text}", day
        count += 1
        if count >= limit:
            return


def journal_context(ctx, manager):
    from .v3.host import is_v3
    if is_v3(manager):
        return _private(ctx, manager, _journal)
    trace = trace_for(ctx, manager)
    header = (
        "[Diary · impressions, not evidence]" if get_locale() == "en" else "【日记·主观感受，不作事实依据】"
    )
    return pack(trace, header, journal_rows(manager, ctx.user_msg))


def fact_context(ctx, manager, limit, emotion=""):
    from .v3.host import is_v3
    if is_v3(manager):
        return _private(ctx, manager, _facts, limit)
    trace = trace_for(ctx, manager)
    cfg = manager._cfg
    query = ctx.user_msg.strip()
    pool = RecallCandidates(manager.facts)
    vecs = []
    if (
        query
        and limit
        and not ctx.extras.get("local_preview")
        and manager.vectors
        and manager.vectors.is_available()
        and pool.indexable
    ):
        vecs = search_vectors(manager.vectors, query, 20)
        pool = RecallCandidates(manager.facts)
    from src.core.user_portrait import address_facts_allowed
    excluded = set(ctx.extras.get("current_address_fact_ids") or ())
    excluded.update(f.id for f in pool.facts if f.kind == "address"
                    and not address_facts_allowed(ctx.profile or {}, f))
    pins = [f for f in pool.active.values() if f.pinned and f.id not in excluded]
    sources = pool.ranked_sources(excluded | {f.id for f in pins})
    ranked = rank_query_facts(
        manager,
        pool,
        sources,
        query,
        max(20, limit),
        vecs,
        float(cfg.get("semantic_distance", 0.45)),
        keyword_with_vectors=True,
        trace=trace,
        emotion=emotion,
    )

    def rows():
        seen = set()
        accepted = 0
        linked = 0
        for f in pins + ranked:
            key = (f.subject, f.timeline.get("id"), normalize(f.content), f.event_date, f.status_on())
            if key in seen:
                continue
            seen.add(key)
            if not f.pinned and accepted >= limit:
                break
            display = render(pool.facts, [f], cfg)[0]
            stamp = f.event_date or f.occurred_from
            advisory = f.archived or f.character_only or f.date_basis == "inferred"
            prefix = ("? " if advisory else "") + (stamp + " " if stamp else "")
            reason = "pinned" if f.pinned else trace["reasons"].get(f.id, "related")
            if reason == "linked" and linked >= 2:
                continue
            yield f, prefix + display.contextual_content(), reason
            if not f.pinned:
                accepted += 1
                linked += int(reason == "linked")

    header = (
        "[Memory · ? uncertain. Plans are not outcomes.]"
        if get_locale() == "en"
        else "【记忆·? 待证，计划不等于完成，未标日期勿推算】"
    )
    return pack(trace, header, rows())


def _private(ctx, manager, build, *args):
    from copy import deepcopy
    from .v3.recall import guarded
    group_keys = ("current_group_id", "current_group_gname", "group_reply_as_sender", "group_user_name")
    if (any(ctx.extras.get(k) is not None for k in group_keys)
            or ctx.session.profile_id != manager._profile_id):
        return ""
    trace = trace_for(ctx, manager)
    if trace.get("invalidated"):
        return ""
    local = deepcopy(trace)
    if local["estimated_tokens"]:
        local["estimated_tokens"] += 2  # pipeline separator
    text = guarded(manager, lambda: build(ctx, manager, local, *args),
                   session=ctx.session, app=ctx.extras.get("app"))
    if text is None:
        trace["invalidated"] = True
        return ""
    if not text:
        local["estimated_tokens"] = trace["estimated_tokens"]
    trace.update(local)
    return text


def _journal(ctx, manager, trace):
    from .v3.diary import prompt_rows
    from .v3.decision import _local_time
    if not manager._cfg.get("day_summary_enabled"):
        return ""
    recent = int(manager._cfg.get("diary_recent_days", 4))
    older = int(manager._cfg.get("diary_older_limit", 3))
    if not recent and not older:
        return ""
    today = _local_time(time.time(), manager._cfg.get("timezone")).date()
    first = (today - timedelta(days=recent)).isoformat()
    english = get_locale() == "en"
    ase = bool(ctx.extras.get("ase_grounded_topics"))
    days = prompt_rows(manager, single_only=True) if ase else prompt_rows(manager)
    lines = []
    excerpts_by_day = {}
    for row in days:
        day = row["date"]
        if day >= today.isoformat():
            continue
        bodies = []
        for key, label in (("summary","Summary · " if english else "摘要 · "), ("diary","")):
            if body := row.get(key):
                if older and day < first:
                    excerpts_by_day.setdefault(day, []).append(label + body)
                bodies.append(label + body)
        if bodies and first <= day:
            lines.append(day + " " + "\n".join(bodies))
            trace["journals"].append(day)
    parts = []
    if lines:
        header = "[Recent diaries · personal impressions]" if english else "【近期完整随记 · 主观感受】"
        parts.append("\n".join([header, *lines]))
    excerpts = []
    # Reuse source days of the authorized semantic hits for this same chat.
    # Journal text never becomes an embedding request or a keyword index.
    for day in getattr(ctx, "_memory_source_days", ()):
        if len(excerpts) >= older:
            break
        if day in excerpts_by_day and day not in trace["journals"]:
            excerpts.append(day + " " + "\n".join(excerpts_by_day[day]))
            trace["journals"].append(day)
    if excerpts:
        header = "[Earlier diary excerpts · personal impressions]" if english else "【往日随记摘录 · 主观感受】"
        parts.append("\n".join([header, *excerpts]))
    if ase and parts:
        parts.insert(0, _ase_notice())
    text = "\n".join(parts)
    trace["estimated_tokens"] += estimate(text)
    return text


def directory_context(ctx, manager):
    if ctx.extras.get("ase_grounded_topics"):
        return ""
    return _private(ctx, manager, _directory)


def _chat_view(ctx, manager):
    from .v3.recall import RecallView
    from .v3.read_guard import bind_expiry
    view = getattr(ctx, "_memory_view", None)
    if view is None:
        view = ctx._memory_view = RecallView(manager, details=True, proactive=bool(ctx.extras.get("ase_grounded_topics")))
        bind_expiry(manager, view.expiry, ctx.extras.get("read_guard"))
    elif not view.current(manager, verify=True):
        raise ValueError("Stale recall view")
    return view


def _directory(ctx, manager, trace):
    hits = ()
    if getattr(ctx, "store", None) is None:
        # Standalone directory requests have no chat build to share membership with.
        from .v3 import topics, visibility
        allowed = visibility.authorized(manager)
        with manager.facts._connection(write=False) as db:
            entries = topics.directory(db, facts=allowed)
    else:
        view = _chat_view(ctx, manager)
        hits = view.topic_hits
        priorities = {tid: i for i, tid in enumerate(hits)}
        entries = sorted(view.entries.values(), key=lambda e: priorities.get(e["id"], len(hits)))
    app, guard = ctx.extras["app"], ctx.extras.get("read_guard")
    directory = _names([(e["id"], e["name"]) for e in entries], trace, get_locale(), app, ctx.session,
                       limit=manager._cfg.get("topic_directory_limit", 40))
    if not guard or not ctx.user_msg or ctx.extras.get("local_preview"):
        return directory
    import json
    from .v3 import activity
    related = activity.related(manager, ctx.session, app, hits[0]) if hits else []
    if not related or not activity.check(manager, ctx.session, app, related):
        return directory
    lines = [directory] if directory else []
    label = ("[Related activity, data only]" if get_locale() == "en" else "【相关活动，仅作背景】")
    guard.activities = []
    for item in related[:3]:
        if item.get("visibility") != "visible":
            continue
        excerpt = json.dumps({k:item[k] for k in ("object_type","title","state")}, ensure_ascii=False)
        line = (label if not guard.activities else "") + excerpt.replace("{{","{ {")
        cost = estimate(line) + 1
        lines.append(line)
        guard.activities.append(item)
        trace["estimated_tokens"] += cost
    return "\n".join(lines)


def _names(entries, trace, locale, app, session, *, limit=40):
    from .v3 import host
    active = host.get_mandates(app, session) if app and session else []
    jobs = [m for m in active if m.get("status", "active") == "active"]
    en = locale == "en"
    marked = {m.get("topic_id") or m.get("topic") for m in jobs}
    names = [("*" if tid in marked or name in marked else "") + name for tid, name in entries]
    if not names and not jobs:
        return ""
    names.sort(key=lambda name: not name.startswith("*"))
    title = "[Topics]" if en else "【主题】"
    if jobs:
        title += ("*Assignments " if en else "*委托") + str(len(jobs)) + " "
    suffix = " …(partial)" if en else "…未全载"
    count = min(len(names), max(0, int(limit)))
    text = title + " / ".join(names[:count]) if count or jobs else ""
    if text and count < len(names):
        text += suffix
    trace["directory"] = dict(shown=count, total=len(names), commitments=len(jobs))
    trace["estimated_tokens"] += estimate(text)
    return text


def _ase_notice():
    return ("[Memory background. Choose what fits this moment. Check dates and distinguish plans from past events.]"
            if get_locale() == "en" else "【记忆背景。根据当下情境选择是否提及，注意日期，区分计划与已发生的事。】")


def _prompt_recall(manager, view, profile, query, recent, limit, *, exclude=(), remote=False, preview=False):
    from .v3.recall import _ranked, prompt_slots
    from src.core.user_portrait import address_facts_allowed
    exclude = set(exclude)
    exclude.update(f.id for f in view.allowed if f.kind == "address"
                   and not address_facts_allowed(profile or {}, f))
    facts, summaries, info = _ranked(
        manager, query, limit=limit, context=recent, details=True, view=view,
        allow_remote=remote, preview=preview, exclude=exclude, separate_pins=True)
    if info.get("invalidated") or not view.current(manager, verify=True):
        return [], [], dict(invalidated=True)
    return prompt_slots(view, facts, info, limit, exclude), summaries, info


def _facts(ctx, manager, trace, limit):
    view = _chat_view(ctx, manager)
    ase = ctx.extras.get("ase_grounded_topics")
    query = ctx.user_msg
    if ase:
        topic = ctx.extras.get("ase_chosen_topic") or {}
        query = "\n".join(filter(None, [ctx.extras.get("ase_thought"), topic.get("material")]))
    store = getattr(ctx, "store", None)
    count = min(manager._cfg.get("context_turns", 2), getattr(ctx, "n_history_turns", 0) or 0)
    recent = ""
    if store and count > 0 and (ase or query.strip()):
        turns = store.get_recent(ctx.n_history_turns)
        prior = [t["content"] for t in turns if t["role"] == "user" and t["content"] != ctx.user_msg]
        recent = "\n".join(prior[-count:])
    if ase and not query:
        query, recent = recent, ""
    cache = getattr(ctx.session, "_reflection_recall", None) if ase else None
    if cache and cache[0] == view.stamp and not topic.get("material") and cache[1] == limit:
        facts = cached_facts(view, cache[2])
        if facts and view.current(manager, verify=True):
            trace.update(reasons={f.id: cache[2][f.id] for f in facts}, channels={}, summaries=[])
            return _ase_notice() + "\n" + _render(trace, facts, [], get_locale())
    facts, summaries, info = _prompt_recall(
        manager, view, getattr(ctx, "profile", None), query, recent, limit,
        exclude=ctx.extras.get("current_address_fact_ids") or (),
        remote=not ase and ctx.extras.get("allow_remote_memory") is True and ctx.extras.get("agent_origin") == "user",
        preview=ctx.extras.get("local_preview"))
    if info.get("invalidated"):
        trace["invalidated"] = True
        return ""
    ctx._memory_source_days = list(dict.fromkeys(
        ref["local_date"] for f in facts if f.id in info.get("channels", {})
        for ref in f.evidence if ref.get("local_date")))
    trace.update(info)
    return (_ase_notice() + "\n" if ase and facts else "") + _render(trace, facts, summaries, get_locale(), summary_limit=manager._cfg.get("topic_summary_limit", 2))


def _render(trace, facts, summaries, locale, *, summary_limit=2):
    en = locale == "en"
    title = ("[Memories · plans are tentative] Keep recollection distinct from imagination. "
             "A record of an action does not establish its results. Report findings only from the actual "
             "result or a source that states them. Look up missing details or say what remains unknown."
             if en else "【记忆·计划不等于完成】分清回忆和想象。记得做过某件事，不代表知道它的结果。只有原始结果或记录明确写下的发现才可以作为事实转述。缺少细节时可以查证，或只说记得到哪一步。")
    lines = []
    for f in facts:
        # One corrected statement can still depend on several authorized messages.
        refs = dict.fromkeys((ref["source"], ref["id"]) for ref in f.evidence)
        source = "".join(f" [{stream}:{mid}]" for stream, mid in refs)
        if not refs and not f.is_manual:
            source = (" [Legacy memory; no transcript. Do not quote.]" if en
                      else " [旧版记忆，未附原话，不可当作原话引用]")
        line = " ".join(filter(None, (f.event_date, f.contextual_content()))) + source
        reason = trace["reasons"][f.id]
        if reason in ("related", "member", "context", "comparison", "recent", "background", "pinned"):
            if f.subject == "user":
                line = ("[User] " if en else "【用户】") + line
            line = ("[Background only] " if en else "【仅作背景】") + line
        lines.append((f, line, reason))
    # Give each matching topic a turn before repeating a topic.
    seen_topics = set()
    first, rest = [], []
    for row in summaries:
        (rest if row[0] in seen_topics else first).append(row)
        seen_topics.add(row[0])
    digests = [(None, ("Summary " if en else "总结 ") + name + " · " + body, tid)
               for tid, name, body in (first + rest)[:summary_limit]]
    rows = ([r for r in lines if r[2] == "exact"] + digests + [r for r in lines if r[2] != "exact"])
    text = ""
    seen = set()
    for f, line, reason in rows:
        if line in seen:
            continue
        candidate = (text or title) + "\n" + line
        seen.add(line)
        if f:
            trace["chosen"].append(dict(id=f.id, reason=reason, version=semantic_version(f)))
        else:
            trace["summaries"].append(reason)
        text = candidate
    trace["estimated_tokens"] += estimate(text)
    return text


def cached_facts(view, reasons):
    active = {f.id:f for f in view.allowed if not f.archived and f.kind != "address"}
    return [active[k] for k in reasons if k in active]


def reflection_context(ctx, manager):
    from .v3.recall import guarded, RecallView
    ctx.memory_trace = {}
    if ctx.session is not None:
        ctx.session._reflection_recall = None
    if ctx.profile_id != manager._profile_id:
        return ""

    def read():
        turns = [t["content"] for t in ctx.recent_turns if t.get("role") == "user"]
        count = manager._cfg.get("context_turns", 2)
        thought = (getattr(ctx, "prev_reflection", None) or {}).get("thought", "")
        query = "\n".join(filter(None, [turns[-1] if turns else "", thought]))
        prior = "\n".join(turns[-count-1:-1])
        view = RecallView(manager, details=True, proactive=True)
        directory = [(tid, e["name"]) for tid, e in view.entries.items()]
        profile = getattr(ctx, "profile", None) or {}
        if any(f.kind == "address" for f in view.allowed) and getattr(profile, "memory_engine", None) != "v3":
            from .v3.cognition import effective
            profile = effective(manager, profile)
        facts, summaries, trace = _prompt_recall(manager, view, profile, query, prior,
                                                 manager._cfg.get("max_facts_in_prompt", 8))
        if trace.get("invalidated"):
            return "", trace, None
        trace.update(chosen=[], estimated_tokens=0)
        body = _render(trace, facts, summaries, ctx.locale,
                       summary_limit=manager._cfg.get("topic_summary_limit", 2))
        trace["estimated_tokens"] += int(bool(body))
        names = _names(directory, trace, ctx.locale, ctx.app, ctx.session,
                       limit=manager._cfg.get("topic_directory_limit", 40))
        return "\n".join(filter(None, [names, body])), trace, view.stamp

    result = guarded(manager, read, session=ctx.session, app=ctx.app)
    if not result:
        return ""
    text, ctx.memory_trace, stamp = result
    if stamp and ctx.session is not None:
        ctx.session._reflection_recall = (stamp, manager._cfg.get("max_facts_in_prompt", 8),
                                         {r["id"]:r["reason"] for r in ctx.memory_trace["chosen"]})
    return text
