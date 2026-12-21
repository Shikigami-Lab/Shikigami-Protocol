"""Assemble the two independently enabled memory segments under one request budget."""

import re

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
            "budget": int(manager._cfg.get("recall_budget") or 384),
            "estimated_tokens": 0,
            "chosen": [],
            "skipped": [],
            "reasons": {},
            "links": {},
            "journals": [],
        },
    )


def pack(trace, header, rows, *, reserve=0):
    content = ""
    for fact, line, reason in rows:
        next_text = (content or header) + "\n" + line
        cost = estimate(next_text)
        if fact is not None and fact.pinned:
            trace["pinned_overflow"] = max(0, cost + trace["estimated_tokens"] - trace["budget"])
        elif cost + trace["estimated_tokens"] > trace["budget"] - (reserve if content else 0):
            trace["skipped"].append({"id": fact.id if fact else reason, "reason": "budget"})
            continue
        if fact is None:
            trace["journals"].append(reason)
        else:
            trace["chosen"].append({"id": fact.id, "reason": reason, "version": semantic_version(fact)})
        content = next_text
    trace["estimated_tokens"] += estimate(content)
    return content


def journal_rows(manager, query, *, permitted=None, entries=None):
    qt = terms(query)
    # V3 passes only the model-visible projection. Applying the legacy date
    # filter again would discard unrelated entries on an expired fact's day.
    blocked = manager.facts.excluded_diary_dates() if entries is None else set()
    source = manager.day_store.get_all() if entries is None else entries
    days = [row for row in source if row["date"] not in blocked
            and (permitted is None or permitted(row))]
    requested = set()
    if entries is not None:
        for year, month, day in re.findall(
                r"(?<!\d)(?:(\d{4})\s*[-年/]\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", query):
            suffix = f"-{int(month):02}-{int(day):02}"
            found = [row["date"] for row in days if row["date"].endswith(suffix)]
            if year:
                requested.add(year + suffix)
            elif found:
                requested.add(max(found))
        requested.update(re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", query))
    matches = []
    for pos, row in enumerate(days):
        day = row["date"]
        if requested and day not in requested:
            continue
        for part in re.split(r"(?<=[。！？!?])|(?<=\. )|\n", row["summary"]):
            text = part.strip()
            if not text:
                continue
            common = terms(text) & qt
            score = len(common) + 3 * any(t[0].isdigit() for t in common) + 6 * (day in query or day in requested)
            if score or (not qt and pos >= len(days) - 3):
                matches.append((score, day, text))
    matches.sort(key=lambda row: (row[0], row[1]), reverse=True)
    seen = set()
    for score, day, text in matches:
        if day in seen or text in seen:
            continue
        if matches[0][0] and not score:
            break
        seen.update((day, text))
        yield None, f"{day} {text}", day
        if len(seen) >= 6:
            return


def journal_context(ctx, manager):
    from .v3.host import is_v3
    if is_v3(manager):
        return _private(ctx, manager, _journal)
    trace = trace_for(ctx, manager)
    header = (
        "[Diary · impressions, not evidence]" if get_locale() == "en" else "【日记·主观感受，不作事实依据】"
    )
    return pack(trace, header, journal_rows(manager, ctx.user_msg), reserve=0)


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
    excluded = set(ctx.extras.get("current_address_fact_ids") or ())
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
            if not f.pinned and trace["chosen"] and trace["chosen"][-1]["id"] == f.id:
                accepted += 1
                linked += int(reason == "linked")

    header = (
        "[Memory · ? uncertain. Plans are not outcomes.]"
        if get_locale() == "en"
        else "【记忆·? 待证，计划不等于完成，未标日期勿推算】"
    )
    reserve = 0
    if cfg.get("day_summary_enabled") and not trace["journals"]:
        first = next(journal_rows(manager, query), None)
        if first:
            reserve = min(trace["budget"] // 3, estimate(first[1]) + 24)
    return pack(trace, header, rows(), reserve=reserve)


def _private(ctx, manager, build, *args):
    from copy import deepcopy
    from .v3.recall import guarded
    group_keys = ("current_group_id", "current_group_gname", "group_reply_as_sender", "group_user_name")
    if (any(ctx.extras.get(k) is not None for k in group_keys)
            or ctx.extras.get("ase_grounded_topics") or ctx.session.profile_id != manager._profile_id):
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
    if manager._cfg.get("day_summary_enabled"):
        days = prompt_rows(manager)
        parts = []
        for field, title in (("summary", ("Daily summary","当日摘要")),
                             ("diary", ("Impressions only","随记 · 主观感受"))):
            selected = [dict(date=d["date"],summary=d[field]) for d in days if d.get(field)]
            if not selected:
                continue
            header = "[" + title[0] + "]" if get_locale()=="en" else "【" + title[1] + "】"
            rows = journal_rows(manager, ctx.user_msg, entries=selected)
            text = pack(trace, ("\n" if parts else "") + header, rows)
            if text:
                parts.append(text)
        if parts:
            return "".join(parts)
    return ""


def directory_context(ctx, manager):
    return _private(ctx, manager, _directory)


def _directory(ctx, manager, trace):
    # Exact journal questions should not lose their excerpt to a list of topic names.
    if (manager._cfg.get("day_summary_enabled") and not trace.get("journals")
            and re.search(r"\d{4}-\d{2}-\d{2}|\d{1,2}\s*月\s*\d{1,2}\s*[日号]", ctx.user_msg or "")):
        if trace["estimated_tokens"] + trace["budget"] // 3 >= trace["budget"]:
            return ""
        remaining = trace["budget"]
        trace["budget"] -= trace["budget"] // 3
        try:
            return _directory_text(ctx, manager, trace)
        finally:
            trace["budget"] = remaining
    return _directory_text(ctx, manager, trace)


def _directory_text(ctx, manager, trace):
    from .v3 import topics, visibility
    allowed = visibility.authorized(manager)
    with manager.facts._connection(write=False) as db:
        entries = topics.directory(db, facts=allowed)
    app, guard = ctx.extras["app"], ctx.extras.get("read_guard")
    words = terms(ctx.user_msg or "")
    entries.sort(key=lambda e: -len(words & terms(" ".join([e["name"], *e["aliases"]]))))
    directory = _names([(e["id"], e["name"]) for e in entries], trace, get_locale(), app, ctx.session)
    if not guard or not ctx.user_msg or ctx.extras.get("local_preview"):
        return directory
    import json
    from .v3 import activity
    related = activity.related(manager, ctx.session, app, ctx.user_msg)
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
        if trace["estimated_tokens"] + cost > trace["budget"]:
            break
        lines.append(line)
        guard.activities.append(item)
        trace["estimated_tokens"] += cost
    return "\n".join(lines)


def _names(entries, trace, locale, app, session):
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
    # Leave room for the facts themselves even after a large import.
    free = min(trace["budget"] - trace["estimated_tokens"], trace["budget"] // 3)
    text = title
    count = 0
    for name in names:
        line = text + (" / " if count else "") + name
        if estimate(line + (suffix if count+1 < len(names) else "")) > free:
            text += suffix
            break
        count += 1
        text = line
    if estimate(text) > free:
        text, count = (suffix if estimate(suffix) <= free else ""), 0
    trace["directory"] = dict(shown=count, total=len(names), commitments=len(jobs))
    trace["estimated_tokens"] += estimate(text)
    return text


def _facts(ctx, manager, trace, limit):
    from .v3.recall import ranked
    store = getattr(ctx, "store", None)
    turns = store.get_recent(3) if store and getattr(ctx, "n_history_turns", 0) else ()
    recent = "\n".join(t["content"][:300] for t in turns if t["role"] == "user")
    facts, summaries, info = ranked(
        manager, ctx.user_msg, limit=limit, context=recent, details=True,
        allow_remote=ctx.extras.get("allow_remote_memory") is True and ctx.extras.get("agent_origin") == "user",
        preview=ctx.extras.get("local_preview"), exclude=ctx.extras.get("current_address_fact_ids") or ())
    trace.update(info)
    return _render(trace, facts, summaries, get_locale(), reserve=trace["budget"] // 3)


def _render(trace, facts, summaries, locale, reserve=0):
    en = locale == "en"
    title = "[Memories · plans are tentative]" if en else "【记忆·计划不等于完成】"
    lines = []
    for f in facts:
        ref = next(iter(f.evidence), None)
        source = f" [{ref['source']}:{ref['id']}]" if ref else ""
        if not ref and not f.is_manual:
            source = (" [Legacy memory; no transcript. Do not quote.]" if en
                      else " [旧版记忆，未附原话，不可当作原话引用]")
        line = " ".join(filter(None, (f.event_date, f.contextual_content()))) + source
        lines.append((f, line, trace["reasons"][f.id]))
    digests = [(None, ("Summary " if en else "总结 ") + name + " · " + body, tid)
               for tid, name, body in summaries[:2]]
    rows = ([r for r in lines if r[2] == "exact"] + digests + [r for r in lines if r[2] != "exact"])
    text = ""
    seen = set()
    for f, line, reason in rows:
        if line in seen:
            continue
        candidate = (text or title) + "\n" + line
        if estimate(candidate) + trace["estimated_tokens"] > trace["budget"] - reserve:
            trace["skipped"].append({"id": f.id if f else reason, "reason": "budget"})
            continue
        seen.add(line)
        if f:
            trace["chosen"].append(dict(id=f.id, reason=reason, version=semantic_version(f)))
        else:
            trace["summaries"].append(reason)
        text = candidate
    trace["estimated_tokens"] += estimate(text)
    return text


def reflection_context(ctx, manager):
    from .v3.recall import guarded, ranked
    ctx.memory_trace = {}
    if ctx.profile_id != manager._profile_id:
        return ""

    def read():
        turns = [t["content"][:300] for t in ctx.recent_turns if t.get("role") == "user"]
        directory = []
        facts, summaries, trace = ranked(manager, turns[-1] if turns else "", context="\n".join(turns[-3:-1]),
                                         limit=4, proactive=True, details=True, directory=directory)
        if trace.get("invalidated"):
            return "", trace
        trace.update(chosen=[], budget=int(manager._cfg.get("recall_budget") or 384), estimated_tokens=0)
        body = _render(trace, [f for f in facts if f.weight >= .6], summaries, ctx.locale,
                       reserve=trace["budget"] // 3)
        trace["estimated_tokens"] += int(bool(body))
        names = _names(directory, trace, ctx.locale, ctx.app, ctx.session)
        return "\n".join(filter(None, [names, body])), trace

    result = guarded(manager, read, session=ctx.session, app=ctx.app)
    if not result:
        return ""
    text, ctx.memory_trace = result
    return text
