"""Explicit, resumable indexing of migrated facts. No chat or scheduler hooks."""
from array import array
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import time
from uuid import uuid4

from src.config.prompt_loader import get_locale, get_prompt
from src.prompt.macros import build_macro_table, expand_macros
from src.utils.persona_context import persona_prompt_parts, resolve_user_name
from src.config.memory_v3 import DEFAULTS
from ..engine import StaleEngine
from ..extraction_batches import message_hash
from . import cognition, host, specialist, topics, vectors, visibility
from .budget import BudgetDenied, BudgetLedger
from .decision import _route
from .queries import read_stamp


def _catalog(db, facts):
    entries, _, members = topics._catalog(db, facts)
    coarse = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_legacy_topics'").fetchone():
        coarse = dict(db.execute("SELECT fact_id,label FROM v3_legacy_topics WHERE basis='category'"))
    visible = {f.id: f.content for f in facts}
    result = {}
    for tid, entry in entries.items():
        name = entry["name"]
        sample = next((k for k in sorted(members[tid])
                       if (coarse.get(k) or "").casefold() != name.casefold()), None)
        if sample is not None:
            result[name] = (entry["scope"] or visible[sample])[:64]
    return result


def _neighbors(m, todo):
    """Rank around the first indexed pending fact. Ties retain import order."""
    if len(todo) < 2 or not vectors._enabled(m):
        return todo
    try:
        with m.facts._connection(write=False) as db:
            rows = vectors._rows(db, vectors._route(m), vectors._facts(todo))
            values = {key: array("f", blob) for (_, key), blob in rows if blob}
        anchor = next((values[f.id] for f in todo if f.id in values), None)
        if anchor is None:
            return todo
        # Stored projections are unit vectors. Missing/incompatible rows stay in order.
        def score(f):
            value = values.get(f.id)
            if value is None or len(value) != len(anchor):
                return -2
            return sum(a*b for a, b in zip(anchor, value))
        return sorted(todo, key=score, reverse=True)
    except (ValueError, TypeError, KeyError, AttributeError):
        return todo


def _view(m):
    try:
        stamp = read_stamp(m)
    except ValueError as exc:
        raise StaleEngine("Invalid organization scope") from exc
    facts = visibility.authorized(m, active=True)
    with m.facts._connection(write=False) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        legacy = {r[0] for r in db.execute("SELECT fact_id FROM v3_legacy_ids")} if "v3_legacy_ids" in tables else set()
        done = dict(db.execute("SELECT fact_id,revision FROM v3_organized")) if "v3_organized" in tables else {}
        names = _catalog(db, facts) if "topic" in tables else {}
        from .classification import locks
        protected = locks(db)
    rows = [f for f in facts if f.id in legacy]
    todo = [f for f in rows if f.id not in protected and done.get(f.id) != visibility.revision(f)]
    if read_stamp(m) != stamp:
        raise StaleEngine("Index view changed")
    counts = dict(total=len(rows), pending=len(todo), covered=len(rows)-len(todo), topics=len(names),
                  legacy_index_missing="v3_legacy_ids" not in tables)
    return counts, todo, names, stamp, facts


def status(m):
    return _view(m)[0]


def _settings(app, session, m):
    profile = cognition.effective(m, host._profile(session))
    locale = get_locale()
    from src.config.memory_v3 import resolve_settings, task_instruction
    rules = task_instruction(resolve_settings(m._global_memory_cfg, profile), "organize", locale)
    protocol = get_prompt("memory_organize.protocol", locale=locale)
    if not rules or not protocol:
        raise ValueError("Missing organization template")
    inputs = (profile.get("display_name"), resolve_user_name(profile, app),
              (profile.get("user_persona") or {}).get("introduction"))
    template = "\n".join([*persona_prompt_parts(profile), rules])
    preset = m._cfg.get("extraction_llm_preset")
    try:
        model, output, route = _route(getattr(app.state, "config", None), preset)
        endpoint = (model, output, route["provider"], route["url"])
    except BudgetDenied:
        endpoint = None  # Overview must still work before a model is configured.
    options = host.options(m)
    limits = (options["max_requests"], options["page_chars"], m._cfg.get("v3_daily_calls"),
              m._cfg.get("v3_daily_cost"), m._global_memory_cfg.get("v3_total_calls"),
              m._global_memory_cfg.get("v3_total_cost"))
    return (template, inputs, protocol, locale, preset, endpoint, limits, host._enabled(m, session))


def _digest(settings, counts, todo, names, stamp, facts):
    pending = [(f.id, visibility.revision(f)) for f in todo]
    return topics._hash([settings, stamp, counts["legacy_index_missing"], pending, names,
                         sorted(f.id for f in facts)])


def _prompt_key(settings):
    # Template, macro inputs (including user introduction), protocol and locale.
    # Engine enablement differs before migration. Never include the live clock.
    return topics._hash(settings[:4])


def fingerprint(app, session, m, *, expected_prompt=None):
    """Read effective cognition before the caller takes the write transaction."""
    settings = _settings(app, session, m)
    if expected_prompt is not None and _prompt_key(settings) != expected_prompt:
        raise StaleEngine("Organization inputs changed")
    # The send guard re-reads these same inputs as part of the full fingerprint.
    return _digest(settings, *_view(m))


def _prioritize(m, ordered, names, facts):
    """Use authorized, already indexed evidence. No additional model requests."""
    if not names or not ordered:
        return names
    # Topic vectors need not exist yet during initial migration. Nearby
    # previously classified facts can still contribute their topic.
    pending = ordered[0]
    with m.facts._connection(write=False) as db:
        primary = topics.primary_names(db, facts)
        peers = [f for f in facts if primary[f.id] in names and f.id != pending.id]
        vector_ids = []
        if peers and vectors._enabled(m):
            docs = vectors._facts([pending, *peers])
            values = {key: array("f", blob) for (_, key), blob in vectors._rows(
                db, vectors._route(m), docs) if blob}
            anchor = values.get(pending.id)
            if anchor:
                near = sorted(((sum(a*b for a, b in zip(anchor, v)), key)
                               for key, v in values.items() if key != pending.id and len(v) == len(anchor)),
                              reverse=True)
                ids = {name: tid for tid, name in db.execute("SELECT id,name FROM topic")}
                vector_ids = list(dict.fromkeys(ids[primary[key]] for score, key in near[:8]
                                                if score > 1 - m._cfg.get("semantic_distance", DEFAULTS["semantic_distance"])))
        selected = topics.candidates(db, pending.content, facts=facts, vector_ids=vector_ids)
    first = {t["name"]: names[t["name"]] for t in selected if t["name"] in names}
    return {**first, **names}


def _page(todo, names, limit, *, preferred=()):
    page, rows = {}, []
    for f in todo[:40]:
        row = dict(n=len(rows)+1, id=f.id, content=f.content, subject=f.subject, kind=f.kind, category=f.category,
                   date=f.event_date, status=f.event_status, inherited=visibility.is_legacy_inherited(f),
                   cited=any(r.get("quote_hash") for r in f.evidence))
        prompt = json.dumps(dict(topics=list(names), facts=rows + [row]), ensure_ascii=False, separators=(",", ":"))
        if len(prompt) > limit:
            if not page:
                raise BudgetDenied("Page capacity")
            break
        rows.append(row)
        page[f.id] = f
        payload = prompt
    # Never displace a fact to fit extra context.
    # Mark prior draft decisions separately from the old catalog under review.
    # Retain the entire catalog and page even when optional context cannot fit.
    context = {}
    if preferred:
        selected = set(preferred)
        labels = [name for name in names if name in selected]
        if labels:
            candidate = json.dumps(dict(topics=list(names), preferred=labels, facts=rows),
                                   ensure_ascii=False, separators=(",", ":"))
            if len(candidate) <= limit:
                context["preferred"] = labels
                payload = candidate
    if isinstance(names, dict) and names:
        examples = {}
        for label, sample in names.items():
            examples[label] = sample
            candidate = json.dumps(dict(topics=list(names), examples=examples, facts=rows, **context),
                                   ensure_ascii=False, separators=(",", ":"))
            if len(candidate) > limit:
                break
            payload = candidate
    return page, payload


def upgrade_config(app, m):
    """Public capabilities plus an opaque comparison key for the reviewed routes."""
    from . import remote_vectors, vectors
    cfg = m._cfg
    preset = cfg.get("extraction_llm_preset")
    endpoint = vector = binding = None
    if cfg.get("enabled"):
        try:
            model, output, route = _route(getattr(app.state, "config", None), preset)
            endpoint = (model, output, route["provider"], route["url"])
        except BudgetDenied:
            pass
        if cfg.get("vector_enabled"):
            try:
                candidate = vectors._route(m)
                if candidate[0] != "local" and not cfg["embedding"].get("offline"):
                    binding = remote_vectors._binding(cfg["embedding"])
                if candidate[1] and (candidate[0] == "local" or binding):
                    vector = candidate
            except (KeyError, ValueError, TypeError, AttributeError):
                pass
    options = host.options(m)
    global_cfg = getattr(m, "_global_memory_cfg", {})
    key = topics._hash([preset, endpoint, vector, binding, options["max_requests"],
                        options["page_chars"], cfg.get("v3_daily_calls"), cfg.get("v3_daily_cost"),
                        global_cfg.get("v3_total_calls"), global_cfg.get("v3_total_cost"),
                        (cfg.get("v3_prompts") or {}).get("organize"), get_locale()])
    return dict(config=key, limit=options["max_requests"], organize=bool(endpoint),
                model=endpoint[0] if endpoint else None, vectors=bool(vector),
                remote=bool(vector and vector[0] != "local"), embedding=vector[1] if vector else None)


def estimate(app, session, m, todo, names, *, settings=None, include_vectors=True):
    """Estimate against today's catalog. Generated topics can change later pages."""
    from types import SimpleNamespace
    from . import remote_vectors
    result = upgrade_config(app, m)
    n = len(todo) + len(names)
    result.update(pages=None, topic_cost=None, batches=0, vector_cost=None)
    if not todo:
        result.update(organize=False, vectors=False, remote=False, pages=0)
        return result
    if include_vectors and result["remote"]:
        result["batches"] = (n + 63) // 64
        # Use an isolated policy holder. Only quote known fixed-window rates.
        holder = SimpleNamespace(_cfg=m._cfg, _profile_id=m._profile_id)
        remote_vectors.bind(holder)
        try:
            from .vectors import _route as vector_route
            _, model, base = vector_route(m)
            rates, bound = holder.v3_vector_policy(profile_id=m._profile_id, purpose="index",
                                                   model=model, url=base+"embeddings", texts=[""])
            if rates:
                result["vector_cost"] = rates.input * bound * n
        except (BudgetDenied, TypeError, ValueError):
            pass
    if not result["organize"]:
        return result
    try:
        if settings is None:
            settings = _settings(app, session, m)
        result["prompt_key"] = _prompt_key(settings)
        template, inputs, protocol = settings[:3]
        system = expand_macros(template, build_macro_table(*inputs, now=datetime.now())) + "\n" + protocol
        model, output, route = _route(app.state.config, m._cfg.get("extraction_llm_preset"))
        offset = pages = cost = 0
        while offset < len(todo):
            page, prompt = _page(todo[offset:offset+40], names, host.options(m)["page_chars"])
            pages += 1
            offset += len(page)
            if cost is not None:
                try:
                    rates, bound = specialist.quote(app, SimpleNamespace(strict=False), model, route,
                                                    system, prompt, output)
                    if rates and output is not None:
                        i, o, cached, reasoning = rates.prices()
                        cost += max(i, cached)*bound + max(o, reasoning)*output
                    else:
                        cost = None
                except BudgetDenied:
                    cost = None
        result.update(pages=pages, topic_cost=cost)
    except (BudgetDenied, ValueError, AttributeError, KeyError, TypeError):
        result["organize"] = False
    return result


def _numbered(db, page, data, names):
    def resolve(label):
        return topics.proposal(label, names)

    by_number = {str(i): key for i, key in enumerate(page, 1)}
    choices = defaultdict(dict)
    unsafe = set()
    categories = {topics._clean(f.category).casefold() for f in page.values() if f.category and f.category.strip()}
    for label, numbers in data["groups"].items():
        if not label.strip() or not isinstance(numbers, list):
            continue
        name = topics._clean(label)
        folded = name.casefold()
        for number in numbers:
            key = by_number.get(str(number).strip())
            if key is None or folded in categories:
                unsafe.add(folded)
                continue
            choices[key][folded] = name
    accepted = {}
    members = defaultdict(list)
    for key, labels in choices.items():
        if len(labels) != 1:
            unsafe.update(labels)
            continue
        folded, name = next(iter(labels.items()))
        accepted[key] = name
        members[folded].append(key)
    if not accepted:
        raise ValueError("No usable assignments")
    related = defaultdict(list)
    extra = data.get("related")
    if isinstance(extra, dict):
        for label, numbers in extra.items():
            if not label.strip() or not isinstance(numbers, list):
                continue
            name = topics._clean(label)
            folded = name.casefold()
            if folded in categories:
                continue
            for number in numbers:
                key = by_number.get(str(number).strip())
                if key not in accepted:
                    unsafe.add(folded)
                elif key not in members[folded]:
                    related[key].append(name)
                    members[folded].append(key)
    for key, name in accepted.items():
        existing = topics.for_fact(db, key)[1:]
        topics.assign(db, page[key], resolve(name), existing + [resolve(t) for t in related[key]])
    summaries = data.get("summaries")
    if isinstance(summaries, dict):
        roots = topics._roots(db)
        ids = {k: roots[t] for k, t in db.execute("SELECT key,topic_id FROM topic_name")}
        for label, text in summaries.items():
            if not label.strip() or not isinstance(text, str) or not text.strip():
                continue
            folded = topics._clean(label).casefold()
            if folded in members and folded not in unsafe:
                topics.summarize(db, list(page.values()), ids[resolve(label).casefold()], members.pop(folded), text)
    return accepted


def _apply(db, page, raw, catalog=None):
    data = json.loads(raw)
    # Live callers supply their authorized catalog. Never use a hidden topic
    # as an automatic match, even if its spelling is close.
    names = list(catalog) if catalog is not None else [t["name"] for t in topics.directory(db)]
    if isinstance(data.get("groups"), dict):
        accepted = _numbered(db, page, data, names)
    else:
        _legacy_apply(db, page, data, names)
        accepted = page
    db.executemany("INSERT OR REPLACE INTO v3_organized VALUES(?,?)",
                   [(key, visibility.revision(page[key])) for key in accepted])
    return page.keys() - accepted.keys()


def _legacy_apply(db, page, data, names):
    groups = defaultdict(set)
    seen = set()
    for item in data["items"]:
        key = item["id"]
        if key in seen:
            raise ValueError("Repeated assignment")
        seen.add(key)
        related = item.get("related", [])
        if not isinstance(related, list):
            raise ValueError("Invalid related topics")
        primary = topics.proposal(item["primary"], names)
        related = [topics.proposal(t, names) for t in related]
        topics.assign(db, page[key], primary, topics.for_fact(db, key)[1:] + related)
        for label in [primary, *related]:
            groups[topics._clean(label).casefold()].add(key)
    if seen != page.keys():
        raise ValueError("Partial assignment")
    roots = topics._roots(db)
    ids = {k: roots[t] for k, t in db.execute("SELECT key,topic_id FROM topic_name")}
    for entry in data.get("summaries") or []:
        label = topics.proposal(entry["topic"], names).casefold()
        members = entry["members"]
        if not isinstance(members, list) or len(set(members)) != len(members) or set(members) != groups.pop(label):
            raise ValueError("Wrong summary evidence")
        if isinstance(entry.get("summary"), str) and entry["summary"].strip():
            topics.summarize(db, list(page.values()), ids[label], members, entry["summary"])
    for edge in data.get("edges", []):
        src, dst, rel = (edge[k] for k in ("from", "to", "relation"))
        quote = edge.get("quote")
        if (src not in page or dst not in page or rel not in ("related_to", "continues")
                or quote is not None and (not quote.strip() or quote not in page[src].content)):
            raise ValueError("Unsupported relation")
        # Both endpoints are already authorized. A legacy excerpt narrows the source.
        source = [r for r in page[src].evidence if r.get("quote_hash")]
        if quote is not None:
            source = [r for r in source if r["quote_hash"] == message_hash(quote)]
        target = [r for r in page[dst].evidence if r.get("quote_hash")]
        if source and target:
            refs = [f"{r['source']}:{r['id']}#{r['start_char']}-{r['end_char']}" for r in source + target]
            topics.link(db, src, dst, rel, evidence=refs)


def _claim(db, job, *, legacy=True):
    if legacy:
        db.execute("CREATE TABLE IF NOT EXISTS v3_organized(fact_id TEXT PRIMARY KEY, revision TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS v3_organizer(id INTEGER PRIMARY KEY, owner TEXT, expires REAL)")
    return db.execute("""INSERT INTO v3_organizer VALUES(1,?,?)
        ON CONFLICT(id) DO UPDATE SET owner=excluded.owner,expires=excluded.expires
        WHERE owner=excluded.owner OR expires<?""", (job, time.time()+300, time.time())).rowcount


def _owns(db, job):
    return bool(db.execute("SELECT 1 FROM v3_organizer WHERE owner=? AND expires>?",
                           (job, time.time())).fetchone())


def _budget_reason(exc):
    reason = str(exc)
    if reason == "daily request limit":
        return "daily_calls"
    if reason == "daily amount unavailable":
        return "daily_amount"
    if "ledger" in reason:
        return "ledger_unavailable"
    if "rate" in reason or "bound" in reason:
        return "rate_unknown"
    return "budget_denied"


async def process(app, session, m, *, ledger=None, transport=None, expected_fingerprint=None,
                  expected_scope=None, draft=None):
    """One explicit click. Only committed pages survive an interruption."""
    job = "organize:" + uuid4().hex
    calls = 0
    claimed = False
    counts = dict(total=0, covered=0, pending=0, topics=0, legacy_index_missing=False)

    def bound():
        return (host._enabled(m, session) and host.current_manager(app, session) is m
                and Path(session.storage_root).absolute() == m.engine_registry.root)

    def result(state, reason=""):
        resumable = bool(counts["pending"] and state in ("paused_budget", "failed"))
        receipt = dict(status=state, reason=reason, requests=calls, job_id=job, sent=calls > 0,
                       can_resume=resumable, **counts)
        if expected_scope and state == "completed":
            receipt["upgrade_scope"] = expected_scope
        return receipt

    if not bound():
        return result("conflict", "scope_changed") if expected_fingerprint is not None else result("disabled")
    try:
        limit = host.options(m)["max_requests"]
        expected = expected_fingerprint
        deferred = set()
        retried = set()
        while True:
            view = draft.view() if draft else _view(m)
            counts, todo, names, stamp, facts = view
            settings = _settings(app, session, m)
            if draft and settings != draft.settings:
                return result("conflict", "scope_changed")
            current = _digest(settings, *view)
            if (not bound() or (expected is not None and current != expected)
                    or (expected_scope and vectors.upgrade_scope(m) != expected_scope)):
                return result("conflict", "scope_changed")
            if counts["legacy_index_missing"]:
                return result("disabled", "legacy_index_missing")
            if not todo:
                return result("completed")
            fresh = [f for f in todo if f.id not in deferred]
            if not fresh:
                return result("failed", "partial_assignment")
            if calls >= limit:
                return result("paused_budget", "max_requests")
            with m.facts.transaction() as db:
                claimed = bool(_claim(db, job, legacy=draft is None))
            if not claimed:
                return result("busy")
            template, inputs, protocol = settings[:3]
            system = expand_macros(template, build_macro_table(*inputs, now=datetime.now())) + "\n" + protocol
            try:
                ordered = _neighbors(m, fresh)
                if len(ordered) < 40:
                    ordered.extend(f for f in todo if f.id in deferred and f.id not in retried)
                prioritized = _prioritize(m, ordered, names, facts)
                preferred = {labels[0] for labels in draft.choices.values() if labels} if draft else ()
                page, prompt = _page(ordered, prioritized, host.options(m)["page_chars"], preferred=preferred)
            except BudgetDenied:
                return result("paused_budget", "page_capacity")

            def valid():
                # The transport invokes this again after budget reservation.
                # Neither legacy membership nor checkpoints bump the fact revision.
                if not bound():
                    return False
                if draft:
                    fresh_view = type(draft)(app, session, m)
                    if fresh_view.scope != draft.scope or fresh_view.choices != draft.choices:
                        return False
                elif fingerprint(app, session, m) != current:
                    return False
                with m.facts._connection(write=False) as db:
                    return _owns(db, job) and (not expected_scope or
                                               vectors.upgrade_scope(m, db=db) == expected_scope)

            if ledger is None:
                ledger = host._ledger(m)
            try:
                raw = await specialist.generate(app, m, purpose="organize", job_id=job, system=system,
                                                prompt=prompt, valid=valid, ledger=ledger, transport=transport)
            except Exception:
                if isinstance(ledger, BudgetLedger):
                    attempts = ledger.rows(profile_id=m._profile_id, job_id=ledger.namespace + job)
                    calls = sum(r["state"] not in ("released", "reserved") for r in attempts)
                raise
            calls += 1
            if not valid():
                return result("conflict", "scope_changed")
            with m.facts.transaction() as db:
                if not _owns(db, job) or read_stamp(m) != stamp:
                    return result("conflict", "scope_changed")
                if expected_scope and vectors.upgrade_scope(m, db=db) != expected_scope:
                    return result("conflict", "scope_changed")
                missing = draft.save(db, page, raw, names) if draft else _apply(db, page, raw, names) or set()
                retried.update(deferred.intersection(page))
                deferred.update(missing)
                if draft:
                    expected = None
                    continue
                accepted = page.keys() - missing
                if expected_scope:
                    expected_scope = vectors.upgrade_scope(m, db=db)
                # Advance only our own page and its catalog changes. Never adopt
                # a fresh configuration or a new source scope between requests.
                catalog = _catalog(db, facts)
                remaining = [f for f in todo if f.id not in accepted]
                revision = db.execute("SELECT revision FROM v3_fact_state").fetchone()[0]
                next_stamp = (stamp[0], revision, *stamp[2:])
                expected = _digest(settings, counts, remaining, catalog, next_stamp, facts)
    except BudgetDenied as exc:
        return result("paused_budget", _budget_reason(exc))
    except (PermissionError, StaleEngine):
        return result("conflict", "scope_changed")
    except Exception:
        return result("failed", "unknown_outcome" if calls else "page_failed")
    finally:
        if claimed:
            try:
                with m.facts.transaction() as db:
                    db.execute("DELETE FROM v3_organizer WHERE owner=?", (job,))
            except StaleEngine:
                pass
