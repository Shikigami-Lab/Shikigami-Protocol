"""Explicit, resumable indexing of migrated facts. No chat or scheduler hooks."""
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import time
from uuid import uuid4

from src.config.prompt_loader import get_locale, get_prompt
from src.prompt.macros import build_macro_table, expand_macros
from src.utils.persona_context import persona_prompt_parts, resolve_user_name
from ..engine import StaleEngine
from ..extraction_batches import message_hash
from . import cognition, host, specialist, topics, vectors, visibility
from .budget import BudgetDenied, BudgetLedger
from .decision import _route
from .queries import read_stamp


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
        names = [t["name"] for t in topics.directory(db, facts=facts)] if "topic" in tables else []
    # Store position is the original import order. A checkpoint is independent of coarse membership.
    rows = [f for f in facts if f.id in legacy]
    todo = [f for f in rows if f.id not in done or done[f.id] != visibility.revision(f)]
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
    configs = (profile.get("memory_config") or {}, m._global_memory_cfg)
    rules = get_prompt("memory_organize.organize", locale=locale)
    for cfg in configs:
        value = (cfg.get("v3_prompts") or {}).get("organize")
        if isinstance(value, dict):
            value = value.get(locale)
        if isinstance(value, str) and value.strip():
            rules = value.strip()
            break
    protocol = get_prompt("memory_organize.protocol", locale=locale)
    if not rules or not protocol:
        raise ValueError("Missing organization template")
    inputs = (profile.get("display_name"), resolve_user_name(profile, app),
              (profile.get("user_persona") or {}).get("introduction"))
    template = "\n".join([*persona_prompt_parts(profile), rules])
    protocol += """
{"items":[{"id":"ID","primary":"A","related":["B"]}],
 "summaries":[{"topic":"A","members":["ID"],"summary":"..."},{"topic":"B","members":["ID"],"summary":"..."}],
 "edges":[]}
edges[]: {"from":"ID","to":"OTHER_ID","relation":"related_to|continues","quote":"..."}"""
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


def _page(todo, names, limit):
    page, rows = {}, []
    for f in todo[:40]:
        row = dict(id=f.id, content=f.content, subject=f.subject, kind=f.kind, category=f.category,
                   date=f.event_date, status=f.event_status, inherited=visibility.is_legacy_inherited(f),
                   cited=any(r.get("quote_hash") for r in f.evidence))
        prompt = json.dumps(dict(topics=names, facts=rows + [row]), ensure_ascii=False)
        if len(prompt) > limit:
            if not page:
                raise BudgetDenied("Page capacity")
            break
        rows.append(row)
        page[f.id] = f
        payload = prompt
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


def estimate(app, session, m, todo, names):
    """Estimate against today's catalog. Generated topics can change later pages."""
    from types import SimpleNamespace
    from . import remote_vectors
    result = upgrade_config(app, m)
    n = len(todo) + len(names)
    result.update(pages=None, topic_cost=None, batches=0, vector_cost=None)
    if not todo:
        result.update(organize=False, vectors=False, remote=False, pages=0)
        return result
    if result["remote"]:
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
                    if rates:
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


def _apply(db, page, raw):
    data = json.loads(raw)
    groups = defaultdict(set)
    seen = set()
    for item in data["items"]:
        key = item["id"]
        if key in seen:
            raise ValueError("Repeated assignment")
        seen.add(key)
        related = item.get("related", [])
        topics.assign(db, page[key], item["primary"], related)
        for label in [item["primary"], *related]:
            groups[topics._clean(label).casefold()].add(key)
    if seen != page.keys():
        raise ValueError("Partial assignment")
    roots = topics._roots(db)
    ids = {k: roots[t] for k, t in db.execute("SELECT key,topic_id FROM topic_name")}
    for entry in data["summaries"]:
        label = topics._clean(entry["topic"]).casefold()
        members = entry["members"]
        if not isinstance(members, list) or len(set(members)) != len(members) or set(members) != groups.pop(label):
            raise ValueError("Wrong summary evidence")
        topics.summarize(db, list(page.values()), ids[label], members, entry["summary"])
    if groups:
        raise ValueError("Missing topic summary")
    for edge in data.get("edges", []):
        src, dst, rel, quote = (edge[k] for k in ("from", "to", "relation", "quote"))
        if (dst not in page or rel not in ("related_to", "continues")
                or not quote.strip() or quote not in page[src].content):
            raise ValueError("Unsupported relation")
        # Match the complete authorized source span, never a fact ID or a
        # substring. Keep both endpoints independently checkable by recall.
        digest = message_hash(quote)
        source = [r for r in page[src].evidence if r.get("quote_hash") == digest]
        target = [r for r in page[dst].evidence if r.get("quote_hash")]
        if source and target:
            refs = [f"{r['source']}:{r['id']}#{r['start_char']}-{r['end_char']}" for r in source + target]
            topics.link(db, src, dst, rel, evidence=refs)
    db.executemany("INSERT OR REPLACE INTO v3_organized VALUES(?,?)",
                   [(key, visibility.revision(f)) for key, f in page.items()])


def _claim(db, job):
    db.execute("CREATE TABLE IF NOT EXISTS v3_organized(fact_id TEXT PRIMARY KEY, revision TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS v3_organizer(id INTEGER PRIMARY KEY, owner TEXT, expires REAL)")
    return db.execute("""INSERT INTO v3_organizer VALUES(1,?,?)
        ON CONFLICT(id) DO UPDATE SET owner=excluded.owner,expires=excluded.expires
        WHERE owner=excluded.owner OR expires<?""", (job, time.time()+300, time.time())).rowcount


def _owns(db, job):
    return bool(db.execute("SELECT 1 FROM v3_organizer WHERE owner=? AND expires>?",
                           (job, time.time())).fetchone())


async def process(app, session, m, *, ledger=None, transport=None, expected_fingerprint=None, expected_scope=None):
    """One explicit click. Only committed pages survive an interruption."""
    job = "organize:" + uuid4().hex
    calls = 0
    claimed = False
    counts = dict(total=0, covered=0, pending=0, topics=0, legacy_index_missing=False)

    def bound():
        return (host._enabled(m, session) and host.current_manager(app, session) is m
                and Path(session.storage_root).absolute() == m.engine_registry.root)

    def result(state, reason=""):
        receipt = dict(status=state, reason=reason, requests=calls, job_id=job, **counts)
        if expected_scope and state == "completed":
            receipt["upgrade_scope"] = expected_scope
        return receipt

    if not bound():
        return result("conflict", "scope_changed") if expected_fingerprint is not None else result("disabled")
    try:
        limit = host.options(m)["max_requests"]
        expected = expected_fingerprint
        while True:
            view = _view(m)
            counts, todo, names, stamp, facts = view
            settings = _settings(app, session, m)
            current = _digest(settings, *view)
            if (not bound() or (expected is not None and current != expected)
                    or (expected_scope and vectors.upgrade_scope(m) != expected_scope)):
                return result("conflict", "scope_changed")
            if counts["legacy_index_missing"]:
                return result("disabled", "legacy_index_missing")
            if not todo:
                return result("completed")
            if calls >= limit:
                return result("paused_budget", "max_requests")
            with m.facts.transaction() as db:
                claimed = bool(_claim(db, job))
            if not claimed:
                return result("busy")
            template, inputs, protocol = settings[:3]
            system = expand_macros(template, build_macro_table(*inputs, now=datetime.now())) + "\n" + protocol
            try:
                page, prompt = _page(todo, names, host.options(m)["page_chars"])
            except BudgetDenied:
                return result("paused_budget", "page_capacity")

            def valid():
                # The transport invokes this again after budget reservation.
                # Neither legacy membership nor checkpoints bump the fact revision.
                if not bound() or fingerprint(app, session, m) != current:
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
                _apply(db, page, raw)
                if expected_scope:
                    expected_scope = vectors.upgrade_scope(m, db=db)
                # Advance only our own page and its catalog changes. Never adopt
                # a fresh configuration or a new source scope between requests.
                catalog = [t["name"] for t in topics.directory(db, facts=facts)]
                expected = _digest(settings, counts, todo[len(page):], catalog, stamp, facts)
    except BudgetDenied:
        return result("paused_budget", "budget_denied")
    except (PermissionError, StaleEngine):
        return result("conflict", "scope_changed")
    except Exception:
        return result("failed", "page_failed")
    finally:
        if claimed:
            try:
                with m.facts.transaction() as db:
                    db.execute("DELETE FROM v3_organizer WHERE owner=?", (job,))
            except StaleEngine:
                pass
