"""Synthetic page delivery. The file service is deliberately outside SQLite."""
import json
from copy import deepcopy
from pathlib import Path
import tempfile
from time import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.memory.engine import EngineVersion
from src.memory.extraction_batches import message_hash
from src.memory.v3 import outbox, runner
from test_v3_resume import Store, ack, apply


TASK = dict(id='log', version=1, status='active', title='Samples', topic='Samples',
            instruction='Record sample codes', fields=['code'])
RECORD = dict(op='record', commitment_id='log', version=1, evidence=['r'],
              quote='sample K4', values={'code': 'K4'})


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.m = SimpleNamespace(facts=Store(root / 'jobs.sqlite3'), engine_version=EngineVersion(
            'fixture', 'c' * 32, 'v3', 'd' * 32, 1))
        with self.m.facts.transaction() as db:
            db.execute('CREATE TABLE effects(value TEXT)')
        self.enterContext(patch('src.memory.v3.operations.apply', apply))
        self.enterContext(patch('src.memory.v3.scheduler.ack', ack))
        content = 'First sample K4'
        self.row = dict(reference='r', source='single', id=8, role='user', timestamp=time(),
                        content=content, content_hash=message_hash(content))
        self.work = dict(key='a', mandates=[deepcopy(TASK)], rows={'r': self.row})
        self.rows = []
        self.service = Mock()
        self.service.active.return_value = [TASK]
        self.service.preview.return_value = dict(task=TASK, rows=self.rows)
        self.service.apply.side_effect = self.write
        self.valid = True

    def write(self, profile, instance, intent):
        # A separate writer must be able to acquire the generation lock.
        with self.m.facts.transaction():
            pass
        self.assertEqual((profile, instance), ('fixture', 'c' * 32))
        if intent['op'] == 'propose_tracking':
            return dict(status='proposed', id='draft', version=1)
        if not self.rows:
            self.rows.append(dict(entry_id='line', version=1, values=intent['values'],
                                  source_id=intent['source_id']))
        if 'entry_id' in intent:
            self.rows[0].update(version=2, values=intent['values'], source_id=intent['source_id'])
            return dict(status='updated', id='log', version=1, entry_id='line', entry_version=2)
        return dict(status='recorded', id='log', version=1, entry_id='line', entry_version=1)

    def effects(self):
        with self.m.facts.transaction() as db:
            return [row[0] for row in db.execute('SELECT value FROM effects')]

    async def execute(self, *ops):
        return await runner.run(self.m, self.work, commitments=self.service,
                                decide=AsyncMock(return_value={'operations': list(ops)}),
                                validate=lambda: self.valid, read=None, max_requests=int(bool(ops)))

    async def test_fact_survives_missing_readback_then_restart_without_model_or_duplicate(self):
        self.service.preview.return_value = dict(task=TASK, rows=[])
        fact = dict(op='add', content='sample', evidence=['r'], quote='sample')
        first = await self.execute(fact, RECORD)
        self.assertNotEqual(first['status'], 'completed')
        self.assertEqual(self.effects(), ['sample'])
        self.assertEqual(len(self.rows), 1)
        self.m.facts = Store(self.m.facts.path)
        self.service.preview.return_value = dict(task=TASK, rows=self.rows)
        done = await self.execute()
        self.assertEqual((done['status'], done['requests']), ('completed', 0), done)
        self.assertEqual(self.effects(), ['sample', 'ack:a'])
        self.assertEqual(len(done['results']), 2)
        self.assertEqual(len(self.rows), 1)
        self.assertEqual(len({call.args[2]['operation_id'] for call in self.service.apply.call_args_list}), 1)
        count = self.service.apply.call_count
        self.row.update(start_char=6, end_char=15, content='sample K4', reference='s')
        self.work.update(key='b', rows={'s': self.row})
        replay = await self.execute(dict(RECORD, evidence=['s']))
        self.assertEqual(replay['status'], 'completed', replay)
        self.assertEqual(self.service.apply.call_count, count)

    async def test_recheck_consent_and_evidence_before_retry(self):
        self.service.apply.side_effect = OSError()
        await self.execute(RECORD)
        self.service.apply.assert_called_once()
        self.service.active.return_value = []
        self.assertNotEqual((await self.execute())['status'], 'completed')
        self.service.active.return_value = [TASK]
        self.valid = False
        self.assertNotEqual((await self.execute())['status'], 'completed')
        self.service.apply.assert_called_once()
        self.assertEqual(self.effects(), [])

    async def test_untrusted_commands_and_evidence_are_never_delivered(self):
        cases = [dict(quote='K5'), dict(evidence=['other']), dict(version=True),
                 dict(commitment_id='other'), dict(values={'other': 'K4'}),
                 dict(values={'code': ['K5']}), dict(values={}), dict(entry_id='line'),
                 dict(expected_version=1), dict(path='file'), dict(op='approve')]
        for i, changes in enumerate(cases):
            self.work['key'] = str(i)
            result = await self.execute(dict(RECORD, **changes))
            self.assertTrue(result['unresolved'], (changes, result))
        for changes in [dict(role='assistant'), dict(source='group:1'), dict(no_record=True),
                        dict(foreign_speaker=True), dict(masked_spans=[[6, 15]]),
                        dict(content_hash='a' * 64)]:
            self.work.update(key=str(changes), rows={'r': dict(self.row, **changes)})
            self.assertTrue((await self.execute(RECORD))['unresolved'], changes)
        self.service.apply.assert_not_called()
        self.assertEqual(self.effects(), [])

    async def test_normalized_value_keeps_verbatim_evidence(self):
        text = "一打"
        self.row.update(content=text, content_hash=message_hash(text))
        await self.execute(dict(RECORD, quote=text, values={'code': 12}))
        intent = self.service.apply.call_args.args[-1]
        self.assertEqual((intent['quote'], intent['values']), (text, {'code': 12}))
        self.assertEqual(intent['source_refs'][0]['content_hash'], message_hash(text))

    async def test_proposal_is_not_authority(self):
        self.work['mandates'] = []
        proposal = dict(op='propose_tracking', evidence=['r'], quote='sample K4',
                        title='Samples', topic='Samples', instruction='Record codes', fields=['code'])
        done = await self.execute(proposal, RECORD)
        self.assertEqual(done['results'][0]['status'], 'proposed')
        self.assertTrue(done['unresolved'])
        self.service.apply.assert_called_once()
        self.assertEqual(self.rows, [])

    async def test_correction_requires_verified_row_and_version(self):
        self.rows.append(dict(entry_id='line', version=1, values={'code':'K3'}, source_id='old'))
        fix = dict(RECORD, entry_id='line', expected_version=1)
        self.work['_entry_targets'] = [['log', 'line', 2]]
        stale = await self.execute(dict(fix, expected_version=2))
        self.assertNotEqual(stale['status'], 'completed')
        self.service.apply.assert_not_called()
        # Continuing the same page must refresh the row, not replay stale work.
        self.assertEqual(stale['reason'], 'stale_entry')
        self.work['_entry_targets'] = [['log', 'line', 1]]
        done = await self.execute(fix)
        self.assertEqual(done['status'], 'completed', done)
        self.assertEqual(self.rows[0]['version'], 2)
        self.assertEqual(self.rows[0]['values'], {'code': 'K4'})

    async def test_correct_count_before_explanatory_preparation_clause(self):
        from src.agent.workspace import WorkspaceStore
        from src.memory.v3.commitments import Commitments
        root = self.m.facts.path.parent
        self.service = Commitments(root, WorkspaceStore(root / 'workspaces'))
        owner = ('fixture', self.m.engine_version.profile_instance)
        correction = '昨晚只有两次，第三次是准备工作'
        for i, quote in enumerate(('昨晚只有两次', correction)):
            with self.subTest(quote=quote):
                task = self.service.create(*owner, dict(title='Trials', topic='Samples',
                                                        instruction='Record counts', fields=['count']))
                self.work = dict(key=f'initial-{i}', mandates=[task], rows={'r': self.row})
                initial = '我已经完成三次'
                self.row.update(id=10+i*2, content=initial, content_hash=message_hash(initial), timestamp=time())
                order = dict(RECORD, commitment_id=task['id'], version=task['version'],
                             quote=initial, values={'count':'三次'})
                before = await self.execute(order)
                self.assertEqual(before['status'], 'completed', before)
                entry = before['results'][0]['entry_id']
                self.work.update(key=f'fix-{i}', _entry_targets=[[task['id'], entry, 1]])
                self.row.update(id=11+i*2, content=correction, content_hash=message_hash(correction),
                                timestamp=time())
                done = await self.execute(dict(order, entry_id=entry, expected_version=1,
                                               quote=quote, values={'count':'两次'}))
                self.assertEqual(done['status'], 'completed', done)
                row, = self.service.preview(*owner, task['id'])['rows']
                self.assertEqual((entry, 2, {'count':'两次'}), (row['entry_id'], row['version'], row['values']))
                self.assertEqual([h['values']['count'] for h in row['history']], ['三次', '两次'])
                ref, = row['history'][-1]['source_refs']
                self.assertEqual((0, len(quote)), (ref['start_char'], ref['end_char']))

    async def test_withdrawn_report_cannot_correct_even_a_visible_entry(self):
        self.rows.append(dict(entry_id='line', version=1, values={'code':'三次'}, source_id='old'))
        self.work['_entry_targets'] = [['log', 'line', 1]]
        note = '，第三次是准备工作'
        for i, (text, quote, value) in enumerate((
                ('昨晚没有完成两次' + note, '完成两次', '两次'),
                ('昨晚只有两次，第三次不是准备工作', '昨晚只有两次', '两次'),
                ('昨晚只有两次，第三次是准备工作，请不要记录', '昨晚只有两次', '两次'),
                ('不要记录这次数据。我测了3次。', '我测了3次', '3次'),
                ('昨晚只有两次，但并未完成', '昨晚只有两次', '两次'),
                ('昨晚他完成两次' + note, '完成两次', '两次'),
                ('我准备完成两次' + note, '完成两次', '两次'),
                ('昨晚可能只有两次' + note, '只有两次', '两次'),
                ('昨晚只有两次' + note, '第三次', '三次'),
                ('昨晚只有两次' + note, '昨晚只有两次' + note, '三次'),
                ('昨晚只有2次，第3次是准备工作。', '昨晚只有2次，第3次是准备工作。', 3),
                ('昨晚只有两次，第三次是准备完成的', '昨晚只有两次', '两次'),
        )):
            with self.subTest(text=text, quote=quote):
                self.row.update(id=i+1, withdrawn=True, content=text, content_hash=message_hash(text))
                self.work['key'] = str(i)
                result = await self.execute(dict(RECORD, entry_id='line', expected_version=1,
                                                 quote=quote, values={'code':value}))
                self.assertTrue(result['unresolved'], result)
        self.service.apply.assert_not_called()
        self.assertEqual(self.effects(), [])

    async def test_model_sees_only_scoped_recent_entries_and_no_activity_evidence(self):
        import httpx
        from src.memory.v3.budget import BudgetLedger, Limits
        from src.memory.v3.decision import make_decider
        cfg = SimpleNamespace(get_active_llm_preset=lambda: dict(
            model='fixture', base_url='https://unit.invalid/v1', api_key='test'))
        app = SimpleNamespace(state=SimpleNamespace(config=cfg, memory_commitments=self.service))
        self.m._cfg = {}
        self.m.facts.get_recallable = lambda: []
        ledger = BudgetLedger(self.m.facts.path.parent / 'usage.db', Limits(), strict=False)
        send = Mock(return_value=httpx.Response(200, json={
            'choices':[{'message':{'content':'{"operations":[]}'}}],
            'usage':{'prompt_tokens':20, 'completion_tokens':5}}))
        self.rows.append(dict(entry_id='line', version=2, values={'code':'K3', 'extra':'private-field'},
                              source_id='internal-key'))
        self.work['state'] = {'activities': [{'id':'notice', 'content':'sample K4'}]}
        with patch('src.memory.v3.topics.directory', return_value=[]):
            decide = make_decider(self.m, {}, app, ledger, transport=httpx.MockTransport(send))
            await decide(self.work, {"reads":[dict(entry_page=1,commitment_id=TASK["id"])]})
        messages = json.loads(send.call_args.args[0].content)['messages']
        data = json.loads(messages[-1]['content'])
        self.assertIn('propose_tracking', messages[0]['content'])
        self.assertIn('expected_version', messages[0]['content'])
        self.assertEqual(data['mandates'][0]['recent_entries'],
                         [dict(entry_id='line', version=2, values={'code':'K3'})])
        self.assertNotIn('internal-key', str(data))
        self.assertTrue((await self.execute(dict(RECORD, evidence=['notice'])))['unresolved'])
        self.service.apply.assert_not_called()

    async def test_replayed_larger_quote_and_two_distinct_spans_on_real_file(self):
        from src.agent.workspace import WorkspaceStore
        from src.memory.v3.commitments import Commitments
        root = self.m.facts.path.parent
        self.service = Commitments(root, WorkspaceStore(root / 'workspaces'))
        owner = ('fixture', self.m.engine_version.profile_instance)
        spec = {k: TASK[k] for k in ('title', 'topic', 'instruction', 'fields')}
        proposal = dict(spec, op='propose_tracking', evidence=['r'], quote='sample K4')
        self.work['mandates'] = []
        result = await self.execute(proposal)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(self.service.active(*owner), [])
        task = self.service.transition(*owner, result['results'][0]['id'], 'approve', 1)
        self.work.update(key='records', mandates=[task])
        self.row.update(timestamp=1_600_000_000.)
        early = await self.execute(dict(RECORD, commitment_id=task['id'], version=task['version']))
        self.assertEqual(early['status'], 'conflict', early)
        self.assertEqual(self.service.preview(*owner, task['id'])['rows'], [])
        self.work['key'] = 'granted'
        text = 'First sample K4, second sample K4'
        self.row.update(id=9, timestamp=time(), content=text, content_hash=message_hash(text))
        order = dict(RECORD, commitment_id=task['id'], version=task['version'])
        first = dict(order, quote_start=text.index('sample'))
        second = dict(order, quote_start=text.rindex('sample'))
        with patch.object(self.service, 'preview', side_effect=OSError()):
            failed = await self.execute(second, first)
            self.assertEqual(failed['reason'], 'entry_unverified', failed)
        self.m.facts = Store(self.m.facts.path)
        self.work['key'] = 'overlap'
        saved, = self.service.preview(*owner, task['id'])['rows']
        source, = saved['history'][0]['source_refs']
        wider = 'First sample K4' if source['start_char'] == first['quote_start'] else 'second sample K4'
        uncertain = await self.execute(dict(order, quote=wider))
        self.assertTrue(uncertain['unresolved'], uncertain)
        self.assertEqual(len(self.service.preview(*owner, task['id'])['rows']), 1)
        self.work['key'] = 'granted'
        done = await self.execute()
        self.assertEqual(done['status'], 'completed', done)
        self.work['key'] = 'replay'
        replay = await self.execute(dict(order, quote='First sample K4'), second)
        self.assertEqual(replay['status'], 'completed', replay)
        view = self.service.preview(*owner, task['id'])
        self.assertEqual(len(view['rows']), 2)
        self.assertEqual(len({row['source_id'] for row in view['rows']}), 2)

    async def test_conflicting_duplicate_commands_do_not_select_a_winner(self):
        result = await self.execute(RECORD, dict(RECORD, values={'code':'sample'}))
        self.assertTrue(result['unresolved'], result)
        self.service.apply.assert_not_called()
        self.assertEqual(self.effects(), [])

    def test_revoked_source_suppresses_entire_prior_row_for_corrections(self):
        from src.memory.v3.decision import _recent_entries
        self.rows.append(dict(entry_id='line', version=1, values={'code':'K3'},
                              history=[dict(source_refs=[dict(source='single', id=3)])]))
        verify = Mock(return_value=set())
        tasks = [deepcopy(TASK)]
        _recent_entries(self.service, self.m.engine_version, tasks, verify, [dict(entry_page=1,commitment_id=TASK["id"])])
        self.assertEqual(tasks[0]['recent_entries'], [])
        verify.assert_called_once()

    async def test_existing_row_outside_shown_targets_cannot_be_guessed(self):
        self.rows.append(dict(entry_id='hidden', version=1, values={'code':'K3'}, source_id='old'))
        async def decide(page, context):
            page['_entry_targets'] = []
            return dict(operations=[dict(RECORD, entry_id='hidden', expected_version=1)])
        result = await runner.run(self.m, self.work, decide=decide, read=None, validate=lambda: True,
                                  commitments=self.service)
        self.assertTrue(result['unresolved'], result)
        self.service.apply.assert_not_called()

    async def test_no_target_list_means_no_correction_authority(self):
        self.rows.append(dict(entry_id='line', version=1, values={'code':'K3'}, source_id='old'))
        result = await self.execute(dict(RECORD, entry_id='line', expected_version=1))
        self.assertTrue(result['unresolved'], result)
        self.service.apply.assert_not_called()

    def test_release_stale_is_scoped_to_an_unconfirmed_reservation(self):
        intent = outbox.prepare(RECORD, self.work)
        other = outbox.prepare(dict(RECORD, quote='K4'), self.work)
        with self.m.facts.transaction() as db:
            outbox.init(db)
            outbox.reserve(db, intent)
            outbox.reserve(db, other)
            outbox.release_stale(db, dict(intent, values={'code':'sample'}))
            self.assertEqual(db.execute('SELECT count(*) FROM entry_receipts').fetchone()[0], 2)
            outbox.release_stale(db, intent)
            self.assertEqual(db.execute('SELECT count(*) FROM entry_receipts').fetchone()[0], 1)
            receipt = dict(status='recorded')
            outbox.confirm(db, other, receipt)
            outbox.release_stale(db, other)
            self.assertEqual(outbox.previous(db, other), receipt)
            self.assertTrue(db.in_transaction)

    async def test_superseded_write_recovers_lost_receipt_from_verified_history(self):
        from src.agent.workspace import WorkspaceStore
        from src.memory.v3.commitments import Commitments
        root = self.m.facts.path.parent
        self.service = Commitments(root, WorkspaceStore(root / 'workspaces'))
        owner = ('fixture', self.m.engine_version.profile_instance)
        task = self.service.create(*owner, {k: TASK[k] for k in ('title', 'topic', 'instruction', 'fields')})
        self.work['mandates'] = [task]
        self.row['timestamp'] = time()
        initial = await self.execute(dict(RECORD, commitment_id=task['id']))
        entry = initial['results'][0]['entry_id']

        async def correct(revision, code):
            text = 'Correction: ' + code
            self.row.update(id=8+revision, content=text, content_hash=message_hash(text), timestamp=time())
            self.work.update(key=code, _entry_targets=[[task['id'], entry, revision]])
            return await self.execute(dict(RECORD, commitment_id=task['id'], entry_id=entry,
                                           expected_version=revision, values={'code':code}, quote=text))

        apply_entry = self.service.apply
        def lose_receipt(*args):
            apply_entry(*args)
            raise OSError()

        with patch.object(self.service, 'apply', side_effect=lose_receipt):
            self.assertEqual((await correct(1, 'K5'))['reason'], 'entry_unverified')
        pending = deepcopy(self.work)
        self.assertEqual((await correct(2, 'K6'))['status'], 'completed')
        self.work = pending
        with patch.object(self.service, 'apply') as write:
            retry = await self.execute(RECORD)
            write.assert_not_called()
        self.assertEqual((retry['status'], retry['requests']), ('completed', 0), retry)
        self.assertEqual(retry['results'][0]['entry_version'], 2)
        with self.m.facts.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM entry_receipts WHERE receipt IS NULL').fetchone()[0], 0)
        row, = self.service.preview(*owner, task['id'])['rows']
        self.assertEqual([h['values']['code'] for h in row['history']], ['K4', 'K5', 'K6'])
        self.assertEqual((row['version'], row['values']), (3, {'code':'K6'}))
        self.assertEqual(self.effects().count('ack:K5'), 1)

    def test_stale_entry_requires_proof_the_source_was_never_applied(self):
        target = dict(RECORD, entry_id='line', expected_version=1)
        intent = outbox.prepare(target, self.work, [['log', 'line', 1]])
        admit = Mock(return_value=None)
        def attempt():
            return outbox.deliver(self.service, self.m.engine_version, self.work, intent, admit)
        self.rows.append(dict(entry_id='line', version=3, source_id='latest', history=[
            dict(version=1, source_id='original'), dict(version=2, source_id=intent['source_id']),
            dict(version=3, source_id='latest')]))
        with self.assertRaises(ValueError) as caught:
            attempt()
        self.assertNotIsInstance(caught.exception, outbox.StaleEntry)
        for values in ({'code':'K3'}, {'other':'K4'}, {'code':'K4', 'extra':1}):
            self.rows[0]['history'][1]['values'] = values
            with self.assertRaisesRegex(ValueError, 'entry_conflict'):
                attempt()
        self.rows[0]['history'][1]['values'] = intent['values']
        self.rows[0]['history'][1]['source_id'] = 'different'
        with self.assertRaises(outbox.StaleEntry):
            attempt()
        self.rows[0]['history'][1]['version'] = 3
        with self.assertRaises(ValueError) as caught:
            attempt()
        self.assertNotIsInstance(caught.exception, outbox.StaleEntry)
        self.rows[0]['history'][1]['version'] = 2
        self.rows[0]['entry_id'] = 'another'
        self.rows[0]['history'][1]['source_id'] = intent['source_id']
        with self.assertRaises(ValueError) as caught:
            attempt()
        self.assertNotIsInstance(caught.exception, outbox.StaleEntry)
        self.rows.clear()
        with self.assertRaises(outbox.StaleEntry):
            attempt()
        self.service.apply.assert_not_called()
        admit.assert_not_called()

    async def test_denied_source_cannot_be_booked_even_with_exact_quote(self):
        for i, (text, quote) in enumerate((
                ('我没跑3公里', '我没跑3公里'), ('我没跑3公里', '跑3公里'),
                ('小明观测了3次', '小明观测了3次'), ('小明观测了3次', '3次'),
                ('昨晚没观测3次', '观测3次'), ('我不跑3公里', '3公里'),
                ('队长昨天观测了3次', '观测了3次'), ('我看见别人观测了3次', '3次'),
                ('我看见小明观测了3次', '观测了3次'), ('甲组测量了3次', '3次'),
                ('小明说，我观测了3次', '我观测了3次'), ('Iris observed 3 times', '3 times'),
                ('队长巡查了3次', '巡查了3次'), ('小明游了3公里', '3公里'),
                ('小明骑行3公里', '小明骑行3公里'), ('小明骑行3公里', '3公里'),
                ('组长昨晚徒步3公里', '徒步3公里'),
                ('我看到队长巡查了3次', '3次'), ('小明：观测了3次', '观测了3次'),
                ('我观测了1次而队长观测了3次', '3次'),
        )):
            with self.subTest(text=text, quote=quote):
                self.row.update(id=i+1, no_record=True, content=text, content_hash=message_hash(text))
                self.work['key'] = str(i)
                result = await self.execute(dict(RECORD, quote=quote, values={'code':3}))
                self.assertTrue(result['unresolved'], result)
        self.service.apply.assert_not_called()
        self.assertEqual(self.effects(), [])

    async def test_first_person_and_implicit_activity_measurements_still_record(self):
        for i, text in enumerate(('我跑了3公里', '我观测了3次', '昨晚观测了3次', '今天80倍，看了3次',
                                  '我昨晚测量了3次', 'I observed 3 times', '我巡查了3次', '昨晚游了3公里',
                                  '我骑行3公里', '今天徒步3公里')):
            with self.subTest(text=text):
                self.rows.clear()
                self.row.update(id=i+1, content=text, content_hash=message_hash(text))
                self.work['key'] = str(i)
                result = await self.execute(dict(RECORD, quote=text, values={'code':3}))
                self.assertEqual(result['status'], 'completed', result)
                self.assertEqual(self.rows[0]['values'], {'code':3})

    async def test_model_skip_for_uncertain_or_unrelated_reports(self):
        for n, text in enumerate(('没有完成3次', '不是我完成3次', '她完成3次', '我同事完成3次',
                                  '我没有\n完成3次', '我推测完成3次', '我以为完成3次', '记录员说：完成3次',
                                  '我猜大概完成3次', '小林完成3次', '计划完成3次', '完成3次了吗？',
                                  'I did not finish 3', 'He did finish 3', 'I might finish 3')):
            self.row.update(id=n+1, content=text, content_hash=message_hash(text))
            self.work['key'] = str(n)
            result = await self.execute(dict(op='skip_tracking', commitment_id='log', version=1,
                                             reason='insufficient_evidence'))
            self.assertEqual(result['status'], 'completed', (text, result))
        self.service.apply.assert_not_called()

    async def test_verified_record_covers_only_its_task_then_skips_complete_the_page(self):
        others = [dict(TASK, id=str(i)) for i in range(9)]
        self.work['mandates'].extend(others)
        partial = await self.execute(RECORD)
        self.assertEqual(len(partial['unresolved']), 9)
        self.assertEqual(self.effects(), [])
        skips = [dict(op='skip_tracking', commitment_id=t['id'], version=1, reason='unrelated')
                 for t in others]
        done = await self.execute(*skips)
        self.assertEqual(done['status'], 'completed', done)
        self.assertEqual(self.effects(), ['ack:a'])
        self.service.apply.assert_called_once()

    async def test_no_write_on_contradictory_dispositions(self):
        skip = dict(op='skip_tracking', commitment_id='log', version=1, reason='unrelated')
        result = await self.execute(RECORD, skip)
        self.assertTrue(result['unresolved'], result)
        self.service.apply.assert_not_called()
        self.assertEqual(self.effects(), [])

    async def test_slice_rechecks_full_sentence_in_authorized_chat(self):
        from src.core.session import Session
        from src.memory.source_policy import SourcePolicy
        root = self.m.facts.path.parent
        session = Session('fixture', 'fixture', 'Fixture', str(root))
        self.addCleanup(session.shutdown)
        self.m._storage_root = str(root)
        self.m._profile_id = 'fixture'
        self.m._cfg = {}
        SourcePolicy(root, self.m.engine_version.profile_instance, profile_id='fixture')
        note = '，第四次是准备工作。'
        for i, (prefix, excerpt, suffix) in enumerate((
                ('我没有', '完成3次', ''), ('他', '完成3次', ''), ('我没有', '完成3次', note),
                ('他', '完成3次', note), ('我', '完成3次', ''), ('我', '完成3次', note),
                ('我没', '跑3公里', ''), ('小明', '观测了3次', ''), ('我', '观测了3次', ''), ('', '完整读数3次', ''))):
            self.rows.clear()
            self.service.apply.reset_mock()
            text = prefix + excerpt + suffix
            chat = session.conversation_store
            mid = chat.append('user', text)
            msg = chat.get_memory_source_message(mid)
            self.row.update(id=mid, timestamp=msg['timestamp'], content=excerpt,
                            start_char=len(prefix), end_char=len(prefix + excerpt), content_hash=message_hash(text))
            self.work['key'] = str(i)
            result = await self.execute(dict(RECORD, quote=excerpt, values={'code':3}))
            if prefix or suffix:
                self.assertTrue(result['unresolved'], result)
                self.service.apply.assert_not_called()
            else:
                self.assertEqual(result['status'], 'completed', result)
                self.service.apply.assert_called_once()
