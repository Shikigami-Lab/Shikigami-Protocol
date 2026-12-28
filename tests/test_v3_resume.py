"""Offline runner tests. Deliberately non-idempotent writes expose replays."""
import asyncio
from contextlib import closing, contextmanager
from dataclasses import replace
from itertools import permutations
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.memory import v3
from src.memory.engine import EngineVersion
from src.memory.extraction_batches import message_hash
from src.memory.v3 import runner
from src.memory.v3.budget import BudgetDenied
from src.memory.v3.transport import SendError


class Store:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=0)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            yield db


def apply(db, operations, rows, *, allow_forget, job_id=None):
    receipts = []
    for op in operations:
        target = op.get('id', op.get('content'))
        status = 'applied'
        if not all(ref in rows for ref in op['evidence']):
            status = 'invalid'
        elif op['op'] == 'forget' and not allow_forget:
            status = 'blocked'
        elif op['op'] == 'update' and op['expected_revision'] != 'current':
            status = 'invalid'
        else:
            db.execute('INSERT INTO effects VALUES(?)', (target,))
        receipts.append(dict(op=op['op'], id=target, status=status, reason=status))
    return receipts


def ack(db, work):
    db.execute('INSERT INTO effects VALUES(?)', ('ack:' + work['key'],))


A = dict(op='add', evidence=['r'], quote='red', content='red')
B = dict(op='add', evidence=['r'], quote='blue', content='blue')
QUERY = dict(name='topic_read', query='tiles')


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'memory.sqlite3')
        self.m = SimpleNamespace(facts=self.store, engine_version=EngineVersion(
            'synthetic', 'a' * 32, 'v3', 'b' * 32, 1))
        self.ops = SimpleNamespace(apply=apply)
        self.scheduler = SimpleNamespace(ack=ack)
        for name in ('operations', 'scheduler'):
            stub = self.ops if name == 'operations' else self.scheduler
            self.enterContext(patch.object(v3, name, stub, create=True))
        with self.store.transaction() as db:
            db.execute('CREATE TABLE effects(value TEXT)')
            runner.init(db)
        content = 'red blue'
        row = dict(source='single', id=1, timestamp=100., role='user', reference='r',
                   content=content, content_hash=message_hash(content))
        self.work = dict(key='page', rows={'r': row}, mandates=[])
        self.read = Mock(return_value={'matches': ['tile']})
        self.valid = True

    def effects(self):
        with self.store.transaction() as db:
            return [r[0] for r in db.execute('SELECT value FROM effects ORDER BY rowid')]

    async def execute(self, decide, limit=1, **options):
        return await runner.run(self.m, self.work, decide=decide, read=self.read,
                                validate=lambda: self.valid, max_requests=limit, **options)

    async def test_manual_recheck_preserves_writes_and_requires_each_citation(self):
        self.work['rows']['r']['timestamp'] = 1700000000.0
        bad = [dict(op='keep', id=str(i)) for i in range(3)] + [
            dict(op='merge', id='x', target_id='y')]
        def review(db, ops, rows, **kwargs):
            receipts = []
            for op in ops:
                if op in bad:
                    merge = op['op'] == 'merge'
                    receipts.append(dict(op=op['op'], id=op['id'],
                        status='blocked' if merge else 'invalid',
                        reason='ineligible_review' if merge else 'missing_target_or_revision'))
                else:
                    receipts.extend(apply(db, [op], rows, **kwargs))
            return receipts
        self.ops.apply = review
        stalled = await self.execute(AsyncMock(return_value={'operations': [A, *bad]}), 5)
        self.assertEqual((stalled['status'], stalled['requests']), ('paused_no_progress', 2))
        ids = [r['operation_id'] for r in stalled['unresolved']]
        self.assertEqual(len(ids), 4)
        empty = AsyncMock(return_value={'operations': []})
        for options in ({'limit': 0}, {}, {'automatic': True}):
            result = await self.execute(empty, **options)
            self.assertEqual(result['unresolved'], stalled['unresolved'])
        self.assertEqual(empty.await_count, 1)
        keep = dict(op='keep', evidence=['r'], quote='blue', reason='retain separate records')
        for attempt in (dict(op='keep'), dict(keep, quote='absent')):
            result = await self.execute(AsyncMock(return_value={
                'operations': [dict(attempt, resolves=ids[0])]}))
            self.assertIn(ids[0], [r['operation_id'] for r in result['unresolved']])
        async def reassess(page, context):
            self.assertEqual(context['recheck'], ids)
            self.assertEqual(context['results'][0], stalled['results'][0])
            return {'operations': [A, *[dict(keep, resolves=k) for k in ids]]}
        done = await self.execute(reassess)
        self.assertEqual((done['status'], done['requests']), ('completed', 1))
        self.assertEqual(self.effects(), ['red', 'ack:page'])
        self.assertEqual((await self.execute(empty))['requests'], 0)

    async def test_manual_recheck_pending_replay_after_ack_failure(self):
        self.work['rows']['r']['timestamp'] = 1700000000.
        def reject(*args, **kwargs):
            return [dict(op='keep', status='invalid', reason='missing_target_or_revision', id='')]
        with patch.object(self.ops, 'apply', side_effect=reject):
            paused = await self.execute(AsyncMock(return_value={'operations': [
                dict(op='keep', id='')]}), 2)
        issue, = paused['unresolved']
        response = dict(op='keep', reason='retain', resolves=issue['operation_id'],
                        evidence=['r'], quote='red')
        decide = AsyncMock(return_value={'operations': [response]})
        with patch.object(self.scheduler, 'ack', side_effect=RuntimeError()):
            failed = await self.execute(decide)
        self.assertEqual(failed['status'], 'failed')
        self.assertEqual(self.effects(), [])
        done = await self.execute(decide, 0)
        self.assertEqual((done['status'], decide.await_count), ('completed', 1))
        self.assertEqual(done['results'][0]['resolves'], issue['operation_id'])
        self.assertEqual(self.effects(), ['ack:page'])

    async def test_matching_replayed_repair_does_not_write_twice(self):
        bad = dict(A, evidence=['missing'])
        paused = await self.execute(AsyncMock(return_value={'operations': [bad, A]}), 2)
        issue, = paused['unresolved']
        repair = dict(A, resolves=issue['operation_id'])
        done = await self.execute(AsyncMock(return_value={'operations': [repair]}))
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(self.effects(), ['red', 'ack:page'])

    async def test_manual_retry_reassesses_rejected_dates_without_replaying_writes(self):
        def reject(*args, **kw):
            return [dict(op='add',status='invalid',reason='unverified_date',id=None)]

        with patch.object(self.ops, 'apply', side_effect=reject):
            paused = await self.execute(AsyncMock(return_value={'operations':[dict(A,event_date='2020-01-01')]}),2)
        self.assertEqual(paused['status'],'paused_no_progress')
        empty = await self.execute(AsyncMock(return_value={'operations': []}))
        self.assertEqual(empty['unresolved'], paused['unresolved'])
        self.assertEqual(self.effects(), [])
        decide = AsyncMock(return_value={'operations':[dict(A,content='red, date not known')]})
        self.assertEqual((await self.execute(decide,automatic=True))['requests'],0)
        self.assertEqual((await self.execute(decide))['status'],'completed')
        self.assertEqual(self.effects(),['red, date not known','ack:page'])
        self.assertEqual((await self.execute(decide))['requests'],0)

    async def test_resume_specialty_without_repeating_primary_decision(self):
        decide = AsyncMock(return_value={'operations':[A], 'cognition':['portrait']})
        special = AsyncMock(return_value={'status':'completed','requests':1,'results':{'portrait':'applied'}})
        self.assertEqual((await self.execute(decide,specialize=special))['status'],'paused_budget')
        self.assertEqual(self.effects(), ['red'])
        special.assert_not_called()
        self.assertEqual((await self.execute(decide,specialize=special))['status'],'completed')
        self.assertEqual((await self.execute(decide,specialize=special))['requests'],0)
        decide.assert_awaited_once()
        special.assert_awaited_once()
        self.assertEqual(self.effects(), ['red','ack:page'])

    async def test_one_decision_batch_ack_and_restart(self):
        decide = AsyncMock(return_value={'operations': [A, B, A]})
        done = await self.execute(decide)
        self.assertEqual((done['status'], done['requests']), ('completed', 1))
        self.assertEqual(len(done['results']), 2)
        self.m.facts = Store(self.store.path)
        again = await self.execute(decide)
        self.assertEqual(again['requests'], 0)
        self.assertEqual(again['results'], done['results'])
        self.assertEqual(self.effects(), ['red', 'blue', 'ack:page'])

    async def test_same_group_repeats_write_once_and_ack_once(self):
        a, b = dict(A, group='pair'), dict(B, group='pair')
        decide = AsyncMock(return_value={'operations': [a, b, dict(a, reason='repeat'), b]})
        result = await self.execute(decide)
        self.assertEqual((result['status'], len(result['results'])), ('completed', 2))
        self.assertEqual(self.effects(), ['red', 'blue', 'ack:page'])

    async def test_duplicate_blocks_both_named_groups_but_not_independent_writes(self):
        batch = [dict(A, group='left'), dict(B, group='left'),
                 dict(B, group='right', reason='again'), dict(A, group='right', content='tile'),
                 dict(B, content='solo'), dict(A, group='other', content='other')]
        first = await self.execute(AsyncMock(return_value={'operations': batch}))
        self.assertEqual(self.effects(), ['solo', 'other'])
        self.assertEqual(len(first['unresolved']), 3)
        self.assertTrue(all(r['reason'] == 'group_conflict' for r in first['unresolved']))
        self.m.facts = Store(self.store.path)
        again = await self.execute(AsyncMock(return_value={'operations': batch[::-1]}))
        self.assertEqual(again['status'], 'paused_no_progress')
        self.assertEqual(again['unresolved'], first['unresolved'])
        self.assertEqual(self.effects(), ['solo', 'other'])

    async def test_replayed_member_cannot_hide_conflicting_group_assignment(self):
        await self.execute(AsyncMock(return_value={'operations': [A], 'continue': True}))
        pair = [dict(B, group='pair'), dict(A, group='pair')]
        conflict = await self.execute(AsyncMock(return_value={'operations': [A, *pair]}))
        self.assertEqual(self.effects(), ['red'])
        self.assertEqual([r['reason'] for r in conflict['unresolved']], ['group_conflict'])
        fixed = await self.execute(AsyncMock(return_value={'operations': pair}))
        self.assertEqual(fixed['status'], 'completed')
        self.assertEqual(self.effects(), ['red', 'blue', 'ack:page'])

    async def test_expired_timeline_page_does_not_replay_completed_work(self):
        from src.memory.v3.queries import StaleTimelineCursor
        query = dict(name="timeline", query="Ceramics", cursor="expired")
        first = await self.execute(AsyncMock(return_value={"operations":[A], "reads":[query]}))
        self.assertEqual(first["status"], "paused_budget")
        self.read.side_effect = StaleTimelineCursor("Stale timeline cursor")
        decide = AsyncMock(return_value={"operations":[B]})
        done = await self.execute(decide)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(decide.await_args.args[1]["reads"][0]["error"], "stale_cursor")
        self.assertEqual(self.effects(), ["red","blue","ack:page"])

    async def test_budget_with_reads_rechecks_then_resumes(self):
        first = {'operations': [A], 'reads': [QUERY], 'remaining': ['check']}
        paused = await self.execute(AsyncMock(return_value=first))
        self.assertEqual(paused['status'], 'paused_budget')
        self.assertEqual(self.effects(), ['red'])
        self.assertEqual(paused['remaining'], ['check'])
        self.m.facts = Store(self.store.path)
        decide = AsyncMock(return_value={'operations': [B, A]})
        self.assertEqual((await self.execute(decide, 0))['requests'], 0)
        done = await self.execute(decide)
        context = decide.await_args.args[1]
        json.dumps(context)
        self.assertEqual(context['results'], paused['results'])
        self.assertEqual(context['reads'], [self.read.return_value])
        self.assertEqual(context['remaining'], ['check'])
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(self.effects(), ['red', 'blue', 'ack:page'])

    async def test_portrait_can_complete_without_acknowledging_stalled_facts(self):
        decide = AsyncMock(return_value={"operations": [A, dict(B, evidence=["missing"])],
                                        "cognition": ["portrait"], "remaining": ["open"]})
        specialist = AsyncMock(return_value=dict(status="completed", requests=1, results={"portrait":"applied"}))
        first = await self.execute(decide, 2, automatic=True, specialize=specialist)
        self.assertEqual(first["status"], "paused_no_progress")
        self.assertEqual(first["requests"], 2)
        for expected in (1, 0):
            result = await self.execute(decide, 4, automatic=True, specialize=specialist)
            self.assertEqual(result["requests"], expected)
            self.assertEqual(result["status"], "paused_no_progress")
            self.assertEqual(result["cognition_results"], {"portrait":"applied"})
            self.assertEqual(result["remaining"], ["open"])
            self.assertTrue(result["unresolved"])
        specialist.assert_awaited_once()
        self.assertEqual(decide.await_count, 2)
        self.assertEqual(self.effects(), ["red"])

    async def test_bad_reference_and_repeat_have_no_silent_ack(self):
        bad = dict(B, evidence=['missing'])
        decide = AsyncMock(return_value={'operations': [A, bad]})
        paused = await self.execute(decide, 10)
        self.assertEqual((paused['status'], paused['requests']), ('paused_no_progress', 2))
        self.assertEqual(len(paused['results']), 1)
        issue, = paused['unresolved']
        self.assertEqual(issue['status'], 'invalid')
        self.assertEqual(self.effects(), ['red'])
        retry = AsyncMock(return_value={'operations': [dict(B, resolves=issue['operation_id'])]})
        self.assertEqual((await self.execute(retry))['status'], 'completed')
        self.assertEqual(self.effects(), ['red', 'blue', 'ack:page'])

    async def test_auto_parks_invalid_evidence_without_accepting_the_proposal(self):
        bad = dict(B, evidence=["missing"])
        decide = AsyncMock(return_value={"operations": [A, bad]})
        result = await self.execute(decide, 5, automatic=True)
        self.assertEqual((result["status"], result["reason"]), ("partial", "items_for_review"))
        self.assertEqual([r["status"] for r in result["review"]], ["invalid"])
        self.assertEqual(self.effects(), ["red", "ack:page"])

    async def test_auto_keeps_unauthorized_targets_and_atomic_groups_paused(self):
        self.work["visible_ids"] = []
        denied = dict(op="update", id="hidden", evidence=["r"], expected_revision="current")
        for bad in (denied, dict(B, evidence=["missing"], group="pair")):
            self.work["key"] += "x"
            decide = AsyncMock(return_value={"operations": [A, bad]})
            result = await self.execute(decide, 5, automatic=True)
            self.assertEqual(result["status"], "paused_no_progress")
            self.assertEqual(len(result["unresolved"]), 1)
            self.assertEqual((await self.execute(decide, 5, automatic=True))["requests"], 0)
        self.assertEqual(self.effects(), ["red", "red"])

    def refusing(self, reasons):
        """Reject the named contents or links the way the operation layer does."""
        def refuse(db, ops, rows, **kwargs):
            receipts = []
            for op in ops:
                reason = reasons.get(op.get('content') or op['op'])
                receipts.extend([dict(op=op['op'], id=op.get('id', ''), status='blocked', reason=reason)]
                                if reason else apply(db, [op], rows, **kwargs))
            return receipts
        self.ops.apply = refuse

    async def test_repeated_records_and_failed_links_are_reviewable_after_correction(self):
        self.refusing({'blue': 'operation_conflict', 'link': 'Invalid record pair', 'keep': 'unexpected_fields'})
        link = dict(op='link', id='x', target_id='y', evidence=['r'], quote='red')
        decide = AsyncMock(return_value={'operations': [A, B, link, dict(op='keep', id='z')], 'cognition': ['portrait']})
        specialize = AsyncMock(return_value=dict(status='completed', requests=1, results={'portrait': 'applied'}))
        done = await self.execute(decide, 6, automatic=True, specialize=specialize)
        self.assertEqual((done['status'], decide.await_count), ('partial', 2))
        self.assertEqual(done['cognition_results'], {'portrait': 'applied'})
        self.assertEqual([r["status"] for r in done["results"]], ["applied"])
        self.assertCountEqual([r["reason"] for r in done["review"]],
                              ["operation_conflict", "Invalid record pair", "unexpected_fields"])
        self.assertEqual(self.effects(), ['red', 'ack:page'])

    async def test_independent_update_does_not_depend_on_error_vocabulary(self):
        self.refusing({"edit": "new_local_validation_code"})
        edit = dict(op="update", id="f", content="edit", evidence=["r"])
        result = await self.execute(AsyncMock(return_value={"operations": [A, edit]}), 5)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.effects(), ["red", "ack:page"])

    async def test_rejected_edit_does_not_waive_other_obligations(self):
        self.refusing({'edit': 'missing_exact_quote', 'blue': 'source_denied'})
        edit = dict(op='update', id='f', content='edit', evidence=['r'])
        for ops, extra in (([edit], {'continue': True}), ([edit], {'reads': [QUERY]}),
                           ([edit], {'remaining': ['later']}), ([edit, B], {}),
                           ([dict(edit, group='pair')], {}), ([edit], {'mandate': True})):
            self.work['key'] += 'x'
            if extra.pop('mandate', False):
                self.work['mandates'] = [dict(id='log', version=1)]
            decide = AsyncMock(return_value=dict(operations=ops, **extra))
            paused = await self.execute(decide, 5, automatic=True)
            self.assertEqual((paused['status'], decide.await_count), ('paused_no_progress', 2))
            again = await self.execute(decide, 5, automatic=True)
            self.assertEqual(again['requests'], 0)
            resumed = await self.execute(decide, 1)
            self.assertEqual(resumed['status'], 'paused_no_progress')
            self.assertTrue(resumed['unresolved'])
        self.assertEqual(self.effects(), [])

    async def test_review_survives_specialist_budget_and_stale_invocation(self):
        self.refusing({'edit': 'missing_exact_quote'})
        edit = dict(op='update', id='f', content='edit', evidence=['r'])
        decide = AsyncMock(return_value=dict(operations=[A, edit], cognition=['portrait']))
        paused = await self.execute(decide, 2, automatic=True)
        self.assertEqual(paused['status'], 'paused_budget')
        specialize = AsyncMock(return_value=dict(status='completed', requests=1))
        for calls in (1, 0):
            result = await self.execute(decide, 2, automatic=True, specialize=specialize)
            self.assertEqual((result['status'], result['requests']), ('partial', calls))
            self.assertEqual(result['review'][0]['reason'], 'missing_exact_quote')
        self.assertEqual(decide.await_count, 2)
        specialize.assert_awaited_once()
        self.assertEqual(self.effects(), ['red', 'ack:page'])

    async def test_other_problems_still_stop_a_page_with_optional_ones(self):
        self.refusing({'blue': 'inactive_target'})
        bad = dict(A, evidence=['missing'])
        for ops in ([B, bad], [dict(B, group='g'), A]):
            self.work['key'] += 'x'
            paused = await self.execute(AsyncMock(return_value={'operations': ops}), 6)
            self.assertEqual(paused['status'], 'paused_no_progress', ops)
            self.assertFalse([e for e in self.effects() if e.startswith('ack')])

    async def test_unreadable_correction_is_never_success(self):
        self.refusing({'blue': 'inactive_target'})
        for first, status in (([A, B], 'failed'), ([A, dict(A, evidence=['missing'])], 'failed')):
            self.work['key'] += 'x'
            decide = AsyncMock(side_effect=[{'operations': first}, ValueError()])
            result = await self.execute(decide, 6)
            self.assertEqual(result['status'], status)

    async def test_unreadable_correction_never_clears_continue(self):
        self.refusing({'blue': 'operation_conflict'})
        for i, bad in enumerate((ValueError(), {'operations': None}), 1):
            self.work['key'] += 'x'
            decide = AsyncMock(side_effect=[{'operations': [A, B], 'continue': True}, bad])
            paused = await self.execute(decide, 4, automatic=True)
            self.assertEqual((paused['status'], paused['reason']), ('paused_no_progress', 'invalid_decision'))
            self.assertTrue(paused['more'])
            self.assertEqual(len(paused['unresolved']), 1)
            self.assertEqual(self.effects(), ['red'] * i)
            self.assertEqual((await self.execute(decide, automatic=True))['requests'], 0)
            self.assertEqual(decide.await_count, 2)

    async def test_continue_only_stall_remains_manual_after_progress_and_can_be_deferred(self):
        from src.memory.v3.management import digest
        waiting = {'operations': [], 'continue': True}
        decide = AsyncMock(return_value=waiting)
        self.assertEqual((await self.execute(decide, 3, automatic=True))['status'], 'paused_no_progress')
        write = AsyncMock(return_value=dict(waiting, operations=[A]))
        limited = await self.execute(write)
        self.assertEqual((limited['status'], limited['reason']), ('paused_budget', 'manual_limit'))
        self.m.facts = Store(self.store.path)
        self.assertEqual((await self.execute(decide, automatic=True))['requests'], 0)
        paused = await self.execute(decide, 3)
        self.assertEqual(paused['status'], 'paused_no_progress')
        with self.store.transaction() as db:
            job = db.execute('SELECT * FROM runner_jobs').fetchone()
            self.assertTrue(runner.can_defer(job, json.loads(job['checkpoint'])))
            revision = digest(self.m.engine_version.token(), dict(job))
        result = await self.execute(decide, 0, defer_revision=revision)
        self.assertEqual((result['status'], result['requests']), ('partial', 0))
        self.assertTrue(result['deferred']['more'])
        self.assertEqual(self.effects(), ['red', 'ack:page'])

    async def test_no_success_requires_resume_before_ack(self):
        self.refusing({'blue': 'operation_conflict'})
        reply = {'operations': [B], 'remaining': ['check']}
        finish = AsyncMock(side_effect=[reply, reply, {'operations': [A]}, {'operations': []}, {'operations': []}])
        stalled = await self.execute(finish, 8)
        self.assertEqual(stalled["status"], "paused_no_progress")
        self.assertFalse(self.effects())
        done = await self.execute(finish, 8)
        self.assertEqual((done['status'], self.effects()), ('partial', ['red', 'ack:page']))
        self.work['key'] = 'endless'
        endless = AsyncMock(return_value=reply)
        paused = await self.execute(endless, 8)
        self.assertEqual((paused['status'], endless.await_count), ('paused_no_progress', 2))

    async def test_invalid_portrait_draft_gets_one_fresh_attempt(self):
        bad = dict(status='failed', reason='invalid_cognition', requests=1, results={})
        good = dict(status='completed', requests=1, results={'portrait': 'applied'})
        reply = {'operations': [A], 'cognition': ['portrait']}
        for outcomes, limit, status, calls in (([bad, good], 6, 'completed', 2), ([bad, bad, good], 6, 'failed', 2),
                                               ([bad, good], 2, 'failed', 1),
                                               ([dict(bad, reason='source_changed'), good], 6, 'failed', 1)):
            self.work['key'] += 'x'
            specialize = AsyncMock(side_effect=outcomes)
            result = await self.execute(AsyncMock(return_value=reply), limit, specialize=specialize)
            self.assertEqual((result['status'], specialize.await_count), (status, calls))

    async def test_rewording_fresh_records_stops_buying_requests(self):
        def write(db, ops, rows, **kwargs):
            return [dict(op=op['op'], id=op.get('id', 'one'), status='applied', reason='') for op in ops]
        self.ops.apply = write
        def update(n, key='one'):
            return dict(op='update', id=key, expected_revision='current', evidence=['r'], quote='red', content=str(n))
        rounds = iter([[A], *[[update(n)] for n in range(9)]])
        decide = AsyncMock(side_effect=lambda *a: {'operations': next(rounds), 'remaining': ['polish']})
        result = await self.execute(decide, 8)
        self.assertEqual((result['status'], decide.await_count), ('paused_no_progress', 3))
        # Correcting other, older records remains real progress.
        self.work['key'] = 'older'
        rounds = iter([[A], *[[update(n, f'old{n}')] for n in range(4)], []])
        decide = AsyncMock(side_effect=lambda *a: (lambda ops: {
            'operations': ops, 'remaining': ['more'] if ops else []})(next(rounds)))
        result = await self.execute(decide, 8)
        self.assertEqual((result['status'], decide.await_count), ('completed', 6))

    async def test_reply_cannot_settle_itself(self):
        self.refusing({'blue': 'operation_conflict'})
        result = await self.execute(AsyncMock(return_value={'operations': [B], 'settle': True}), 3)
        self.assertEqual((result['status'], result['reason']), ('failed', 'invalid_decision'))

    async def test_unrelated_add_cannot_resolve_missing_evidence(self):
        bad = dict(A, evidence=['missing'])
        first = await self.execute(AsyncMock(return_value={'operations': [bad]}))
        issue, = first['unresolved']
        self.m.facts = Store(self.store.path)
        other = dict(B, resolves=issue['operation_id'])
        second = await self.execute(AsyncMock(return_value={'operations': [other]}))
        self.assertEqual(second['unresolved'], [issue])
        self.assertEqual(self.effects(), ['blue'])
        repair = dict(A, resolves=issue['operation_id'])
        self.assertEqual((await self.execute(AsyncMock(return_value={'operations': [repair]})))['status'],
                         'completed')
        self.assertEqual(self.effects(), ['blue', 'red', 'ack:page'])

    async def test_add_repair_checks_message_span_and_event_even_for_equal_text(self):
        text = 'red red'
        row = dict(self.work['rows']['r'], content=text, content_hash=message_hash(text))
        self.work['rows'] = {'r': row, 's': dict(row, id=2, reference='s')}
        first_op = dict(A, quote_start=0, kind='event', event_date='2024-01-01')
        self.ops.apply = Mock(return_value=[dict(op='add', id='', status='invalid', reason='invalid')])
        first = await self.execute(AsyncMock(return_value={'operations': [first_op]}))
        self.ops.apply = apply
        issue, = first['unresolved']
        retry = dict(first_op, resolves=issue['operation_id'])
        for changed in (dict(evidence=['s']), dict(quote_start=4), dict(event_date='2024-01-02'),
                        dict(content='other event')):
            other = dict(retry, **changed)
            result = await self.execute(AsyncMock(return_value={'operations': [other]}))
            self.assertEqual(result['unresolved'], [issue])
            self.assertNotIn('ack:page', self.effects())
        fixed = await self.execute(AsyncMock(return_value={'operations': [dict(retry, topic='color')]}))
        self.assertEqual(fixed['status'], 'completed')

    async def test_changing_failure_reason_cannot_buy_more_requests(self):
        attempts = 0

        async def repeat(work, context):
            nonlocal attempts
            attempts += 1
            return {'operations': [dict(A, evidence=['missing'], reason=str(attempts))]}

        result = await self.execute(repeat, 7)
        self.assertEqual((result['status'], attempts), ('paused_no_progress', 2))
        self.assertEqual(len(result['unresolved']), 1)
        self.assertEqual(self.effects(), [])

    async def test_ambiguous_typo_cannot_be_resolved_with_an_arbitrary_occurrence(self):
        self.work['rows']['s'] = dict(self.work['rows']['r'], id=2, reference='s')
        first = await self.execute(AsyncMock(return_value={'operations': [dict(A, evidence=['typo'])]}))
        issue, = first['unresolved']
        repair = dict(A, resolves=issue['operation_id'])
        second = await self.execute(AsyncMock(return_value={'operations': [repair]}))
        self.assertEqual(second['unresolved'], [issue])
        self.assertEqual(self.effects(), ['red'])

    async def test_reworded_remaining_stalls_across_one_request_restarts(self):
        for i in range(2):
            self.m.facts = Store(self.store.path)
            reply = {'operations': [], 'remaining': [f'check {i}']}
            result = await self.execute(AsyncMock(return_value=reply), limit=1)
            self.assertEqual(result['requests'], 1)
            self.assertEqual(result['status'], ('paused_budget', 'paused_no_progress')[i])
        with self.store.transaction() as db:
            saved = db.execute('SELECT status,checkpoint FROM runner_jobs').fetchone()
        self.assertEqual(saved['status'], 'paused_no_progress')
        self.assertEqual(json.loads(saved['checkpoint'])['no_progress_count'], 2)
        probe = await self.execute(AsyncMock(), limit=0)
        self.assertEqual((probe['status'], probe['requests']), ('paused_no_progress', 0))
        self.assertEqual(self.effects(), [])

    async def test_only_applied_work_resets_stall_count(self):
        for i, ops in enumerate(([], [A], [A], [A])):
            self.m.facts = Store(self.store.path)
            reply = {'operations': ops, 'remaining': str(i)}
            result = await self.execute(AsyncMock(return_value=reply), limit=1)
            self.assertEqual(result['status'], 'paused_budget' if i < 3 else 'paused_no_progress')
        self.assertEqual((result['progress_count'], result['no_progress_count']), (1, 2))
        self.assertEqual(self.effects(), ['red'])

    async def test_unknown_and_hidden_targets_and_stale_edit(self):
        self.work['visible_ids'] = ['known']
        update = dict(B, op='update', id='known', expected_revision='old')
        reply = [update, dict(update, id='hidden', expected_revision='current'),
                 dict(update, op='forget'), dict(B, op='shell')]
        result = await self.execute(AsyncMock(return_value={'operations': reply}))
        self.assertEqual(len(result['unresolved']), 4)
        self.assertEqual(self.effects(), [])
        zero = await self.execute(AsyncMock(return_value={'operations': []}))
        self.assertNotEqual(zero['status'], 'completed')
        self.assertEqual(self.effects(), [])

    async def test_fault_in_ack_rolls_back_batch_and_replays_decision_without_model(self):
        def broken(db, work):
            ack(db, work)
            raise OSError('disk')
        self.scheduler.ack = broken
        decide = AsyncMock(return_value={'operations': [B]})
        failed = await self.execute(decide)
        self.assertEqual((failed['status'], failed['results']), ('failed', []))
        self.assertEqual(self.effects(), [])
        self.m.facts = Store(self.store.path)
        self.scheduler.ack = ack
        done = await self.execute(decide, 0)
        self.assertEqual((done['status'], done['requests']), ('completed', 0))
        self.assertEqual(decide.await_count, 1)
        self.assertEqual(self.effects(), ['blue', 'ack:page'])

    async def pending_after_read(self):
        self.work['authorization'] = {'sources': {'single': 1}, 'history': 7}
        self.read.return_value = {'items': ['old'], 'visible_ids': ['old']}
        first = await self.execute(AsyncMock(return_value={'operations': [A], 'reads': [QUERY]}))
        self.assertEqual(first['status'], 'paused_budget')
        self.scheduler.ack = Mock(side_effect=OSError())

        async def decide(page, context):
            page['template_version'] = 'first-template'
            self.assertEqual(context['reads'], [self.read.return_value])
            skips = [dict(op='skip_tracking', commitment_id=t['id'], version=t['version'],
                          reason='unrelated') for t in page['mandates']]
            return {'operations': [B, *skips]}

        self.assertEqual((await self.execute(decide))['status'], 'failed')
        self.assertEqual(self.effects(), ['red'])
        self.scheduler.ack = ack
        self.m.facts = Store(self.store.path)

    async def test_new_read_authorization_discards_pending_and_requeries_without_replay(self):
        await self.pending_after_read()
        self.work['authorization']['sources']['single'] += 1
        self.read.return_value = {'items': [], 'visible_ids': []}

        async def reconsider(page, context):
            page['template_version'] = 'second-template'
            self.assertEqual(context['reads'], [{'items': [], 'visible_ids': []}])
            self.assertEqual([r['id'] for r in context['results']], ['red'])
            return {'operations': [A]}

        done = await self.execute(reconsider)
        self.assertEqual((done['status'], done['requests']), ('completed', 1))
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.effects(), ['red', 'ack:page'])
        with self.store.transaction() as db:
            record = db.execute('SELECT template_id,finished_at FROM runner_jobs').fetchone()
            self.assertEqual(record[0], 'second-template')
            self.assertIsNotNone(record[1])

    async def test_changed_history_drops_pending_even_when_no_budget(self):
        await self.pending_after_read()
        self.work['authorization']['history'] += 1
        result = await self.execute(AsyncMock(), 0)
        self.assertEqual((result['status'], result['requests']), ('paused_budget', 0))
        with self.store.transaction() as db:
            self.assertIsNone(db.execute('SELECT pending FROM runner_jobs').fetchone()[0])
        self.assertEqual(self.effects(), ['red'])
        self.work['authorization']['history'] -= 1
        self.assertEqual((await self.execute(AsyncMock(), 0))['status'], 'paused_budget')

    async def test_same_authorization_replays_only_uncommitted_decision(self):
        await self.pending_after_read()
        self.work['authorization'] = {'history': 7, 'sources': {'single': 1}}
        done = await self.execute(AsyncMock(), 0)
        self.assertEqual((done['status'], done['requests']), ('completed', 0))
        self.assertEqual(self.read.call_count, 1)
        self.assertEqual(self.effects(), ['red', 'blue', 'ack:page'])

    async def test_legacy_unbound_pending_cannot_commit(self):
        await self.pending_after_read()
        with self.store.transaction() as db:
            batch = json.loads(db.execute('SELECT pending FROM runner_jobs').fetchone()[0])
            batch.pop('authorization', None)
            db.execute('UPDATE runner_jobs SET pending=?', (json.dumps(batch),))
        self.assertEqual((await self.execute(AsyncMock(), 0))['status'], 'paused_budget')
        self.assertEqual(self.effects(), ['red'])

    async def test_changed_authorization_during_commit_rolls_back_and_rechecks(self):
        self.work['authorization'] = {'sources': {'single': 1}}

        def change(db, work):
            ack(db, work)
            work['authorization']['sources']['single'] += 1

        self.scheduler.ack = change
        result = await self.execute(AsyncMock(return_value={'operations': [A]}))
        self.assertEqual((result['status'], result['reason']), ('conflict', 'scope_changed'))
        self.assertEqual(self.effects(), [])
        self.scheduler.ack = ack
        done = await self.execute(AsyncMock(return_value={'operations': [B]}))
        self.assertEqual(done['requests'], 1)
        self.assertEqual(self.effects(), ['blue', 'ack:page'])

    async def test_mandate_change_archives_only_old_page_and_keeps_committed_receipts(self):
        self.work['mandates'] = [dict(id='m1', version=1), dict(id='m2', version=1)]
        await self.pending_after_read()
        self.valid = False
        result = await self.execute(AsyncMock())
        self.assertEqual((result['status'], result['reason']), ('conflict', 'scope_changed'))
        self.assertEqual((await self.execute(AsyncMock()))['requests'], 0)
        self.valid = True
        self.work.update(key='survivor', mandates=self.work['mandates'][1:])
        done = await self.execute(AsyncMock(return_value={'operations': [
            dict(op='skip_tracking', commitment_id='m2', version=1, reason='unrelated')]}))
        self.assertEqual(done['status'], 'completed')
        with self.store.transaction() as db:
            old = db.execute("SELECT * FROM runner_jobs WHERE page='page'").fetchone()
            self.assertEqual((old['status'], old['reason']), ('conflict', 'scope_changed'))
            self.assertIsNone(old['pending'])
            self.assertEqual(json.loads(old['checkpoint'])['results'][0]['id'], 'red')
        self.assertEqual(self.effects(), ['red', 'ack:survivor'])

    async def test_timeout_after_write_does_not_resend_or_ack_on_restart(self):
        decide = AsyncMock(side_effect=[{'operations': [A], 'continue': True},
                                        TimeoutError('hidden'), {'operations': []}])
        paused = await self.execute(decide, 3)
        self.assertEqual((paused['status'], paused['requests']), ('interrupted', 2))
        self.assertNotIn('hidden', json.dumps(paused))
        self.assertEqual(self.effects(), ['red'])
        self.m.facts = Store(self.store.path)
        again = await self.execute(decide)
        self.assertEqual((again['status'], again['reason'], again['requests']), ('interrupted', 'timeout', 0))
        self.assertEqual(again['results'], paused['results'])
        self.assertEqual(decide.await_count, 2)
        self.assertEqual(self.effects(), ['red'])

    async def test_budget_resume_with_zero_decision_preserves_committed_group(self):
        pair = [dict(A, group='pair'), dict(B, group='pair')]
        decide = AsyncMock(side_effect=[{'operations': pair, 'continue': True}, {'operations': []}])
        self.assertEqual((await self.execute(decide))['status'], 'paused_budget')
        self.assertEqual(self.effects(), ['red', 'blue'])
        self.assertEqual((await self.execute(decide))['status'], 'completed')
        self.assertEqual(self.effects(), ['red', 'blue', 'ack:page'])

    async def test_manual_resume_after_partial_failure_keeps_receipts(self):
        decide = AsyncMock(side_effect=[{'operations': [A], 'continue': True}, ValueError()])
        failed = await self.execute(decide, 4, automatic=True)
        self.assertEqual((failed['status'], failed['requests']), ('failed', 2))
        done = await self.execute(AsyncMock(return_value={'operations': [A, B]}))
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(self.effects(), ['red', 'blue', 'ack:page'])

    async def test_local_correction_preserves_diagnostic(self):
        decide = AsyncMock(side_effect=[{'operations': None}, {'operations': [A]}])
        done = await self.execute(decide, 2, automatic=True)
        self.assertEqual((done['status'], done.get('last_error')), ('completed', 'invalid_decision'))
        self.assertEqual(self.effects(), ['red', 'ack:page'])

    async def test_budget_denial_and_invalid_output_not_treated_as_skip(self):
        for value, status in [(BudgetDenied(), 'paused_budget'), ({}, 'failed'),
                              ({'operations': [], 'continue': 'false'}, 'failed')]:
            result = await self.execute(AsyncMock(side_effect=[value]), 5)
            self.assertEqual((result['status'], result['requests']), (status, 1))
        self.assertEqual(self.effects(), [])

    async def test_no_lock_across_await_and_late_owner_loses_lease(self):
        async def slow(work, context):
            self.assertEqual(self.effects(), [])
            self.work = dict(self.work, key='other')
            decide = AsyncMock(return_value={'operations': [B]})
            self.assertEqual((await self.execute(decide))['status'], 'busy')
            clock.return_value += 10000
            self.assertEqual((await self.execute(decide))['status'], 'completed')
            return {'operations': [A]}
        with patch.object(runner, 'time', return_value=100.) as clock:
            stale = await self.execute(slow)
        self.assertEqual(stale['status'], 'conflict')
        self.assertEqual(self.effects(), ['blue', 'ack:other'])

    async def test_cancellation_releases_lease_without_ack(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.execute(AsyncMock(side_effect=asyncio.CancelledError()))
        done = await self.execute(AsyncMock(return_value={'operations': []}))
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(self.effects(), ['ack:page'])

    async def test_revoked_and_changed_engine_discard_late_decision(self):
        async def revoke(work, context):
            self.valid = False
            return {'operations': [A]}
        self.assertEqual((await self.execute(revoke))['status'], 'cancelled')
        self.valid = True
        self.assertEqual((await self.execute(revoke))['requests'], 0)
        self.work['key'] = 'new'

        async def switch(work, context):
            self.m.engine_version = replace(self.m.engine_version, epoch=2)
            return {'operations': [A]}
        self.assertEqual((await self.execute(switch))['status'], 'conflict')
        self.assertEqual(self.effects(), [])

    async def test_changed_source_cannot_resume_same_key(self):
        await self.execute(AsyncMock(return_value={'operations': [A], 'continue': True}))
        self.work['rows']['r']['content'] = 'green'
        result = await self.execute(AsyncMock(return_value={'operations': []}))
        self.assertEqual((result['status'], result['requests']), ('conflict', 0))
        self.assertEqual(self.effects(), ['red'])

    async def test_decider_visible_targets_and_read_restriction(self):
        async def choose(work, context):
            work['visible_ids'] = ['tile']
            return {'operations': [dict(A, op='update', id='tile', expected_revision='current')]}
        self.assertEqual((await self.execute(choose))['status'], 'completed')
        self.work['key'] = 'next'
        bad = {'operations': [], 'reads': [dict(name='shell', query='tiles')]}
        self.assertEqual((await self.execute(AsyncMock(return_value=bad), 2))['status'], 'failed')
        self.read.assert_not_called()
        self.assertEqual(self.effects(), ['tile', 'ack:page'])

    async def test_only_explicit_visible_ids_from_both_channels(self):
        self.read.return_value = {'visible_ids': ['x'], 'content': 'hidden'}
        async def choose(work, context):
            if not context['reads']:
                return {'operations': [], 'reads': [QUERY]}
            work['visible_ids'] = ['y']
            link = dict(A, op='link', id='x', target_id='y')
            return {'operations': [link, dict(link, target_id='hidden'),
                                   dict(B, op='consolidate', member_ids=['x', 'hidden'])]}
        result = await self.execute(choose, 2)
        self.assertEqual(self.effects(), ['x'])
        self.assertEqual(len(result['unresolved']), 2)
        self.work.update(key='empty', visible_ids=[])
        invalid = dict(B, op='archive', id='blue')
        await self.execute(AsyncMock(return_value={'operations': [invalid]}))
        self.assertEqual(self.effects(), ['x'])

    async def test_terminal_and_pause_status_survive_reopening(self):
        decide = AsyncMock(side_effect=[{'operations': [], 'continue': True}, TimeoutError()])
        for status in ('paused_budget', 'interrupted', 'cancelled'):
            self.valid = status != 'cancelled'
            self.assertEqual((await self.execute(decide))['status'], status)
            with self.store.transaction() as db:
                self.assertEqual(db.execute('SELECT status FROM runner_jobs').fetchone()[0], status)
        self.valid = True
        self.assertEqual((await self.execute(decide))['status'], 'cancelled')

    async def test_revocation_during_commit_rolls_back_and_cancels(self):
        def revoke(db, work):
            ack(db, work)
            self.valid = False
        self.scheduler.ack = revoke
        denied = await self.execute(AsyncMock(return_value={'operations': [A]}))
        self.assertEqual(denied['status'], 'cancelled')
        self.assertEqual(self.effects(), [])
        self.valid = True
        self.assertEqual((await self.execute(AsyncMock()))['status'], 'cancelled')

    async def test_changed_input_while_waiting_cannot_rebind_evidence(self):
        async def change(work, context):
            self.work['rows']['r']['id'] += 1
            return {'operations': [A]}
        self.assertEqual((await self.execute(change))['status'], 'conflict')
        self.assertEqual(self.effects(), [])

    async def test_non_memory_query_rejected_before_partial_writes(self):
        reply = {'operations': [A], 'reads': [dict(name='timeline', query='x', path='extra')]}
        self.assertEqual((await self.execute(AsyncMock(return_value=reply)))['status'], 'failed')
        self.assertEqual(self.effects(), [])

    async def test_hidden_target_blocks_entire_group_and_cannot_be_dropped_by_retry(self):
        self.work['visible_ids'] = ['allowed']
        blocked = dict(A, group='g', op='update', id='hidden', expected_revision='current')
        reply = {'operations': [dict(B, group='g'), blocked]}
        first = await self.execute(AsyncMock(return_value=reply))
        self.assertEqual(self.effects(), [])
        self.assertEqual(len(first['unresolved']), 2)
        different = dict(blocked, id='allowed', resolves=first['unresolved'][1]['operation_id'])
        second = await self.execute(AsyncMock(return_value={'operations': [different]}))
        self.assertEqual(len(second['unresolved']), 2)

    async def test_replaced_scheduler_page_cannot_commit(self):
        self.scheduler.ack = lambda db, work: False
        result = await self.execute(AsyncMock(return_value={'operations': [A]}))
        self.assertEqual(result['status'], 'conflict')
        self.assertEqual(self.effects(), [])

    async def test_malformed_decision_does_not_poison_replay(self):
        for bad in (dict(A, group=[]), dict(A, resolves=[]), dict(A, op={})):
            decision = AsyncMock(return_value={'operations': [bad]})
            result = await self.execute(decision)
            self.assertEqual((result['status'], result['requests']), ('failed', 1))
        self.assertEqual(self.effects(), [])
        good = await self.execute(AsyncMock(return_value={'operations': [A]}))
        self.assertEqual(good['status'], 'completed')

    async def test_replay_does_not_gain_new_forget_permission(self):
        self.ops.apply = Mock(side_effect=OSError())
        decide = AsyncMock(return_value={'operations': [dict(A, op='forget', id='red')]})
        self.assertEqual((await self.execute(decide))['status'], 'failed')
        self.ops.apply = apply
        result = await self.execute(decide, 0, allow_forget=True)
        self.assertEqual(result['unresolved'][0]['status'], 'blocked')
        self.assertEqual(self.effects(), [])

    async def test_scheduler_can_distinguish_stop_reasons_without_model_text(self):
        cases = [
            (BudgetDenied(), 'paused_budget', 'transport_budget'),
            (SendError('timeout'), 'interrupted', 'timeout'),
            (SendError('settlement_failed'), 'failed', 'settlement_failed'),
            (SendError('private detail'), 'failed', 'network_error'),
            (None, 'failed', 'invalid_decision'),
            ({'operations': [dict(A, evidence=['unknown'])]}, 'paused_no_progress', 'invalid'),
            ({'operations': []}, 'conflict', 'stale_page'),
        ]
        self.scheduler.ack = lambda db, work: False
        for index, (value, status, reason) in enumerate(cases):
            self.work['key'] = str(index)
            result = await self.execute(AsyncMock(side_effect=[value, value]), 2)
            self.assertEqual((result['status'], result['reason']), (status, reason))
            with self.store.transaction() as db:
                saved = db.execute('SELECT status,reason FROM runner_jobs WHERE page=?',
                                   (str(index),)).fetchone()
                self.assertEqual(tuple(saved), (status, reason))
        self.assertEqual(self.effects(), [])

    async def test_crash_snapshot_during_decision_does_not_resend_on_lease_expiry(self):
        snapshot = self.store.path.with_name('interrupted.sqlite3')

        async def snapshot_then_finish(work, context):
            with closing(sqlite3.connect(self.store.path)) as db, closing(sqlite3.connect(snapshot)) as dest:
                db.backup(dest)
            return {'operations': [A]}

        with patch.object(runner, 'time', return_value=50.) as clock:
            await self.execute(snapshot_then_finish)
            clock.return_value += 10000
            self.m.facts = Store(snapshot)
            result = await self.execute(AsyncMock(return_value={'operations': [A]}))
        self.assertEqual((result['status'], result['reason'], result['requests']),
                         ('interrupted', 'unknown_outcome', 0))


class RealStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_duplicate_outside_group_never_splits_group_in_any_order(self):
        from src.memory.engine import EngineRegistry
        from src.memory.v3.store import V3Store

        row = dict(source='single', id=1, reference='single:1', role='user',
                   timestamp=1700000000., content='red blue', content_hash=message_hash('red blue'))
        bad = dict(B, quote='missing')
        batch = [dict(A, group='pair'), dict(bad, group='pair'), bad]
        for index, order in enumerate(permutations(batch)):
            with self.subTest(order=index), tempfile.TemporaryDirectory() as root:
                registry = EngineRegistry(root, 'fixture')
                version = registry.activate(registry.ensure(), 'v3', 'e' * 32)
                store = V3Store(registry, version)
                m = SimpleNamespace(facts=store, engine_version=version)
                work = dict(key='pair', rows={'r': row}, mandates=[])
                decide = AsyncMock(return_value={'operations': list(order)})
                result = await runner.run(m, work, decide=decide, read=None, validate=lambda: True)
                self.assertEqual(store.get_all(), [])
                self.assertEqual(result['results'], [])
                self.assertEqual([(r['status'], r['reason']) for r in result['unresolved']],
                                 [('blocked', 'group_conflict')] * 2)
                with store.transaction() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM v3_changes').fetchone()[0], 0)

    async def test_manual_edit_during_decision_survives_restart(self):
        from src.memory.engine import EngineRegistry
        from src.memory.long_term_store import fact_action_revision
        from src.memory.v3.store import V3Store

        root = self.enterContext(tempfile.TemporaryDirectory())
        registry = EngineRegistry(root, 'fixture')
        version = registry.activate(registry.ensure(), 'v3', 'e' * 32)
        store = V3Store(registry, version)
        m = SimpleNamespace(facts=store, engine_version=version)
        fact = store.add('red tile')
        rev = fact_action_revision(fact)
        row = dict(source='single', id=2, reference='single:2', role='user',
                   timestamp=1700000000., content='blue tile', content_hash=message_hash('blue tile'))
        work = dict(key='edit', rows={'r': row}, mandates=[])

        async def decide(page, context):
            page['visible_ids'] = [fact.id]
            store.update(fact.id, expected_revision=rev, content='yellow tile')
            return {'operations': [dict(B, op='update', id=fact.id, expected_revision=rev)]}

        result = await runner.run(m, work, decide=decide, read=None, validate=lambda: True)
        self.assertEqual(result['results'], [])
        self.assertEqual(len(result['unresolved']), 1)
        reopened = V3Store(registry, version)
        self.assertEqual(reopened.get_by_id(fact.id).content, 'yellow tile')
