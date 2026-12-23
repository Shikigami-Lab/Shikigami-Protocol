"""Scheduled comparison and independent manual previews for the current generation."""
from datetime import date
import json
from time import time
from uuid import uuid4

from .. import batch_curation as legacy
from ..fact_operations import _protected
from src.config.memory_v3 import task_instruction
from src.config.prompt_loader import get_locale
from . import episodes, host, operations, queries, runner, specialist, visibility
from .budget import BudgetDenied
from .management import digest, expect
from .operations import Blocked
from .store import load_facts
from .transport import SendError


def _last(db):
    return db.execute("SELECT max(day) FROM batch_reviews WHERE automatic "
                      "AND status IN ('applied','empty')").fetchone()[0]


def due(db, cfg, now, *, manager=None):
    from src.core.daily_memory_job import _curation_is_due
    if not _curation_is_due({"daily": {"day": _last(db)}}, cfg, now):
        return False
    # Only a completed review clears an earlier send failure. Unsent local
    # interruptions must neither hide that failure nor consume a full interval.
    for rowid, status, day, automatic in db.execute(
            "SELECT rowid,status,day,automatic FROM batch_reviews ORDER BY rowid DESC"):
        if status in ("applied", "empty", "preview"):
            break
        if automatic and day >= now.date().isoformat():
            return False
        if status == "paused_budget":
            continue
        if status not in ("conflict", "interrupted", "running"):
            return False
        if manager is not None:
            key, = db.execute("SELECT id FROM batch_reviews WHERE rowid=?", (rowid,)).fetchone()
            if not _unsent(manager, key):
                return False
    return True


def _unsent(manager, key):
    attempt = specialist.snapshot(manager, key)
    return attempt["calls"] == 0 or (
        bool(attempt.get("usage")) and all(r["state"] == "reserved" for r in attempt["usage"]))


def _needs_activity(f):
    return (f.kind in ("event", "experience") and f.event_date
            and not f.timeline.get("activity") and queries.completed_event(f))


def _activity_targets(subjects):
    return {n: f for n, f in enumerate(subjects, 1) if _needs_activity(f)}


def _activity_spans(response, targets):
    """An optional verbatim field chosen by the reviewer, never inferred from a query."""
    spans = []
    for item in response.get("items", []):
        if not isinstance(item, dict):
            continue
        value = item.pop("activity", None)
        f = targets.get(item["id"]) if type(item.get("id")) is int else None
        if f is None or item.get("action") != "keep" or not isinstance(value, str):
            continue
        value = value.strip()
        if not 0 < len(value) <= 64 or not value.isprintable():
            continue
        # Verify the model's citation in this fact only. Store offsets, never free-form text.
        pos = f.content.find(value)
        if pos >= 0:
            spans.append((f.id, visibility.revision(f), pos, pos + len(value)))
    return spans


def snapshot(app, m):
    cfg = m._cfg
    limit, size = legacy.review_options(cfg)
    stamp = queries.read_stamp(m)
    prompt = task_instruction(m._cfg, "review", get_locale())
    rules = digest(prompt, cfg.get("extraction_llm_preset"), limit)
    active = visibility.authorized(m, active=True)
    facts = sorted((f for f in active if not _protected(f)
                    and (f.evidence or visibility.is_legacy_inherited(f))), key=lambda f: (f.updated_at, f.id))
    with m.facts._connection(write=False) as db:
        previous = {k: (sig, over) for k, sig, over in db.execute(
            "SELECT id,signature,over_limit FROM batch_coverage")}
        last = _last(db)
    # Revisit only eligible records processed before activity labels existed.
    keys = {f.id: digest(("activity-v1", rules) if _needs_activity(f) else rules,
                         visibility.revision(f), legacy.batch_review_key(f)) for f in facts}
    pending = []
    for f in facts:
        prior, over = previous.get(f.id, (None, False))
        if keys[f.id] != prior or (len(active) > limit and not over):
            pending.append(f)
    enabled = host.options(m)["allow_forget"] is True
    interval = cfg.get("curation_interval_days", 1)
    revision = digest(stamp, rules, keys, len(active), size, enabled, interval,
                      cfg.get("curation_run_at_hour"), cfg.get("curation_run_at_minute"))
    expect(queries.read_stamp(m), stamp)
    return dict(revision=revision, active=len(active), active_limit=limit, batch_size=size,
                interval_days=interval, enabled=enabled, last_day=last), facts, pending, keys


def summary(row):
    return dict(review_id=row["id"], job_id=row["id"], status=row["status"], day=row["day"],
                automatic=bool(row["automatic"]), revision=row["revision"],
                count=len(json.loads(row["decisions"])), changed_ids=json.loads(row["changed"]))


def get(db, key):
    row = db.execute("SELECT * FROM batch_reviews WHERE id=?", (key,)).fetchone()
    if not row:
        raise Blocked("not_found")
    return row


def commit(db, key, decisions, selected, facts, *, comparisons=()):
    permitted = {d["id"] for d in decisions if d["action"] == "archive"}
    if not set(selected) <= permitted:
        raise Blocked("outside_review")
    latest = {r[0] for r in db.execute("SELECT id FROM batch_coverage WHERE review_id=?", (key,))}
    if not set(selected) <= latest:
        raise Blocked("stale_revision")
    scope = {f.id: visibility.revision(f) for f in facts if f.id in selected}
    if set(scope) != set(selected):
        raise Blocked("stale_revision")
    commands = [dict(op="archive", id=k, expected_revision=rev, _review=scope, group=key)
                for k, rev in scope.items()]
    revisions = {f.id: visibility.revision(f) for f in facts}
    actions = {fid: "archive" for fid in selected}
    for op in comparisons:
        if op["op"] == "consolidate":
            scope_ids = op["member_ids"]
        else:
            scope_ids = [op["id"], op.get("target_id") or op["support"]]
        if not set(scope_ids) <= latest or not set(scope_ids) <= revisions.keys():
            raise Blocked("outside_review")
        checked = {fid: revisions[fid] for fid in scope_ids}
        command = dict(op, group=key, _review=checked.copy())
        if op["op"] == "consolidate":
            command["member_revisions"] = checked
            if prior := op.get("previous_digest"):
                command["_review"][prior] = prior
            for fid in scope_ids:
                if fid not in op["keep_ids"]:
                    actions[fid] = "consolidate"
        elif "support" in command:
            command["_support"] = command.pop("support")
            command["expected_revision"] = checked[op["id"]]
            actions[op["id"]] = op["op"]
        else:
            command.update(expected_revision=checked[op["id"]], target_revision=checked[op["target_id"]])
            actions[op["id"]] = op["op"]
        scope.update({k: v for k, v in checked.items() if k != op.get("support")})
        commands.append(command)
    results = operations.apply(db, commands, {}, job_id=key)
    for r in results:
        if r["status"] == "unchanged" and r["op"] in ("link", "reinforce", "update"):
            actions.pop(r["id"], None)
            scope.pop(r["id"], None)
            continue
        if r["status"] != "applied":
            raise Blocked("stale_revision")
        r["operation_id"] = r["change_id"]
    after = {f.id: visibility.revision(f) for f in load_facts(db) if f.id in scope}
    for decision in decisions:
        applied = decision["id"] in after
        if decision["id"] in actions:
            decision["model_action"] = decision["action"] = actions[decision["id"]]
        decision["applied_action"] = actions.get(decision["id"], "keep")
        decision["outcome"] = ("not_selected" if decision["action"] == "archive" and not applied
                               else "blocked" if decision.get("model_action",decision["action"]) != decision["action"]
                               else "applied")
        if applied:
            decision["revision"] = after[decision["id"]]
    db.execute("UPDATE batch_reviews SET status='applied',changed=?,decisions=? WHERE id=?",
               (json.dumps(list(scope)), json.dumps(decisions), key))
    db.execute("""UPDATE runner_jobs SET status='completed',checkpoint=?,finished_at=? WHERE page=?""",
               (json.dumps(dict(results=results)), time(), key))
    return dict(status="applied", changed_ids=list(scope), job_id=key)


async def run(app, session, m, *, now=None, body=None):
    automatic = now is not None
    day = (now.date() if automatic else date.today()).isoformat()
    if automatic:
        with m.facts._connection(write=False) as db:
            if not due(db, m._cfg, now, manager=m):
                return
    if not host._enabled(m, session):
        raise Blocked("source_denied")
    info, facts, pending, keys = snapshot(app, m)
    rev = info["revision"]
    size = info["batch_size"]
    subjects, neighbours = episodes.select(m, facts, pending, size) if automatic else (pending[:size], {})
    if not automatic:
        expect(rev, body["expected_revision"])
        if "fact_ids" in body:
            chosen = set(body["fact_ids"])
            subjects = [f for f in facts if f.id in chosen]
            if len(subjects) != len(chosen) or len(subjects) > size:
                raise Blocked("outside_review")
    key = "review_" + uuid4().hex
    started = time()
    with m.facts.transaction() as db:
        if automatic and (not info["enabled"] or not due(db, m._cfg, now, manager=m)):
            return
        if not runner.claim_lease(db, key, started):
            raise Blocked("busy")
        if not db.execute("""INSERT OR IGNORE INTO batch_reviews
                (id,request_id,day,automatic,revision,status) VALUES(?,?,?,?,?,'running')""",
                (key, None if automatic else body["request_id"], day, automatic, rev)).rowcount:
            raise Blocked("duplicate_request")
        db.execute("""INSERT INTO runner_jobs(page,binding,status,checkpoint,started_at)
                      VALUES(?,?,'running','{}',?)""", (key, rev, started))

    def valid():
        if (host.current_manager(app, session) is not m or not host._enabled(m, session)
                or snapshot(app, m)[0]["revision"] != rev):
            return False
        with m.facts._connection(write=False) as db:
            return db.execute("SELECT 1 FROM runner_lease WHERE owner=? AND expires>?",
                              (key, time())).fetchone() is not None

    status, items, original = "interrupted", [], {}
    spans, comparisons = [], []
    projection = None
    try:
        if subjects:
            batch = legacy.ReviewBatch(tuple((f, None) for f in subjects), info["active"],
                                       info["active_limit"], frozenset(), independent=True)
            targets = _activity_targets(subjects) if automatic else {}
            if targets:
                with m.facts._connection(write=False) as db:
                    labels = queries.activity_labels(db, subjects)
                targets = {n: f for n, f in targets.items() if f.id not in labels}
            system, prompt = legacy.review_batch_messages(
                batch, review_prompt=task_instruction(m._cfg, "review", get_locale()),
                activity_targets=targets, comparison_protocol=episodes.protocol(get_locale()) if automatic else None)
            if automatic:
                prompt["content"], prior, projection = episodes.prepare(
                    m, subjects, neighbours, prompt["content"], day)
            raw = await specialist.generate(app, m, purpose="review", job_id=key, valid=valid,
                                            system=system["content"], prompt=prompt["content"])
            response = json.loads(raw)
            if targets and isinstance(response, dict) and isinstance(response.get("items"), list):
                spans = _activity_spans(response, targets)
            if automatic:
                comparisons = episodes.bind(response, subjects, prior)
            decisions, original = legacy.validate_batch_review(batch, response)
            items = [dict(id=d["fact_id"], content=d["content"], action=d["action"],
                          reason=d["reason"]) for d in decisions]
        with m.facts.transaction() as db:
            if not valid() or (projection is not None and not projection.recheck()):
                raise Blocked("stale_revision")
            # Store only validated action codes. Free-form model explanations
            # may contain withdrawn or unrelated material.
            safe = [dict(id=d["id"], action=d["action"], model_action=original[f.id]["action"],
                         revision=visibility.revision(f))
                    for d, f in zip(items, subjects, strict=True)]
            db.executemany("INSERT OR REPLACE INTO batch_coverage VALUES(?,?,?,?)",
                           [(f.id, keys[f.id], info["active"] > info["active_limit"], key) for f in subjects])
            outcome = "preview" if subjects else "empty"
            db.execute("UPDATE batch_reviews SET decisions=?,status=? WHERE id=?",
                       (json.dumps(safe), outcome, key))
            if automatic and subjects:
                commit(db, key, safe, [d["id"] for d in safe if d["action"] == "archive"], subjects,
                       comparisons=comparisons)
                if spans:
                    db.executemany("INSERT OR REPLACE INTO v3_activity_span VALUES(?,?,?,?)", spans)
                outcome = "applied"
            else:
                db.execute("UPDATE runner_jobs SET status='completed',finished_at=? WHERE page=?", (time(), key))
        status = outcome
    except BudgetDenied:
        # Only a confirmed zero-send denial may be retried automatically.
        status = "paused_budget" if _unsent(m, key) else "failed"
    except (Blocked, PermissionError):
        status = "conflict"
        raise Blocked("stale_revision") from None
    except (ValueError, TypeError, SendError, TimeoutError):
        status = "failed"
    finally:
        with m.facts.transaction() as db:
            db.execute("DELETE FROM runner_lease WHERE owner=?", (key,))
            db.execute("UPDATE batch_reviews SET status=? WHERE id=? AND status='running'", (status, key))
            db.execute("""UPDATE runner_jobs SET status=?,reason=?,finished_at=?
                          WHERE page=? AND status='running'""", (status, status, time(), key))
    return dict(review_id=key, revision=rev, status=status, items=items if status == "preview" else [])
