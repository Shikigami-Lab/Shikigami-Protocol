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


def journal_rows(manager, query):
    qt = terms(query)
    blocked = manager.facts.excluded_diary_dates()
    days = [row for row in manager.day_store.get_all() if row["date"] not in blocked]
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
    trace = trace_for(ctx, manager)
    header = (
        "[Diary · impressions, not evidence]" if get_locale() == "en" else "【日记·主观感受，不作事实依据】"
    )
    return pack(trace, header, journal_rows(manager, ctx.user_msg), reserve=0)


def fact_context(ctx, manager, limit, emotion=""):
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
