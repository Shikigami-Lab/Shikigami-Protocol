import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from src.memory import v3
from src.memory.engine import EngineVersion
from src.memory.long_term_store import LongTermFact, fact_action_revision
from src.memory.v3.budget import BudgetDenied, BudgetLedger, Limits, Rates
from src.memory.v3.transport import SendError


class DecisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = BudgetLedger(Path(tmp.name) / 'usage.db', Limits(), strict=False)
        self.target = LongTermFact('Ceramic tile', id='f_tile')
        self.enterContext(patch("src.memory.v3.decision.write_candidates",
                                side_effect=lambda m, rows, q: ([f for f in rows if f.id == self.target.id], [])))
        self.in_transaction = False
        store = SimpleNamespace(transaction=self.transaction, get_recallable=lambda: [
            self.target, LongTermFact('unrelated marker')])
        self.m = SimpleNamespace(engine_version=EngineVersion('p', 'instance', 'v3', 'a'*32, 1),
                                 facts=store, _cfg={}, _global_memory_cfg={})
        topics = SimpleNamespace(directory=lambda db: [
            dict(id='t1', name='Ceramics', aliases=['Clay'], summary='long digest')])
        mock = patch('src.memory.v3.topics.directory', topics.directory)
        mock.start()
        self.addCleanup(mock.stop)
        self.profile = dict(display_name='Unit7', base_prompt='retired voice',
                            persona_evolved={'base_prompt': '{{char}} studies pigments'},
                            style_constraint='brief for {{user}}', code_expression_constraint='no emojis',
                            user_portrait={'content': 'Likes clouds'})
        self.active = dict(model='m', base_url='https://unit.invalid/v1', api_key='not-for-prompt')
        self.presets = {'native': dict(self.active, type='gemini', model='models/native-test')}
        cfg = SimpleNamespace(user_name='Visitor', llm_presets=self.presets,
                              get_active_llm_preset=lambda: self.active,
                              get_llm_preset=lambda key: self.presets.get(key, self.active))
        self.app = SimpleNamespace(state=SimpleNamespace(config=cfg))
        row = dict(source='group:batch', id=7, role='user', content='Ceramic tile is blue {{char}}',
                   timestamp=1893456000, reference='R7', content_hash='hidden-hash', start_char=12)
        self.work = dict(key='job', rows={'R7': row}, locale='en', reason='correct',
                         timezone='UTC', mandates=[], remaining=3)
        self.sent = []
        self.reply = '{"operations":[]}'

    @contextmanager
    def transaction(self):
        self.in_transaction = True
        try:
            yield None
        finally:
            self.in_transaction = False

    def capture(self, request):
        self.sent.append(request)
        if self.in_transaction:
            raise AssertionError('transaction held during send')
        if request.url.path.endswith(':generateContent'):
            return httpx.Response(200, json={'candidates': [{'content': {'parts': [{'text': self.reply}]}}]})
        return httpx.Response(200, json={'choices': [{'message': {'content': self.reply}}],
                                        'usage': {'prompt_tokens': 50, 'completion_tokens': 20}})

    def decide(self):
        from src.memory.v3.decision import make_decider
        return make_decider(self.m, self.profile, self.app, self.ledger,
                            transport=httpx.MockTransport(self.capture))

    async def test_character_only_page_cannot_request_portrait(self):
        self.work['rows']['R7']['role'] = 'assistant'
        self.reply = '{"operations":[],"cognition":["portrait","evolution"]}'
        result = await self.decide()(self.work, {})
        self.assertEqual(result['cognition'], ['evolution'])
        data = json.loads(json.loads(self.sent[0].content)['messages'][1]['content'])
        self.assertEqual(data['cognition_enabled'], ['evolution'])
        self.assertEqual(len(self.sent), 1)

    async def test_decision_correction_only_exposes_known_failure(self):
        self.reply = '{"operations":[]}'
        await self.decide()(self.work, {'last_error':'invalid_decision','raw':'sensitive reply'})
        data = json.loads(json.loads(self.sent[0].content)['messages'][1]['content'])
        self.assertEqual(data['context'], {'last_error':'invalid_decision'})
        self.assertEqual(len(self.sent), 1)

    def test_transport_accepts_optional_system_without_changing_single_prompt(self):
        from inspect import signature
        from src.memory.v3.transport import BudgetTransport
        self.assertIn('system', signature(BudgetTransport.generate).parameters)
        self.assertIsNone(signature(BudgetTransport.generate).parameters['system'].default)

    async def test_no_record_while_waiting_for_worker_blocks_actual_runner_dispatch(self):
        await self._queued_revocation('no_record')

    async def test_engine_switch_while_waiting_for_worker_blocks_dispatch(self):
        await self._queued_revocation('switch')

    async def test_expired_lease_while_waiting_for_worker_blocks_dispatch(self):
        await self._queued_revocation('expire')

    async def _queued_revocation(self, change):
        from src.memory.source_policy import SourcePolicy
        from src.memory.v3 import runner

        policy = SourcePolicy(self.ledger.path.parent, profile_id='p')
        source = self.work['rows']['R7']['source']
        rights = policy.stream_versions([source])
        db = self.enterContext(closing(sqlite3.connect(':memory:')))
        db.row_factory = sqlite3.Row
        self.m.facts.transaction = lambda: db
        self.work['authorization'] = rights
        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(max_workers=1)
        loop.set_default_executor(pool)
        release = threading.Event()
        blocker = loop.run_in_executor(None, release.wait, 10)
        queued = asyncio.Event()
        submit = pool.submit

        def observe_submit(*args, **kwargs):
            future = submit(*args, **kwargs)
            queued.set()
            return future

        try:
            with patch.object(pool, 'submit', observe_submit):
                task = asyncio.create_task(runner.run(
                    self.m, self.work, decide=self.decide(), read=lambda q: {},
                    validate=lambda: policy.stream_versions([source]) == rights))
                await asyncio.wait_for(queued.wait(), 5)
                self.assertFalse(blocker.done())
                self.assertEqual(self.ledger.rows(), [])
                if change == 'no_record':
                    policy.restrict(source, 7, 'no_record')
                elif change == 'switch':
                    self.m.engine_version = EngineVersion('p', 'instance', 'v3', 'b'*32, 2)
                else:
                    db.execute('UPDATE runner_lease SET expires=0')
        finally:
            release.set()
        await blocker
        result = await asyncio.wait_for(task, 5)
        self.assertEqual(self.sent, [])
        self.assertEqual((result['status'], result['reason']), ('conflict', 'scope_changed'))
        self.assertEqual([row['state'] for row in self.ledger.rows()], ['released'])

    async def test_admission_after_ledger_io_on_original_loop_and_no_charge_on_denial(self):
        self.ledger.strict = True
        self.ledger.limits = Limits(global_calls=1, global_cost=20000)
        self.active["max_tokens"] = 7500
        self.app.state.memory_rate_policy = lambda **kw: (Rates(1, 1), 10000)
        db = self.enterContext(closing(sqlite3.connect(':memory:')))
        loop = asyncio.get_running_loop()
        checks = []
        allowed = True
        start = self.ledger.start

        def revoke_after_start(key):
            nonlocal allowed
            start(key)
            allowed = False

        def admit():
            db.execute('SELECT 1')  # SQLite enforces the original thread.
            checks.append((asyncio.get_running_loop(), allowed))
            return allowed

        self.work['_admit_send'] = admit
        decide = self.decide()
        with patch.object(self.ledger, 'start', revoke_after_start):
            with self.assertRaises(PermissionError):
                await decide(self.work, {})
        self.assertEqual(checks, [(loop, False)])
        self.assertEqual(self.sent, [])
        row, = self.ledger.rows()
        self.assertEqual((row['state'], row['cost'], row['receipt_id']), ('released', None, None))
        allowed = True
        await decide(self.work, {})
        self.assertEqual(checks[-1], (loop, True))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([row['state'] for row in self.ledger.rows()], ['released', 'settled'])

    async def test_admission_error_is_permission_denied_without_provider_attempt(self):
        def broken():
            raise RuntimeError('internal authorization details')

        for callback in (broken, lambda: None, lambda: 1):
            self.work['_admit_send'] = callback
            with self.assertRaises(PermissionError) as caught:
                await self.decide()(self.work, {})
            self.assertNotIn('internal authorization details', str(caught.exception))
        self.assertEqual(self.sent, [])
        self.assertEqual([row['state'] for row in self.ledger.rows()], ['released'] * 3)

    async def test_permission_error_inside_http_keeps_unknown_risk(self):
        def fail(request):
            self.sent.append(request)
            raise PermissionError('transport failure')

        self.capture = fail
        self.work['_admit_send'] = lambda: True
        with self.assertRaises(SendError):
            await self.decide()(self.work, {})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([row['state'] for row in self.ledger.rows()], ['unknown'])

    async def test_versioned_store_requires_runner_admission(self):
        self.m.facts.version = self.m.engine_version
        self.enterContext(patch('src.memory.v3.visibility.authorized', return_value=[]))
        self.enterContext(patch.object(v3.topics, 'directory', return_value=[]))
        with self.assertRaises(PermissionError):
            await self.decide()(self.work, {})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger.rows(), [])

    async def test_two_behavior_templates_and_fixed_record_contract(self):
        from src.memory.v3.decision import _system
        from datetime import datetime
        self.profile["memory_config"]={"v3_prompts":{
            "management":{"zh":"仅中文管理","en":"English management"},
            "mandates":{"zh":"中文委托","en":"English tracking"}}}
        for lang,own,tracking,other in (("zh","仅中文管理","中文委托","English management"),
                                       ("en","English management","English tracking","仅中文管理")):
            for enabled,records in [(True,[]),(False,[{"id":"x"}]),(True,[{"id":"x"}])]:
                work=dict(locale=lang,tracking_enabled=enabled,mandates=records)
                _,s=_system(self.m,self.profile,self.app,work,datetime.now())
                self.assertIn(own,s)
                self.assertNotIn(other,s)
                self.assertIn("expected_revision",s)
                self.assertIn("maintenance.compare_ids",s)
                for needle in (tracking,"skip_tracking","entry_page","next_read","expected_version"):
                    self.assertEqual(needle in s,bool(enabled and records))
                if not enabled:
                    self.assertNotIn("propose_tracking",s)

    async def test_management_frames_and_runner_roundtrip(self):
        reads = [dict(name=name, query='tile') for name in
                 ('history_search', 'memory_search', 'topic_read', 'timeline')]
        op = dict(op='update', id='f_tile', expected_revision=fact_action_revision(self.target),
                  content='Blue ceramic tile', evidence=['R7'], quote='tile is blue', resolves='err1')
        answer = {'operations': [op], 'reads': reads, 'continue': True, 'remaining': ['check date']}
        self.reply = json.dumps(answer)
        context = dict(results=[], unresolved=[dict(operation_id='err1')], reads=[dict(items=['prior'])],
                       remaining='verify color')
        self.assertEqual(await self.decide()(self.work, context), answer)
        self.assertEqual(len(self.sent), 1)
        body = json.loads(self.sent[0].content)
        system, user = body['messages']
        self.assertEqual((system['role'], user['role']), ('system', 'user'))
        self.assertEqual(system['content'].count('Unit7 studies pigments'), 1)
        for phrase in ('brief for Visitor', 'no emojis', 'expected_revision', 'quote_start',
                       'member_revisions', 'target_revision', 'unconfirmed', 'resolves',
                       *(r['name'] for r in reads)):
            self.assertIn(phrase, system['content'])
        for private in ('hidden-hash', 'not-for-prompt', 'retired voice', 'unrelated marker', 'long digest'):
            self.assertNotIn(private, str(body))
        self.assertNotIn('tile is blue', system['content'])
        data = json.loads(user['content'])
        self.assertIn('tile is blue {{char}}', data['rows']['R7']['content'])
        self.assertEqual(data['rows']['R7']['local_time'], '2030-01-01T00:00:00+00:00')
        self.assertEqual(data['rows']['R7']['source'], 'group:batch')
        self.assertEqual(data['rows']['R7']['role'], 'user')
        self.assertEqual(data['candidates'][0]['revision'], op['expected_revision'])
        self.assertTrue(data['candidates'][0]['protected'])  # manual record
        self.assertEqual(data['topics'][0]['aliases'], ['Clay'])
        self.assertEqual(data['portrait'], 'Likes clouds')
        self.assertEqual(data['context'], context)
        self.assertEqual(self.work['visible_ids'], ['f_tile'])
        entry, = self.ledger.rows(job_id='job')
        self.assertEqual((entry['model'], entry['input_tokens'], entry['cost']), ('m', 50, None))
        self.assertGreater(entry['parts']['source'], 0)
        self.assertEqual(entry['attempt_id'], self.sent[0].headers['x-attempt-id'])

    async def test_native_zh_overrides_and_optional_sections(self):
        self.m._cfg['extraction_llm_preset'] = 'native'
        self.work.update(locale='zh', reason='auto')
        self.m._global_memory_cfg['v3_prompts'] = dict(management='全局规则', write='全局写入',
                                                       maintenance='专项整理')
        self.profile['memory_config'] = dict(v3_prompts=dict(management=' ', write='角色写入'))
        decide = self.decide()
        self.assertEqual((await decide(self.work, {}))['operations'], [])
        first = self.work['template_version']
        self.work.update(sections=['maintenance'], mandates=[dict(id='a', name='清单', path='hidden-path')])
        await decide(self.work, {})
        self.assertNotEqual(first, self.work['template_version'])
        self.assertEqual(self.sent[0].url.path, '/v1/models/native-test:generateContent')
        bodies = [json.loads(r.content) for r in self.sent]
        systems = [b['systemInstruction']['parts'][0]['text'] for b in bodies]
        for piece in ('全局规则', '角色写入', '证据', 'operations', 'quote', 'history_search'):
            self.assertIn(piece, systems[0])
        self.assertNotIn('全局写入', systems[0])
        self.assertIn('专项整理', systems[0])
        self.assertIn('专项整理', systems[1])
        self.assertIn('清单', bodies[1]['contents'][0]['parts'][0]['text'])
        self.assertNotIn('hidden-path', str(bodies))

    async def test_no_fallback_or_unpriced_strict_send(self):
        for name in ('__none__', 'missing'):
            self.m._cfg['extraction_llm_preset'] = name
            with self.assertRaises(BudgetDenied):
                await self.decide()(self.work, {})
        self.m._cfg.clear()
        self.ledger.strict = True
        with self.assertRaises(BudgetDenied):
            await self.decide()(self.work, {})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger.rows(), [])

    async def test_host_prices_exact_frames_and_reserves_before_dispatch(self):
        seen = []

        def policy(*, model, provider, url, system, prompt, output_bound):
            seen.append((model, provider, url, system, prompt, output_bound))
            return Rates(2, 3), 12345

        self.active['max_tokens'] = 200
        self.ledger.strict = True
        self.ledger.limits = Limits(global_cost=25290)
        self.app.state.memory_rate_policy = policy
        decide = self.decide()
        await decide(self.work, {})
        req, = self.sent
        system, user = json.loads(req.content)['messages']
        self.assertEqual(seen, [('m', 'openai', str(req.url), system['content'], user['content'], 200)])
        entry, = self.ledger.rows()
        self.assertEqual((entry['input_bound'], entry['reserved_cost'], entry['cost']), (12345, 25290, 160))
        with self.assertRaises(BudgetDenied):
            await decide(self.work, {})
        self.assertEqual(len(self.sent), 1)

    async def test_strict_rejects_profile_policy_and_invalid_bounds(self):
        self.ledger.strict = True
        self.profile['memory_rate_policy'] = lambda **kw: (Rates(1, 2), 12345)
        self.m._cfg.update(self.profile)
        decide = self.decide()
        for policy in (None, lambda **kw: (Rates(1, 2), None), lambda **kw: (None, 100),
                       lambda **kw: 1 / 0):
            self.app.state.memory_rate_policy = policy
            with self.assertRaises(BudgetDenied):
                await decide(self.work, {})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger.rows(), [])

    async def test_count_only_http_loopback_never_follows_redirects(self):
        decide = self.decide()
        for addr in ('127.0.0.1', '[::1]', 'localhost'):
            self.active['base_url'] = 'http://' + addr + ':9012/v1'
            await decide(self.work, {})
        self.assertEqual(len(self.sent), 3)

        def redirect(request):
            self.sent.append(request)
            return httpx.Response(307, headers={'Location': 'https://other.invalid/'})

        self.capture = redirect
        with self.assertRaises(SendError):
            await self.decide()(self.work, {})
        self.assertEqual(len(self.sent), 4)
        self.assertEqual(self.ledger.rows()[-1]['error'], 'http_307')

    async def test_cleartext_denied_outside_loopback_or_with_cost_cap(self):
        for addr in ('unit.invalid', '192.0.2.1', '127.0.0.1.invalid', '127.0.0.1@unit.invalid',
                     'localhost.invalid', '0.0.0.0', '[::]'):
            self.active['base_url'] = 'http://' + addr
            with self.assertRaises(BudgetDenied):
                await self.decide()(self.work, {})
        self.ledger.strict = True
        self.app.state.memory_rate_policy = lambda **kw: (Rates(2, 3), 12345)
        self.active['base_url'] = 'http://127.0.0.1'
        with self.assertRaises(BudgetDenied):
            await self.decide()(self.work, {})
        self.assertEqual(self.sent, [])

    async def test_scope_and_source_time_are_preserved(self):
        self.work['rows']['R7'].update(timezone='UTC', foreign_speaker=True, role='assistant')
        self.work['mandates'] = [dict(id='a', field='color', version=1)]
        self.profile['user_portrait_config'] = {'enabled': False}
        await self.decide()(self.work, {})
        data = json.loads(json.loads(self.sent[0].content)['messages'][1]['content'])
        self.assertTrue(data['rows']['R7']['foreign_speaker'])
        self.assertEqual(data['rows']['R7']['timezone'], 'UTC')
        self.assertEqual(data['mandates'], self.work['mandates'])
        self.assertFalse(data['portrait'])

    async def test_excluded_source_never_sent(self):
        self.work['rows']['R7']['withdrawn'] = True
        with self.assertRaises(ValueError):
            await self.decide()(self.work, {})
        self.assertEqual(self.sent, [])

    async def test_versioned_store_filters_topics_candidates_and_stale_read_results(self):
        # This store stub has no generation DB. Real effective cards are
        # exercised by the host/prompt integration suite.
        self.enterContext(patch('src.memory.v3.cognition.effective', side_effect=lambda m, p:p))
        self.m.facts.version = self.m.engine_version
        self.work['_admit_send'] = lambda: True
        hidden = LongTermFact('Ceramic restricted detail', id='f_hidden')
        past = LongTermFact('Ceramic summarized detail', id='f_past', archived=True,
                            archive_reason='consolidated')
        self.m.facts.get_recallable = lambda: [hidden, self.target]

        def authorized(manager, *, active=False):
            self.assertIs(manager, self.m)
            self.assertFalse(self.in_transaction)
            return [self.target] if active else [self.target, past]

        def directory(db, *, facts=None):
            return [dict(id=f.id, name='topic-' + f.id) for f in
                    (facts if facts is not None else [hidden, self.target, past])]

        self.enterContext(patch.object(v3, 'visibility', SimpleNamespace(authorized=authorized), create=True))
        self.enterContext(patch.object(v3.topics, 'directory', directory))
        decide = self.decide()
        await decide(self.work, {})
        data = json.loads(json.loads(self.sent[0].content)['messages'][1]['content'])
        self.assertNotIn('hidden', str(data))
        self.assertNotIn('restricted detail', str(data))
        self.assertNotIn('summarized detail', str(data))
        self.assertIn('topic-f_past', str(data['topics']))
        self.assertEqual(self.work['visible_ids'], [self.target.id])
        allowed = [
            dict(visible_ids=[self.target.id], items=[dict(id=self.target.id,
                 revision=fact_action_revision(self.target), content=self.target.content)]),
            dict(visible_ids=[past.id], items=[dict(id=past.id, revision=fact_action_revision(past),
                                                    content=past.content, date='2030-01-01')]),
            dict(visible_ids=[], items=[dict(id=past.id, name='topic-f_past')]),
            dict(visible_ids=[], items=[dict(role='user', content='Earlier sample')])]
        await decide(self.work, {'reads': allowed})
        data = json.loads(json.loads(self.sent[-1].content)['messages'][1]['content'])
        self.assertEqual(data['context']['reads'], allowed)
        for read in (dict(visible_ids=[hidden.id], items=[dict(id=hidden.id, content=hidden.content)]),
                     dict(visible_ids=[self.target.id], items=[dict(id=self.target.id, revision='old')]),
                     dict(visible_ids=[], items=[dict(id=past.id, name='topic-f_past', summary='stale')]),
                     dict(visible_ids=[], items=[dict(id=hidden.id, name='topic-f_hidden')])):
            with self.assertRaises(ValueError):
                await decide(self.work, {'reads': [read]})
        self.assertEqual(len(self.sent), 2)

    async def test_invalid_output_bound_or_empty_page_never_sent(self):
        self.active['max_tokens'] = 0
        with self.assertRaises(BudgetDenied):
            await self.decide()(self.work, {})
        self.active['max_tokens'] = 100
        self.work['rows'] = {}
        self.assertEqual((await self.decide()(self.work, {}))['operations'], [])
        self.assertEqual(self.sent, [])

    async def test_invalid_decisions_cannot_ack_or_dispatch_external_tools(self):
        decide = self.decide()
        for self.reply in ('broken', '{}', '{"operations":{},"reads":[]}', '{"operations":[null]}',
                           '{"operations":[],"continue":"false"}', '{"operations":[],"operations":[]}',
                           '{"operations":[],"reads":[{"name":"shell","query":"x"}]}',
                           '{"operations":[],"reads":[{"name":"timeline","path":"x"}]}'):
            with self.assertRaises(ValueError):
                await decide(self.work, {})
        self.assertEqual(len(self.sent), 8)


class PromptExamples(unittest.TestCase):
    def test_both_example_commands_are_accepted_as_plans(self):
        from src.config.prompt_loader import get_prompt
        from src.memory.extraction_batches import message_hash
        from src.memory.v3 import operations, store, topics

        db = self.enterContext(closing(sqlite3.connect(':memory:')))
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        store._init(db, EngineVersion('p', 'a'*32, 'v3', 'b'*32, 1))
        topics.init(db)
        operations.init(db)
        for locale in ('en', 'zh'):
            protocol = get_prompt('memory_v3.protocol', locale=locale)
            start = protocol.index('{"op":"add"')
            op, _ = json.JSONDecoder().raw_decode(protocol[start:])
            source = protocol.split('“')[1].split('”')[0]
            ref, = op["evidence"]
            stream, mid = ref.split(":")
            row = dict(source=stream, id=int(mid), reference=ref, content=source, role='user',
                       timestamp=1893456000, content_hash=message_hash(source))
            receipt, = operations.apply(db, [op], {ref: row})
            self.assertEqual(receipt['status'], 'applied', receipt)
        self.assertEqual([f.event_status for f in store.load_facts(db)], ['planned', 'planned'])
