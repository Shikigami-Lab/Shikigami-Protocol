"""Page-local Memory Agent. The host owns transport budgets and source policy."""
import asyncio
from copy import deepcopy
from dataclasses import astuple
from hashlib import sha256
import json
from time import time
from uuid import uuid4

from ..engine import StaleEngine
from .budget import BudgetDenied
from .commitments import PausedSource
from .identity import Anchor
from .transport import SendError
from . import outbox


_LEASE_SECONDS = 300
_STALL_LIMIT = 2
_ACTIONS = {'add', 'update', 'reinforce', 'link', 'merge', 'consolidate',
            'archive', 'forget', 'keep'}


def init(db):
    outbox.init(db)
    db.execute("""CREATE TABLE IF NOT EXISTS batch_reviews(
        id TEXT PRIMARY KEY, request_id TEXT UNIQUE, day TEXT, automatic INTEGER,
        revision TEXT, status TEXT, decisions TEXT DEFAULT '[]', changed TEXT DEFAULT '[]')""")
    db.execute("""CREATE TABLE IF NOT EXISTS batch_coverage(
        id TEXT PRIMARY KEY, signature TEXT, over_limit INTEGER, review_id TEXT)""")
    if "review_id" not in {r[1] for r in db.execute("PRAGMA table_info(batch_coverage)")}:
        db.execute("ALTER TABLE batch_coverage ADD COLUMN review_id TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS runner_lease(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT, expires REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS runner_jobs(
        page TEXT PRIMARY KEY, binding TEXT NOT NULL, status TEXT NOT NULL,
        checkpoint TEXT NOT NULL, pending TEXT, reason TEXT NOT NULL DEFAULT '')""")
    columns = {row[1] for row in db.execute('PRAGMA table_info(runner_jobs)')}
    for name, kind in (("reason", "TEXT NOT NULL DEFAULT ''"), ("template_id", "TEXT"),
                       ("started_at", "REAL"), ("finished_at", "REAL")):
        if name not in columns:
            db.execute(f"ALTER TABLE runner_jobs ADD COLUMN {name} {kind}")


def claim_lease(db, owner, now):
    return db.execute("""INSERT INTO runner_lease VALUES(1,?,?)
        ON CONFLICT(singleton) DO UPDATE SET owner=excluded.owner,
        expires=excluded.expires WHERE expires<=?""", (owner, now + _LEASE_SECONDS, now)).rowcount


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(data):
    return sha256(_json(data).encode()).hexdigest()


def _decision(reply, work, reads):
    if not isinstance(reply, dict) or reply.keys() - {'operations', 'reads', 'remaining', 'continue', 'cognition'}:
        raise ValueError('Invalid decision')
    requested = reply.get('cognition', [])
    if (not isinstance(requested, list) or len(requested) > 2
            or any(item not in ('portrait', 'evolution') for item in requested)):
        raise ValueError('Invalid cognitive task')
    ops = reply.get('operations')
    queries = reply.get('reads', [])
    remaining = reply.get('remaining', [])
    more = reply.get('continue', False)
    if (not isinstance(ops, list) or not all(isinstance(op, dict) for op in ops)
            or not isinstance(queries, list) or type(more) is not bool
            or not isinstance(remaining, (list, str))):
        raise ValueError('Invalid decision')
    for op in ops:
        if (not isinstance(op.get('op'), str) or not isinstance(op.get('group', ''), str)
                or not isinstance(op.get('resolves', ''), str)):
            raise ValueError('Invalid operation')
    from .decision import valid_read
    if not all(valid_read(q) for q in queries):
        raise ValueError('Invalid memory query')

    # Missing only in minimal test adapters. An explicit empty list denies all targets.
    visible = None
    for source in [work, *reads]:
        if 'visible_ids' in source:
            ids = source['visible_ids']
            if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
                raise ValueError('Invalid visibility scope')
            visible = (visible or set()).union(ids)
    if not work.get('tracking_enabled', True):
        blocked = outbox.ACTIONS | {'skip_tracking'}
        groups = {op['group'] for op in ops if op['op'] in blocked and op.get('group')}
        ops = [op for op in ops if op['op'] not in blocked and op.get('group') not in groups]
        queries = [q for q in queries if q['name'] != 'entry_page']
    cursors = {(page.get("query"), page["cursor"]) for page in reads if page.get("cursor")}
    next_pages = [q["query"] for q in queries if q["name"] == "entry_page"
                  and q["query"] in work.get("_next_pages", ())]
    next_pages.extend(q["cursor"] for q in queries if q["name"] == "timeline"
                      and (q["query"].strip(), q.get("cursor")) in cursors)
    return dict(operations=ops, reads=queries, remaining=remaining, cognition=requested,
                more=more, visible=None if visible is None else sorted(visible),
                entry_targets=work.get('_entry_targets'),
                next_pages=next_pages,
                allow_forget=work['allow_forget'] is True)


def _allowed(op, visible):
    if op['op'] in outbox.ACTIONS or op['op'] == 'skip_tracking':
        return 'group' not in op
    if op.get('op') not in _ACTIONS:
        return False
    targets = [op[k] for k in ('id', 'target_id') if k in op]
    members = op.get('member_ids', [])
    return isinstance(members, list) and all(
        isinstance(i, str) and (visible is None or i in visible) for i in targets + members)


def _target(op, rows):
    if op['op'] == 'record':
        # The cited text is repairable; the authorized log and row are not.
        return _digest([op.get(k) for k in ('op', 'commitment_id', 'version', 'entry_id')])
    if op['op'] in outbox.ACTIONS or op['op'] == 'skip_tracking':
        return _digest([op.get(k) for k in ('op', 'commitment_id', 'entry_id', 'evidence', 'quote')])
    if op['op'] != 'add':
        return _digest([op.get(k) for k in ('op', 'id', 'target_id', 'member_ids')])

    # ADD has no fact ID yet. Bind a repair to the proposal and absolute
    # evidence intervals. Never supply inferred references to operations.apply.
    refs, quotes = op.get('evidence'), op.get('quotes', {})
    if not isinstance(refs, list) or not refs or not isinstance(quotes, dict):
        return None
    anchors = []
    for index, ref in enumerate(refs):
        if not isinstance(ref, str):
            return None
        text = rows.get(ref, {}).get('content')
        quote = quotes.get(ref, text) if index else op.get('quote', text)
        if not isinstance(quote, str) or not quote:
            return None
        # A mistyped reference can only be repaired if the original quote
        # unambiguously identifies one position on this frozen page.
        candidates = [rows[ref]] if ref in rows else rows.values()
        matches = set()
        for row in candidates:
            text = row['content']
            start = op['quote_start'] if not index and 'quote_start' in op else text.find(quote)
            if type(start) is not int or start < 0 or not text.startswith(quote, start):
                continue
            if (index or 'quote_start' not in op) and text.find(quote, start + 1) >= 0:
                return None
            try:
                matches.add(astuple(Anchor.at(row, start, start + len(quote))))
            except ValueError:
                return None
        if len(matches) != 1:
            return None
        anchors.append(matches.pop())
    return _digest(['add', op.get('subject', 'user'), op.get('kind', 'stable'),
                    op.get('content'), op.get('event_date'), op.get('event_status'),
                    op.get('occurred_from'), op.get('occurred_to'), anchors])


def _date_source(op, rows):
    # Date and wording can change on reassessment, never the cited spans.
    return _target(dict(op, content=None, event_date=None), rows)


def _reviewable(issue):
    # Only these proposals support explicit reassessment by a cited keep.
    return not issue.get('grouped') and (
        issue.get('op'), issue.get('status'), issue.get('reason')) in {
        ('keep', 'invalid', 'missing_target_or_revision'),
        ('archive', 'blocked', 'ineligible_review'),
        ('merge', 'blocked', 'ineligible_review'),
        ('consolidate', 'blocked', 'ineligible_review'),
    }


def _can_set_aside(issues, *, final_auto_decision=False):
    # Older checkpoints mark both invalid evidence and denied targets as
    # outside_scope. Only the former can be parked after the last decision.
    return bool(issues) and all(
        not r.get('grouped') and r.get('status') in ('invalid', 'blocked')
        and (not r.get('outside_scope') or (final_auto_decision and r['status'] == 'invalid'))
        and r.get('op') not in ('check_mandate', 'skip_tracking')
        and (r.get('op') not in outbox.ACTIONS or r.get('unsubmitted'))
        for r in issues)


def detachable(state):
    """Only an evaluated page with durable receipts can leave the main queue."""
    final = state.get('more') is False and not state.get('reads') and not state.get('remaining')
    return (bool(state.get('results')) and not state.get('has_mandates')
            and not state.get('specializing') and not state.get('manual_only')
            and _can_set_aside(state.get('unresolved'), final_auto_decision=final))


def _park_rejections(state):
    review = {r['operation_id']: r for r in state.get('review', [])}
    review.update((r['operation_id'], r) for r in state['unresolved'])
    state.update(review=list(review.values()), unresolved=[])


def can_defer(job, state):
    # Only a further stall after a manual pass. Never dismiss a delivery,
    # a missing mandate disposition, an atomic group or an authorization error.
    return bool(job['status'] == 'paused_no_progress' and job['pending'] is None
                and state.get('manual_only') and not state.get('has_mandates') and not state.get('specializing')
                and state.get('no_progress_count', 0) >= _STALL_LIMIT
                and (state.get('remaining') or state.get('reads') or state.get('more') is True)
                and (not state.get('unresolved') or _can_set_aside(state['unresolved'])))


def _apply(db, work, state, batch, allow_forget, deliveries, manager):
    from . import operations
    results = {r['operation_id']: r for r in state['results']}
    issues = {r['operation_id']: r for r in state['unresolved'] if r['op'] != 'check_mandate'}
    tasks = {t['id']: t['version'] for t in work['mandates']}
    # Page replay protection is independent of order. The operation layer also
    # deduplicates business events across pages via absolute evidence anchors.
    # Check every occurrence, including replays. None means standalone and
    # must never turn unrelated standalone operations into one group.
    # A manual, cited no-change decision withdraws only the named rejected
    # proposal. It cannot edit the old targets or acknowledge review coverage.
    recheck = set(batch.get('recheck', ()))
    repairs = []
    memberships = {}
    fresh = {}
    for op in batch['operations']:
        fixed = op.get('resolves')
        if (fixed in recheck and fixed in issues and _reviewable(issues[fixed])
                and op["op"] == "keep" and "id" in op
                and set(op) == {"op", "id", "expected_revision", "reason", "resolves"}
                and isinstance(op["reason"], str) and op["reason"].strip()
                and op["id"] == issues[fixed].get("id")
                and batch["visible"] is not None and op["id"] in batch["visible"]):
            from .store import load_fact
            from .visibility import revision
            target = load_fact(db, op["id"])
            if target and target.is_active() and revision(target) == op["expected_revision"]:
                oid = _digest([work["key"], "recheck", fixed, op["id"], op["expected_revision"]])
                results[oid] = dict(operation_id=oid, op="keep", id=op["id"], status="unchanged",
                                    reason="reassessed", resolves=fixed, revision=op["expected_revision"])
                del issues[fixed]
            continue
        if (fixed in recheck and op['op'] == 'keep' and 'id' not in op
                and 'group' not in op and 'protect' not in op):
            if fixed in issues and _reviewable(issues[fixed]):
                from .operations import review_citation
                try:
                    citation = review_citation(op, work['rows'])
                except ValueError:
                    continue  # Keep the original diagnostic and obligation.
                oid = _digest([work['key'], 'recheck', fixed, citation])
                results[oid] = dict(operation_id=oid, op='keep', id='', status='unchanged',
                                    reason='reassessed', resolves=fixed, citation=citation)
                del issues[fixed]
            continue
        payload = {k: v for k, v in op.items() if k not in ('resolves', 'group', 'reason')}
        oid = _digest([work['key'], payload])
        memberships.setdefault(oid, set()).add(op.get('group'))
        if (fixed in issues and op['op'] in _ACTIONS
                and (oid not in results or (op['op'] == 'add' and 'group' not in op))):
            repairs.append((oid, op, fixed))
        if oid not in results:
            fresh.setdefault(oid, op)
    conflicts = {oid for oid, names in memberships.items() if len(names) > 1}
    dispositions = {}
    for row in results.values():
        if row['op'] in ('record', 'skip_tracking'):
            dispositions.setdefault(row['id'], set()).add(row['op'])
    for op in fresh.values():
        if op['op'] in ('record', 'skip_tracking') and isinstance(op.get('commitment_id'), str):
            dispositions.setdefault(op['commitment_id'], set()).add(op['op'])
    conflicts.update(oid for oid, op in fresh.items() if op['op'] in ('record', 'skip_tracking')
                     and isinstance(op.get('commitment_id'), str)
                     and len(dispositions[op['commitment_id']]) > 1)
    conflicting_groups = {name for oid in conflicts for name in memberships[oid] if name is not None}
    denied = {k for k, op in fresh.items() if not _allowed(op, batch['visible'])}
    denied_groups = {fresh[k]['group'] for k in denied if fresh[k].get('group')}
    accepted = {}
    intents = {}
    applied = polished = 0
    # Records this page already wrote in an earlier round.
    written = {r['id'] for r in state['results'] if r['status'] == 'applied' and r.get('id')}
    for oid, op in fresh.items():
        conflict = oid in conflicts or op.get('group') in conflicting_groups
        if conflict or oid in denied or op.get('group') in denied_groups:
            issues[oid] = dict(operation_id=oid, target=_target(op, work['rows']),
                               op=op['op'], id=op.get('id'), status='blocked', outside_scope=True,
                               reason='group_conflict' if conflict else 'outside_scope')
        elif op['op'] == 'skip_tracking':
            task = op.get('commitment_id')
            if (set(op) - {'op', 'commitment_id', 'version', 'reason', 'resolves'}
                    or not isinstance(task, str) or type(op.get('version')) is not int
                    or tasks.get(task) != op['version']
                    or op.get('reason') not in ('unrelated', 'insufficient_evidence')):
                issues[oid] = dict(operation_id=oid, target=_target(op, work['rows']),
                                   op=op['op'], status='blocked', reason='invalid_skip')
            else:
                results[oid] = dict(operation_id=oid, op=op['op'], id=task, version=op['version'],
                                    status='skipped', reason=op['reason'])
                issues.pop(oid, None)
                applied += 1
        elif op['op'] in outbox.ACTIONS:
            try:
                intent = outbox.prepare(op, work, batch.get('entry_targets'))
            except ValueError as error:
                # No reservation or file operation exists for this proposal.
                issues[oid] = dict(operation_id=oid, target=_target(op, work["rows"]),
                                   op=op["op"], id=op.get("commitment_id"), status="invalid",
                                   reason=str(error), unsubmitted=True)
                continue
            try:
                prior = outbox.previous(db, intent)
                if prior is None:
                    outbox.check_statement(manager, work, intent)
            except ValueError:
                issues[oid] = dict(operation_id=oid, target=_target(op, work['rows']),
                                   op=op['op'], status='blocked', reason='invalid_entry')
            else:
                if prior is None:
                    intents[oid] = intent
                    deliveries[oid] = op
                else:
                    results[oid] = dict(prior, operation_id=oid)
                    issues.pop(oid, None)
        else:
            accepted[oid] = {k: v for k, v in op.items() if k != 'resolves'}

    for oid in outbox.conflicts(intents):
        op = deliveries.pop(oid)
        issues[oid] = dict(operation_id=oid, target=_target(op, work['rows']),
                           op=op['op'], status='blocked', reason='ambiguous_entry')

    receipts = operations.apply(db, list(accepted.values()), work['rows'], job_id=work['key'],
                                allow_forget=allow_forget is True and batch.get('allow_forget') is True)
    for oid, receipt in zip(accepted, receipts, strict=True):
        row = dict(receipt, operation_id=oid)
        if row['status'] in ('invalid', 'blocked'):
            issues[oid] = dict(row, target=_target(fresh[oid], work["rows"]))
            evidence = fresh[oid].get("evidence", [])
            if not isinstance(evidence, list) or any(not isinstance(r, str) or r not in work["rows"] for r in evidence):
                issues[oid]["outside_scope"] = True
            if fresh[oid].get('group'):
                issues[oid]['grouped'] = True
            elif row['op'] == 'add' and row['reason'] == 'unverified_date':
                issues[oid]['date_source'] = _date_source(fresh[oid], work['rows'])
        elif row['status'] in ('applied', 'unchanged'):
            applied += int(row['status'] == 'applied')
            # Rewording what the page has just recorded is saved, but buys no further requests.
            polished += int(row['status'] == 'applied' and row['op'] in ('update', 'reinforce', 'merge')
                            and row['id'] in written and not fresh[oid].get('resolves'))
            results[oid] = row
            issues.pop(oid, None)
            if (batch.get('date_retry') and row['op'] == 'add'
                    and not fresh[oid].get('event_date') and 'group' not in fresh[oid]):
                source = _date_source(fresh[oid], work['rows'])
                matches = [k for k in batch['date_retry'] if source
                           and issues.get(k, {}).get('date_source') == source]
                if len(matches) == 1:
                    del issues[matches[0]]
        else:
            raise ValueError('Unknown operation status')

    # One verified operation may be cited by multiple corrections, including
    # a later replay. Its receipt is reusable, its business effect is not.
    for oid, op, fixed in repairs:
        if (oid in results and fixed in issues and oid not in conflicts
                and op.get('group') not in (conflicting_groups | denied_groups)
                and (oid in fresh or not issues[fixed].get('grouped'))
                and _allowed(op, batch['visible'])
                and issues[fixed].get('target')
                and issues[fixed]['target'] == _target(op, work['rows'])):
            del issues[fixed]

    # Queued entries cannot ack until their individual receipts are verified.
    covered = {r['id'] for r in results.values() if r['op'] in ('record', 'skip_tracking')}
    covered.update(op['commitment_id'] for op in deliveries.values() if op['op'] == 'record')
    covered.update(r["id"] for r in issues.values() if r.get("unsubmitted")
                   and r["op"] == "record" and isinstance(r["id"], str))
    for task, version in tasks.items():
        if task not in covered:
            oid = _digest([work['key'], 'check_mandate', task, version])
            issues[oid] = dict(operation_id=oid, op='check_mandate', id=task, version=version,
                               status='pending', reason='missing_disposition')

    # Only a previously unseen, existing next page buys a read step. Never
    # count it as a business change, or let arbitrary queries reset stalls.
    pages = set(state.get('visited_pages', ()))
    new_pages = set(batch.get('next_pages', ())) - pages
    updated = dict(results=list(results.values()), unresolved=list(issues.values()),
                   **{k: state[k] for k in ('manual_only', 'has_mandates', 'review', 'retry', 'portrait_attempt', 'cognition_results') if k in state},
                   cognition=sorted(set(state.get('cognition', [])) | set(batch.get('cognition', []))),
                   visited_pages=sorted(pages | new_pages),
                   reads=batch['reads'], remaining=batch['remaining'],
                   progress_count=state.get('progress_count', 0) + applied, no_progress_count=0)
    if applied == polished and not deliveries and not new_pages and (
            batch['more'] or issues or updated['reads'] or updated['remaining']):
        updated['no_progress_count'] = state.get('no_progress_count', 0) + 1
        repeated = any(r['operation_id'] in fresh and r['operation_id'] in issues
                       for r in state['unresolved'])
        if repeated or updated['no_progress_count'] >= _STALL_LIMIT:
            return updated, 'paused_no_progress'
    return updated, 'delivering' if deliveries else 'running'


class _Revoked(Exception):
    pass


class _StalePage(Exception):
    pass


async def run(m, work, *, decide, read, validate, allow_forget=False, max_requests=1,
              automatic=False, commitments=None, specialize=None, defer_revision=None):
    """Resume a frozen page. requests counts decide calls in this invocation."""
    store, version = m.facts, m.engine_version
    key = work['key']
    if not isinstance(key, str) or not key or type(max_requests) is not int or max_requests < 0:
        raise ValueError('Invalid page or request limit')

    def fingerprint():
        return _digest([version.token(), work['key'], work['rows'], work['mandates']])

    binding = fingerprint()
    # Read permissions may change without changing the page. Bind them to the
    # uncommitted decision only, so a refresh retains the page's receipts.
    authorization = deepcopy(work.get('authorization'))
    mandates = deepcopy(work['mandates'])
    owner = uuid4().hex
    requests = 0
    corrected = redrafted = False
    changed_ids = set()
    state = dict(results=[], unresolved=[], reads=[], remaining=[], progress_count=0, no_progress_count=0)
    claimed = False
    outcome, detail = 'interrupted', 'task_cancelled'

    def report(status, reason=''):
        nonlocal outcome, detail
        if status == 'paused_budget' and reason == 'request_limit' and state.get('manual_only'):
            reason = 'manual_limit'
        outcome, detail = status, reason or status
        return dict(state, status=status, reason=detail, requests=requests,
                    changed_this_run=sorted(changed_ids),
                    **({"last_error": "invalid_decision"} if corrected else {}))

    def verify(db):
        if (version.engine != 'v3' or version != m.engine_version or store is not m.facts
                or getattr(store, 'version', version) != version):
            raise StaleEngine()
        now = time()
        if not db.execute('UPDATE runner_lease SET expires=? WHERE owner=? AND expires>?',
                          (now + _LEASE_SECONDS, owner, now)).rowcount:
            raise StaleEngine()
        if (not validate() or work.get('authorization') != authorization
                or ('authorization' in work and not isinstance(work['authorization'], dict))
                or work['mandates'] != mandates):
            raise _Revoked()
        if binding != fingerprint():
            raise StaleEngine()

    def finish(db, checkpoint):
        from . import scheduler
        if not work.get('retry') and scheduler.ack(db, work) is False:
            raise _StalePage()
        verify(db)
        status, reason = ('partial', 'items_for_review') if checkpoint.get('review') else ('completed', 'completed')
        if checkpoint.get('deferred'):
            status, reason = 'partial', 'work_deferred'
        if status == "partial" and "window" in work:
            checkpoint["retry"] = dict(window=work["window"], day=work.get("day"),
                mandates=[m["id"] for m in mandates], previous=work.get("_previous", []),
                tracking_enabled=work.get("tracking_enabled", False),
                tracking_since=work.get("tracking_since", 0),
                refs=[{k:v for k,v in row.items() if k != "content"} for row in work["rows"].values()])
        else:
            checkpoint.pop("retry", None)
        db.execute("""UPDATE runner_jobs SET checkpoint=?,status=?,reason=?,pending=NULL,
                      finished_at=? WHERE page=?""", (_json(checkpoint), status, reason, time(), key))
        return status, reason

    def admit_send():
        """Run on the original host loop, after queueing and just before egress."""
        try:
            with store.transaction() as db:
                verify(db)
            return True
        except (_Revoked, StaleEngine):
            return False

    async def paused_page(reason):
        # Portrait work uses the authorized page independently of the fact decisions.
        nonlocal requests
        if (specialize and pending is None and requests < max_requests
                and "portrait" in state.get("cognition", ()) and not state.get("portrait_attempt")):
            with store.transaction() as db:
                verify(db)
                state["portrait_attempt"] = "started"
                db.execute("UPDATE runner_jobs SET checkpoint=? WHERE page=?", (_json(state), key))
            result = await specialize(dict(work, requests_left=max_requests-requests,
                                           _admit_send=admit_send), ["portrait"])
            requests += result.get("requests", 0)
            with store.transaction() as db:
                verify(db)
                state["portrait_attempt"] = result["status"]
                if result["status"] == "completed":
                    state["cognition_results"] = {"portrait": result.get("results", {}).get("portrait", "unchanged")}
                db.execute("UPDATE runner_jobs SET checkpoint=? WHERE page=?", (_json(state), key))
        if automatic and pending is None and not mandates and detachable(state):
            with store.transaction() as db:
                verify(db)
                _park_rejections(state)
                if state.get("portrait_attempt") == "completed":
                    state["cognition"].remove("portrait")
                if state.get("reads") or state.get("remaining") or state.get("more") or state.get("cognition"):
                    state["deferred"] = {k:state.get(k) for k in ("reads","remaining","more","cognition")}
                return report(*finish(db, state))
        return report("paused_no_progress", reason)

    def admit_delivery(intent):
        with store.transaction() as db:
            verify(db)
            prior = outbox.previous(db, intent)
            if prior is None:
                outbox.reserve(db, intent)
            return prior

    try:
        with store.transaction() as db:
            init(db)
            now = time()
            if not claim_lease(db, owner, now):
                return report('busy')
            claimed = True
            db.execute("INSERT OR IGNORE INTO runner_jobs(page,binding,status,checkpoint,started_at) "
                       "VALUES(?,?,'new',?,?)", (key, binding, _json(state), now))
            job = db.execute('SELECT * FROM runner_jobs WHERE page=?', (key,)).fetchone()
            if job['binding'] != binding:
                return report('conflict', 'stale_page')
            if job['status'] == 'cancelled':
                return report('cancelled', 'revoked')
        with store.transaction() as db:
            verify(db)
            state = json.loads(job['checkpoint'])
            if work.get("retry") and job["status"] == "partial" and state.get("retry"):
                state.update(state.pop("deferred", {}))
                state.update(unresolved=state.pop("review", []), no_progress_count=0, manual_only=True)
                db.execute("UPDATE runner_jobs SET status='running',checkpoint=? WHERE page=?", (_json(state), key))
            elif job['status'] in ('completed', 'partial'):
                return report(job['status'], job['reason'])
            if defer_revision is not None:
                from .management import digest
                if (automatic or not can_defer(job, state) or mandates
                        or defer_revision != digest(version.token(), dict(job))):
                    # A stale owner action must not replace the live job status.
                    outcome = None
                    return dict(status='conflict', reason='stale_revision', requests=0)
                # Explicit owner disposition is local, even with no request
                # budget. Keep all outstanding work on the partial receipt.
                _park_rejections(state)
                state['deferred'] = {k: state.get(k, []) for k in ('reads', 'remaining', 'cognition')}
                state['deferred']['more'] = state.get('more')
                state.update(reads=[], remaining=[], cognition=[], more=False)
                return report(*finish(db, state))
            if automatic and state.get('manual_only'):
                return report(job['status'], job['reason'])
            # Another entry point may have sealed this page before the last
            # worker failed. Only the lease holder knows the final outcome.
            if automatic and (job["reason"] == "invalid_decision" or job['status'] in ('failed', 'interrupted')):
                return report(job['status'], job['reason'])
            if automatic and job['status'] == 'paused_budget' and job['reason'] != 'request_limit':
                return report(job['status'], job['reason'])
            if automatic and job['status'] == 'conflict' and job['reason'] == 'scope_changed':
                return report(job['status'], job['reason'])
            if job['status'] == 'interrupted' and job['reason'] in ('timeout', 'unknown_outcome'):
                return report('interrupted', job['reason'])
            if job['status'] == 'paused_no_progress' and max_requests == 0:
                return report('paused_no_progress', job['reason'])
            pending = job['pending']
            if pending is not None:
                batch = json.loads(pending)
                if 'authorization' not in batch or batch['authorization'] != authorization:
                    # Never replay an unbound/obsolete decision, even if the
                    # caller has no budget to re-read and decide right now.
                    db.execute("""UPDATE runner_jobs SET pending=NULL,reason='scope_changed'
                                  WHERE page=?""", (key,))
                    pending = None
            if pending is None and job['reason'] == 'awaiting_decision':
                # The previous owner vanished between admission and a durable
                # decision. Let the host reconcile the attempt before retrying.
                return report('interrupted', 'unknown_outcome')
            manual_review = (not automatic and job['status'] in (
                'paused_no_progress', 'failed', 'paused_budget'))
            issues = state['unresolved']
            if manual_review and job['status'] == 'paused_no_progress':
                # Resuming a stall grants this invocation only, even when
                # the sole outstanding instruction is "continue".
                state['manual_only'] = True
                state['has_mandates'] = bool(mandates)
                if (job['pending'] is None and not state.get('specializing') and state.get('results')
                        and _can_set_aside(issues) and not any(map(_reviewable, issues))
                        and all(any(r['op'] in ('record', 'skip_tracking') and r['id'] == task['id']
                                    for r in state['results']) for task in mandates)):
                    _park_rejections(state)
                    # Missing on legacy pages means unknown. Require a fresh
                    # decision before advancing, never infer completion.
                    if state.get('more') is False and not state['reads'] and not state['remaining']:
                        if not state.get('cognition'):
                            return report(*finish(db, state))
                        state['specializing'] = True
                db.execute("UPDATE runner_jobs SET checkpoint=? WHERE page=?", (_json(state), key))
            # An old rejected ADD was keyed by its proposed date and text. A new
            # undated proposal cannot match that key. On explicit resume only,
            # re-evaluate the same frozen sources if no write ever succeeded.
            date_retry = []
            if (not automatic and pending is None and max_requests
                    and job['status'] in ('paused_no_progress', 'failed')
                    and not state['progress_count'] and not state.get('cognition')
                    and all(r.get('op') == 'keep' and r.get('status') == 'unchanged'
                            for r in state['results'])
                    and issues and all(r.get('op') == 'add' and r.get('status') == 'invalid'
                                       and r.get('reason') == 'unverified_date' for r in issues)):
                date_retry = [r['operation_id'] for r in issues if r.get('date_source')]

        if automatic and job["status"] == "paused_no_progress":
            return await paused_page(job["reason"])
        while True:
            if state.get('specializing') and pending is None:
                if requests >= max_requests:
                    return report('paused_budget', 'request_limit')
                if not specialize:
                    return report('failed', 'specialist_unavailable')
                with store.transaction() as db:
                    verify(db)
                result = await specialize(dict(work, requests_left=max_requests-requests,
                                               _admit_send=admit_send), state['cognition'])
                requests += result.get('requests', 0)
                if result['status'] != 'completed':
                    if (result.get('reason') == 'invalid_cognition' and not redrafted
                            and requests < max_requests):
                        # The model answered, but the draft broke a rule. A fresh one often passes.
                        redrafted = True
                        continue
                    return report(result['status'], result.get('reason') or 'specialist_pending')
                # Store disposition codes only. Generated drafts have separate source grants.
                state.update(specializing=False, cognition_completed=list(state['cognition']))
                state['cognition_results'] = {k:v for k,v in result.get('results',{}).items()
                    if k in ('portrait','evolution','anchor') and v in ('applied','unchanged','disabled')}
                with store.transaction() as db:
                    verify(db)
                    return report(*finish(db, state))
            if pending is None:
                if requests >= max_requests:
                    return report('paused_budget', 'request_limit')
                from .queries import StaleTimelineCursor
                reads = []
                for query in state["reads"]:
                    try:
                        reads.append(read(deepcopy(query)))
                    except StaleTimelineCursor:
                        # Let the same decision inspect current sources. Never
                        # repeat a committed operation or supply a stale page.
                        reads.append(dict(error="stale_cursor", query=query["query"], items=[], visible_ids=[]))
                if not all(isinstance(item, dict) for item in reads):
                    raise ValueError('Invalid read result')
                context = dict(deepcopy(state), reads=reads)
                recheck = [r['operation_id'] for r in state['unresolved']
                           if manual_review and _reviewable(r)]
                if recheck:
                    context['recheck'] = list(recheck)
                page = dict(deepcopy(work), allow_forget=allow_forget,
                            requests_left=max_requests - requests)
                with store.transaction() as db:
                    verify(db)
                    db.execute("""UPDATE runner_jobs SET status='running',reason='awaiting_decision'
                                  WHERE page=?""", (key,))
                requests += 1
                try:
                    page['_admit_send'] = admit_send
                    reply = await decide(page, context)
                except (TypeError, ValueError):
                    if state.get("more") and state["unresolved"]:
                        return report("paused_no_progress", "invalid_decision")
                    return report('failed', 'invalid_decision')
                try:
                    pending = _json(dict(_decision(reply, page, reads), recheck=recheck,
                                         date_retry=date_retry, authorization=authorization))
                except (TypeError, ValueError):
                    if state.get("more") and state["unresolved"]:
                        return report("paused_no_progress", "invalid_decision")
                    # Only a returned decision failed local validation. Never
                    # retry a transport exception or borrow from the next tick.
                    if automatic and not corrected and requests < max_requests:
                        corrected = True
                        state['last_error'] = 'invalid_decision'
                        continue
                    return report('failed', 'invalid_decision')
                # Preserve a decision before attempting any business writes.
                with store.transaction() as db:
                    verify(db)
                    db.execute("UPDATE runner_jobs SET pending=?,template_id=?,reason='pending' WHERE page=?",
                               (pending, page.get("template_version"), key))
            batch = json.loads(pending)
            deliveries = batch.get('deliveries', {})
            if deliveries:
                if commitments is None:
                    return report('failed', 'commitments_unavailable')
                oid, op = next(iter(deliveries.items()))
                with store.transaction() as db:
                    verify(db)
                try:
                    intent = outbox.prepare(op, work, batch.get('entry_targets'))
                    outbox.check_statement(m, work, intent)
                    receipt, fresh = outbox.deliver(commitments, version, work, intent, admit_delivery)
                except PausedSource:
                    # This source belongs to the ordinary conversation and may
                    # still be eligible for other logs in this same batch.
                    receipt = dict(op='skip_tracking', status='skipped', reason='paused',
                                   id=intent['commitment_id'], version=intent['version'])
                    fresh = False
                except PermissionError:
                    raise _Revoked() from None
                except outbox.StaleEntry:
                    # Explicit conflict before submission. Do not drop any
                    # other commitments, or retry a potentially delivered write.
                    with store.transaction() as db:
                        verify(db)
                        outbox.release_stale(db, intent)
                        del deliveries[oid]
                        pending = _json(dict(batch, more=True)) if deliveries else None
                        db.execute("""UPDATE runner_jobs SET pending=?,status='failed',
                                   reason='stale_entry' WHERE page=?""", (pending, key))
                    return report('failed', 'stale_entry')
                except (OSError, ValueError):
                    return report('failed', 'entry_unverified')
            with store.transaction() as db:
                verify(db)
                if not deliveries:
                    updated, status = _apply(db, work, state, batch, allow_forget, deliveries, m)
                else:
                    if fresh:
                        outbox.confirm(db, intent, receipt)
                    elif receipt['op'] == 'skip_tracking':
                        outbox.release_stale(db, intent)
                    del deliveries[oid]
                    updated = deepcopy(state)
                    updated['results'].append(dict(receipt, operation_id=oid))
                    updated['progress_count'] += int(fresh)
                    updated['unresolved'] = [
                        issue for issue in state['unresolved']
                        if not (issue['operation_id'] in (oid, op.get('resolves'))
                                and issue.get('target') == _target(op, work['rows']))]
                    status = 'delivering' if deliveries else 'running'
                updated['more'] = batch['more']
                if ((status == 'paused_no_progress' or work.get("retry") and updated['no_progress_count'])
                        and not batch['more'] and updated.get('results')
                        and not updated['reads'] and not updated['remaining']
                        and not deliveries
                        and (automatic or not any(_reviewable(r) for r in updated['unresolved']))
                        and _can_set_aside(updated['unresolved'], final_auto_decision=automatic)):
                    _park_rejections(updated)
                if not (deliveries or batch['more'] or updated['unresolved']
                        or updated['reads'] or updated['remaining']):
                    if updated.get('cognition'):
                        updated['specializing'] = True
                        status = 'running'
                    else:
                        status = 'completed'
                pending = _json(dict(deliveries=deliveries, more=batch['more'],
                                     entry_targets=batch.get('entry_targets'),
                                     authorization=authorization)) if deliveries else None
                reason = status
                if status == 'running' and requests >= max_requests:
                    status, reason = 'paused_budget', 'manual_limit' if updated.get('manual_only') else 'request_limit'
                elif status == 'paused_no_progress':
                    issues = updated['unresolved']
                    reason = issues[0]['reason'] if issues else 'no_progress'
                if status == 'completed':
                    status, reason = finish(db, updated)
                else:
                    verify(db)
                    db.execute('UPDATE runner_jobs SET checkpoint=?,status=?,reason=?,pending=? WHERE page=?',
                               (_json(updated), status, reason, pending, key))
            earlier = {r["operation_id"] for r in state["results"]}
            for r in updated["results"]:
                if r["status"] == "applied" and r["operation_id"] not in earlier:
                    changed_ids.update(r.get("changed_ids", ()))
            state = updated
            if status == "paused_no_progress":
                return await paused_page(reason)
            if status not in ('running', 'delivering'):
                return report(status, reason)
    except _Revoked:
        # Archive only this key. No ack: prepare() can filter revoked mandates
        # and reissue the surviving subset without skipping the window.
        if mandates or authorization is not None or 'authorization' in work:
            return report('conflict', 'scope_changed')
        return report('cancelled', 'revoked')
    except _StalePage:
        return report('conflict', 'stale_page')
    except StaleEngine:
        return report('conflict', 'stale_engine')
    except BudgetDenied as exc:
        # Nothing went on the wire when the ledger rejected a daily call.
        # Recheck admission on the next tick so replenished limits can resume.
        if str(exc) == 'daily request limit':
            return report('paused_budget', 'request_limit')
        return report('paused_budget', 'transport_budget')
    except PermissionError:
        return report('conflict', 'scope_changed')
    except TimeoutError:
        return report('interrupted', 'timeout')
    except SendError as error:
        code = str(error)
        if code == 'timeout':
            return report('interrupted', 'timeout')
        return report('failed', error.public_reason())
    except asyncio.CancelledError:
        raise
    except Exception:
        return report('failed', 'step_failed')
    finally:
        if claimed:
            try:
                with store.transaction() as db:
                    released = db.execute('DELETE FROM runner_lease WHERE owner=?', (owner,))
                    if released.rowcount and outcome not in (None, 'completed', 'partial'):
                        db.execute("""UPDATE runner_jobs SET status=?,reason=?,
                                      pending=CASE WHEN ? THEN NULL ELSE pending END
                                      WHERE page=? AND binding=? AND status NOT IN ('completed','partial','cancelled')""",
                                   (outcome, detail, outcome == 'cancelled' or detail == 'scope_changed',
                                    key, binding))
            except StaleEngine:
                pass
