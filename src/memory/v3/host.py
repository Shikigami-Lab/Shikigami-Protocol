"""The one admission point for background memory work. No chat tools or worker."""
import asyncio
import json
import logging
from pathlib import Path
import time

from src.memory.engine import StaleEngine
from src.memory.source_policy import SourcePolicy
from src.memory.v3.budget import BudgetDenied, BudgetLedger, Limits

log = logging.getLogger(__name__)


def is_v3(manager):
    return getattr(getattr(manager, "engine_version", None), "engine", None) == "v3"


def current_manager(app, session):
    return getattr(app.state, "memory_managers", {}).get(session.profile_id)


def _profile(session):
    from src.config.profile_loader import ProfileLoader
    return ProfileLoader().load(session.profile_id)


def options(manager):
    cfg = manager._cfg
    from src.config.memory_v3 import forget_setting
    result = {name: cfg.get("v3_" + name, default) for name, default in (
        ("min_turns", 10), ("idle_minutes", 30), ("force_turns", 60),
        ("auto_enabled", True), ("page_chars", 32000), ("mandate_page_size", 10),
        ("max_requests", 8))}
    result["allow_forget"], _ = forget_setting(cfg, {})
    return result


def _ledger(manager, *, create=True):
    from src.utils.paths import get_project_root
    from .api_guard import version_key
    g = manager._global_memory_cfg
    cfg = manager._cfg
    root = Path(get_project_root()) / "data" / "memory"
    if create:
        root.mkdir(parents=True, exist_ok=True)
    limits = Limits(profile_calls=cfg.get("v3_daily_calls"), global_calls=g.get("v3_total_calls"),
                    profile_cost=cfg.get("v3_daily_cost"), global_cost=g.get("v3_total_cost"))
    return BudgetLedger(root / "usage.sqlite3", limits, create=create,
                        namespace=version_key(manager.engine_version)+":",
                        strict=limits.profile_cost is not None or limits.global_cost is not None)


def budget_snapshot(manager, job_id=None):
    from .specialist import snapshot
    return snapshot(manager, job_id)


def _enabled(manager, session):
    return bool(is_v3(manager) and manager._cfg.get("enabled")
                and manager._cfg.get("extraction_llm_preset") != "__none__"
                and manager._profile_id == session.profile_id
                and not getattr(session, "retired", False))


async def scheduled_review(app, session, manager, now):
    from . import batch_review
    if (_enabled(manager, session) and current_manager(app, session) is manager
            and options(manager)["allow_forget"] is True):
        return await batch_review.run(app, session, manager, now=now)


def tracking_enabled(app, session):
    """Effective chat permission, independent of autonomous tools and extraction."""
    manager = current_manager(app, session)
    runtime = getattr(app.state, "agent_runtime", None)
    return (is_v3(manager) and manager._profile_id == session.profile_id
            and getattr(manager, "_cfg", {}).get("enabled") is True
            and not getattr(session, "retired", False)
            and chat_tools_allowed(runtime, session.profile_id))


def chat_tools_allowed(runtime, pid):
    if not callable(getattr(runtime, "tools_allowed", None)):
        return False
    try:
        return runtime.tools_allowed(pid) is True
    except Exception as exc:
        log.warning("Tracking permission unavailable (%s)", type(exc).__name__)
        return False


def tracking_changed(manager):
    from . import scheduler
    manager.v3_tracking_since = time.time()
    try:
        with manager.facts.transaction() as db:
            scheduler.pause_tracking(db, manager.v3_tracking_since)
    except Exception as exc:
        log.warning("Tracking boundary retained in memory only (%s)", type(exc).__name__)


def get_mandates(app, session):
    commitments = getattr(app.state, "memory_commitments", None)
    if commitments is None or not tracking_enabled(app, session):
        return []
    manager = current_manager(app, session)
    return commitments.active(session.profile_id, manager.engine_version.profile_instance)


def _live_options(app, session, manager):
    enabled = tracking_enabled(app, session)
    return {**options(manager), "tracking_enabled": enabled,
            "tracking_since": getattr(manager, "v3_tracking_since", 0),
            "mandates": get_mandates(app, session) if enabled else []}


def capture(manager, session, app, profile, *, reason="auto", now=None, boundary=None, expected_job=None):
    """Freeze work before a reset can race the next turn. No model traffic here."""
    from . import scheduler, runner
    if not _enabled(manager, session):
        return None
    config = _live_options(app, session, manager)
    if reason in ("auto", "daily", "reset") and not config["auto_enabled"]:
        return None
    if boundary is not None:
        config["reset_through"] = boundary
    with manager.facts.transaction() as db:
        if reason == "manual":
            config["expected_job"] = expected_job
        else:
            config["revoked_pages"] = {r[0] for r in db.execute(
                """SELECT w.issued FROM v3_windows w JOIN runner_jobs j ON j.page=w.issued
                   WHERE j.status='conflict' AND j.reason='scope_changed'
                      OR j.status='cancelled' AND j.reason='revoked'""")}
            config["skip_pages"] = {page for page, status, pending, checkpoint, pages, failure in db.execute(
                """SELECT w.issued,j.status,j.pending,j.checkpoint,w.pages,j.reason FROM v3_windows w
                   JOIN runner_jobs j ON j.page=w.issued
                   WHERE j.status IN ('failed','paused_no_progress','interrupted')
                      OR (j.status='paused_budget' AND j.reason<>'request_limit')
                      OR (j.status='cancelled' AND j.reason<>'revoked')""")
                if not (status == "paused_no_progress" and pending is None and failure != "invalid_decision"
                        and runner.detachable(json.loads(checkpoint)) and not json.loads(pages)[0]["pending"])}
        return scheduler.prepare(db, session, app, profile, config=config, reason=reason,
                                 now=time.time() if now is None else now)


def memory_read(manager, session, request, *, work=None):
    """Resolve narrowly-scoped read requests. The caller never chooses another profile."""
    if not _enabled(manager, session) or not isinstance(request, dict):
        raise ValueError("Memory unavailable")
    name = request.get("name")
    q = request.get("query")
    if name == "entry_page" and work and isinstance(q, str) and len(q) <= 160:
        task, sep, index = q.rpartition(":")
        if (not sep or not index.isascii() or not index.isdecimal() or len(index) > 6
                or task not in {item["id"] for item in work["mandates"]}):
            raise ValueError("Unknown log page")
        # Return only coordinates. The decision builder must re-read authorized
        # rows from the host after restart or a membership change.
        return {"entry_page": int(index), "commitment_id": task}
    if (not isinstance(q, str) or not 0 < len(q.strip()) <= 256
            or name not in ("history_search", "memory_search", "topic_read", "timeline")):
        raise ValueError("Unsupported memory query")
    q = q.strip()
    if name == "history_search":
        # Deliberately do not call explicit user-history search. Automatic work
        # must not recover deliberately forgotten or excluded utterances.
        if not q.startswith("single:") or not q[7:].isascii() or not q[7:].isdigit() or len(q[7:]) > 18:
            return {"items": [], "visible_ids": []}
        from src.agent.business_tools import _history_db
        with _history_db(session, purpose="extract", manager=manager) as db:
            rows = db.execute(
                "SELECT role, timestamp, content FROM tool_messages WHERE id=? "
                "AND (role='user' OR (role='assistant' AND generation_status='completed'))",
                (int(q[7:]),)).fetchall()
        return {"items": [dict(role=r, timestamp=t, content=s) for r, t, s in rows], "visible_ids":[]}
    from . import topics
    from .visibility import authorized, revision as fact_action_revision
    if name == "topic_read":
        from . import vectors
        facts = authorized(manager)
        hits = vectors.topic_hits(manager, q) if vectors._enabled(manager) and vectors._route(manager)[0] == "local" else ()
        with manager.facts.transaction() as db:
            items = topics.candidates(db, q, limit=3, facts=facts, vector_ids=hits)
        return {"items":items, "visible_ids":[]}
    if name == "timeline":
        from .queries import timeline
        page = timeline(manager, q, limit=8, history=False, cursor=request.get("cursor", ""))
        return dict(page, query=q)
    from .recall import select
    facts = select(manager, q, limit=8)
    from .queries import activity_labels
    with manager.facts._connection(write=False) as db:
        labels = activity_labels(db, facts)
    items = [dict(id=f.id, content=f.contextual_content()[:600], revision=fact_action_revision(f),
                  date=f.event_date, subject=f.subject, activity=f.timeline.get("activity"),
                  metrics=f.timeline.get("metrics", []), emotional_note=f.emotional_note) for f in facts[:8]]
    return {"items":items, "visible_ids":[x["id"] for x in items]}


async def process(app, session, *, reason="auto", work=None, decide=None, now=None, ledger=None,
                  transport=None, expected_job=None, maintenance=True, defer_revision=None):
    """Process a sealed page. A minute tick can pick up the next page after restart."""
    from . import runner, scheduler
    m = current_manager(app, session)
    if not _enabled(m, session):
        return {"status":"disabled"}
    try:
        profile = _profile(session)
        if work is None:
            work = capture(m, session, app, profile, reason=reason, now=now, expected_job=expected_job)
        if expected_job is not None and (not work or work.get("key") != expected_job):
            return {"status":"conflict","reason":"stale_page"}
        if not work:
            result = {"status":"idle"}
            if maintenance and m._cfg.get("vector_enabled") and (
                    reason == "daily" or time.monotonic() >= getattr(m,"v3_next_index_check",0)):
                def permitted():
                    return (current_manager(app, session) is m and _enabled(m, session)
                            and m._cfg.get("v3_auto_rebuild") is True)

                if reason in ("auto", "daily") and permitted():
                    # Claim the idle slot before yielding to another wake-up.
                    if time.monotonic() < getattr(m, "v3_next_index_check", 0):
                        return result
                    m.v3_next_index_check = time.monotonic() + 300
                    sync = await m.repair_v3_index(allow_remote=True, automatic=permitted)
                    result["requests"] = sync.get("requests", 0)
                else:
                    sync = await m.repair_v3_index()
                result.update(index_pending=sync["status"] not in ("ready", "disabled"),
                              vector_status=sync["status"], facts_indexed=sync["facts_indexed"])
            return result
        config = options(m)
        version = m.engine_version
        from . import activity
        activities = activity.ingest(m, session, app)
        # Supplementary reads and directory contents can cite older messages
        # outside this window. A revocation must invalidate the decision too.
        policy = SourcePolicy(m._storage_root, version.profile_instance, profile_id=m._profile_id)
        scope = {"single", "@merge", "reflection"}
        scope.update(ref["source"] for f in m.facts.get_all() for ref in f.evidence
                     if isinstance(ref, dict) and isinstance(ref.get("source"), str))
        rights = policy.stream_versions(scope)
        history_revision = session.conversation_store.source_revision
        tracking = work.get("tracking_enabled", False)
        since = work.get("tracking_since", 0)
        work["authorization"] = {"sources": rights, "history": history_revision,
                                 "tracking": tracking, "tracking_since": since if tracking else 0,
                                 "epoch": version.epoch, "allow_forget": config["allow_forget"],
                                 "activities": [item["notification_id"] for item in activities]}

        def valid():
            return (current_manager(app, session) is m and _enabled(m, session)
                    and m.engine_registry.inspect() == version
                    and policy.stream_versions(scope) == rights
                    and session.conversation_store.source_revision == history_revision
                    and activity.check(m, session, app, activities)
                    and scheduler.valid(work, session, app, profile, config=_live_options(app, session, m)))

        if not valid():
            return {"status":"conflict"}
        async def specialize(page, requested):
            from .cognition import process as update_cognition
            return await update_cognition(app, session, m, page, requested,
                                          ledger=ledger or _ledger(m), transport=transport)

        if decide is None:
            from .decision import make_decider
            decide = make_decider(m, profile, app, ledger or _ledger(m), transport=transport)
        if activities:
            original = decide
            async def decide(page, context):
                # Supplemental context is never an evidence row. The page is a
                # disposable copy. The scheduler keeps its original fingerprint.
                page["state"] = {**page.get("state", {}), "activities": activities}
                return await original(page, context)
        result = await runner.run(m, work, decide=decide, read=lambda q: memory_read(m, session, q, work=work),
                                  validate=valid, allow_forget=config["allow_forget"], specialize=specialize,
                                  commitments=getattr(app.state, "memory_commitments", None) if tracking else None,
                                  max_requests=config["max_requests"], automatic=reason != "manual",
                                  defer_revision=defer_revision)
        result["page_status"] = result["status"]
        if result["status"] not in ("cancelled", "conflict"):
            with m.facts.transaction() as db:
                result["uncovered"] = scheduler.uncovered(db, work["window"])
            if result["uncovered"] and result["status"] == "completed":
                result["status"] = "partial"
            if (reason in ("auto", "daily") and config["auto_enabled"]
                    and result["status"] == "completed" and m._cfg.get("v3_evolution_enabled")):
                from . import revisit
                try:
                    await revisit.periodic(app, session, m, result, ledger=ledger, transport=transport)
                except (StaleEngine, BudgetDenied, ValueError, OSError):
                    # The page is committed. Never repeat it for an optional review.
                    result["persona_review"] = "unavailable"
            changed = result.get("changed_this_run", [])
            if m._cfg.get("vector_enabled") and changed:
                sync = await m.reconcile_v3_index(allow_remote=True, changed_ids=changed,
                    job_id=work["key"], max_requests=max(0,config["max_requests"]-result["requests"]))
                result["requests"] += sync.get("requests", 0)
                result.update(index_pending=sync["status"] not in ("ready", "disabled"),
                              vector_status=sync["status"], facts_indexed=sync["facts_indexed"])
        return result
    except StaleEngine:
        return {"status":"conflict"}
    except BudgetDenied:
        return {"status":"paused_budget"}


def schedule(app, session, reason, *, boundary=None):
    """Coalesce ordinary wake-ups. Durable work is owned by the store, not this task."""
    m = current_manager(app, session)
    if not _enabled(m, session):
        return
    if not tracking_enabled(app, session):
        # Observe even a coalesced wake-up before yielding to the event loop.
        m.v3_tracking_since = time.time()
    if not hasattr(app.state, "memory_v3_tasks"):
        app.state.memory_v3_tasks = {}
    tasks = app.state.memory_v3_tasks
    key = (session.profile_id, m.engine_version.epoch, reason)
    work = None
    if reason == "reset":
        work = capture(m, session, app, _profile(session), reason=reason, boundary=boundary)
        if not work:
            return
        key += (work["key"],)
    if key in tasks:
        return

    async def run():
        try:
            # Chat and reset wake-ups may index their own changes, never the backlog.
            await process(app, session, reason=reason, work=work, maintenance=False)
        except Exception as exc:
            log.warning("Memory job stopped (%s)", type(exc).__name__)
        finally:
            tasks.pop(key, None)
    tasks[key] = asyncio.create_task(run())
