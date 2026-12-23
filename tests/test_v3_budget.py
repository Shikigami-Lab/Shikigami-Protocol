import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from unittest.mock import patch

import httpx

from src.memory.v3.budget import BudgetDenied, BudgetLedger, Call, Limits, Rates, Usage
from src.memory.v3.transport import BudgetTransport, SendError
from src.usage import recorder
from src.usage.store import UsageStore


def call(key, profile='p', purpose='migration', **kw):
    params = dict(input_bound=10, output_bound=5, rates=Rates(2, 4, cached=1, reasoning=6))
    return Call(profile, 'job', purpose, 'm', attempt_id=key, **(params | kw))


def reply(**kw):
    return httpx.Response(200, json={
        'choices': [{'message': {'content': 'answer'}}],
        'usage': {'prompt_tokens': 8, 'prompt_tokens_details': {'cached_tokens': 3},
                  'completion_tokens': 4, 'completion_tokens_details': {'reasoning_tokens': 2},
                  'total_tokens': 12}, **kw})


class BrokenStream(httpx.SyncByteStream):
    def __iter__(self):
        yield b'{"usage":'
        raise httpx.ReadError('synthetic detail')


class BudgetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'host.db'
        self.day = '2030-01-01'
        self.sent = []
        self.handler = lambda req: reply()
        self.open(Limits(global_calls=1))

    def open(self, limits, **kw):
        self.ledger = BudgetLedger(self.path, limits, day=lambda: self.day, **kw)
        self.client = BudgetTransport(self.ledger, transport=httpx.MockTransport(self.capture))

    def capture(self, request):
        self.sent.append(request)
        return self.handler(request)

    def send(self, item, provider='openai', client=None):
        return (client or self.client).generate(
            item, provider=provider, url='https://unit.invalid/generate', api_key='secret', prompt='input')

    def test_wire_limits_follow_only_the_preset(self):
        self.open(Limits(global_calls=4), strict=False)
        for provider in ('openai','gemini'):
            if provider == 'gemini':
                self.handler = lambda req: httpx.Response(200,json={
                    'candidates':[{'content':{'parts':[{'text':'answer'}]}}],
                    'usageMetadata':{'promptTokenCount':8,'candidatesTokenCount':4}})
            for bound in (None, 65536):
                self.send(call(provider+str(bound),output_bound=bound),provider)
                payload = json.loads(self.sent[-1].content)
                limits = {k:v for k,v in payload.get('generationConfig',payload).items()
                          if k in ('maxOutputTokens','max_completion_tokens','max_tokens')}
                field = 'maxOutputTokens' if provider == 'gemini' else 'max_completion_tokens'
                self.assertEqual(limits, {} if bound is None else {field:bound})
        with self.assertRaises(BudgetDenied):
            self.send(call('fifth',output_bound=None))
        self.assertEqual(len(self.sent),4)

    def test_commit_before_http_and_dropped_display_statistics(self):
        seen = []
        def observe(req):
            seen.extend(self.ledger.rows())
            return reply(id='r')
        self.handler = observe
        sink = UsageStore.__new__(UsageStore)
        sink.dropped, sink.queue = 0, Queue(1)
        sink.queue.put(None)
        with patch.object(recorder, 'sink', sink):
            result = self.send(call('a', purpose='address_refresh', parts={'source': 7}))
            with self.assertRaises(BudgetDenied):
                self.send(call('b', purpose='daily'))
        self.assertEqual((len(self.sent), sink.dropped), (1, 1))
        self.assertEqual((seen[0]['state'], seen[0]['reserved_cost']), ('sending', 50))
        self.assertEqual(result.text, 'answer')
        self.assertEqual(self.sent[0].headers['x-attempt-id'], result.attempt_id)
        self.assertEqual(json.loads(self.sent[0].content)['max_completion_tokens'], 5)
        row, = self.ledger.rows()
        self.assertEqual((row['state'], row['cost'], row['parts']), ('settled', 33, {'source': 7}))
        self.assertNotIn('answer', str(row))
        self.assertNotIn('secret', str(row))

    def test_native_thoughts_are_additional_and_not_returned(self):
        self.handler = lambda req: httpx.Response(200, json={
            'candidates': [{'content': {'parts': [{'thought': True, 'text': 'hidden'}, {'text': 'ok'}]}}],
            'usageMetadata': {'promptTokenCount': 8, 'cachedContentTokenCount': 3,
                              'candidatesTokenCount': 2, 'thoughtsTokenCount': 2, 'totalTokenCount': 12}})
        result = self.send(call('g', purpose='evolution', retry=1), 'gemini')
        req, = self.sent
        self.assertEqual(req.headers['x-goog-api-key'], 'secret')
        self.assertEqual(json.loads(req.content)['generationConfig']['maxOutputTokens'], 5)
        self.assertEqual(result.text, 'ok')
        row, = self.ledger.rows()
        self.assertEqual((row['retry'], row['cost'], row['reasoning_tokens']), (1, 33, 2))
        with self.assertRaises(BudgetDenied):
            self.send(call('retry', purpose='evolution', retry=2))
        self.assertEqual(len(self.sent), 1)

    def test_embedding_shares_generation_limit(self):
        self.handler = lambda req: httpx.Response(200, json={
            'data': [{'index': 0, 'embedding': [1, 2]}], 'usage': {'prompt_tokens': 6, 'total_tokens': 6}})
        result = self.client.embed(call('v', purpose='vector', output_bound=0),
                                   provider='openai', url='https://unit.invalid/embed', api_key='k', texts=['x'])
        self.assertEqual(result.vectors, [[1, 2]])
        row, = self.ledger.rows()
        self.assertEqual((row['vector_tokens'], row['cost'], row['input_tokens']), (6, 12, 0))
        with self.assertRaises(BudgetDenied):
            self.send(call('a', 'other'))
        self.assertEqual(len(self.sent), 1)

    def embed_cached(self, key, **fields):
        self.handler = lambda req: httpx.Response(200, json={
            'data': [{'index': 0, 'embedding': [1, 2]}],
            'usage': {'prompt_tokens': 10, 'total_tokens': 10, **fields}})
        item = call(key, purpose='vector', output_bound=0, rates=Rates(1, 0, cached=2))
        return self.client.embed(item, provider='openai', url='https://unit.invalid/embed',
                                 api_key='k', texts=['x'])

    def test_embedding_cache_premium_cannot_bypass_hard_budget(self):
        self.open(Limits(global_cost=30))
        self.embed_cached('first', prompt_tokens_details={'cached_tokens': 10})
        with self.assertRaises(BudgetDenied):
            self.embed_cached('second', prompt_tokens_details={'cached_tokens': 10})
        self.assertEqual(len(self.sent), 1)
        row, = self.ledger.rows()
        self.assertEqual((row['reserved_cost'], row['cost'], row['cached_tokens'],
                          row['vector_tokens'], row['input_tokens']), (20, 20, 10, 10, 0))

    def test_embedding_cache_alias_partial_and_invalid_counts(self):
        self.open(Limits(global_cost=40))
        self.embed_cached('partial', prompt_cache_hit_tokens=4)
        with self.assertRaises(SendError):
            self.embed_cached('invalid', prompt_tokens_details={'cached_tokens': 11})
        partial, invalid = self.ledger.rows()
        self.assertEqual((partial['cost'], partial['cached_tokens']), (14, 4))
        self.assertEqual((invalid['state'], invalid['cost'], invalid['reserved_cost']), ('unknown', None, 20))

    def test_missing_premium_cache_split_retains_risk_until_receipt(self):
        self.open(Limits(global_cost=30))
        self.assertEqual(self.embed_cached('a').state, 'unknown')
        with self.assertRaises(BudgetDenied):
            self.embed_cached('b')
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.ledger.settle('a', 'late', Usage(vector_tokens=10, cached_tokens=8)))
        self.assertEqual(self.ledger.rows()[0]['cost'], 18)

    def test_strict_preflight_no_http(self):
        self.open(Limits(global_cost=50000))
        for kw in (dict(rates=None), dict(input_bound=None), dict(output_bound=None),
                   dict(output_bound=0), dict(rates=Rates(2, -1)), dict(input_bound=True),
                   dict(parts={'source': 'raw'})):
            with self.subTest(kw=kw), self.assertRaises(BudgetDenied):
                self.send(call('a', **kw))
        self.open(Limits(global_cost=49))
        with self.assertRaises(BudgetDenied):
            self.send(call('b'))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger.rows(), [])

    def test_transaction_failure_never_dispatches(self):
        db = sqlite3.connect(self.path)
        try:
            db.execute("CREATE TRIGGER deny BEFORE UPDATE ON attempts BEGIN SELECT RAISE(ABORT,'stop'); END")
        finally:
            db.close()
        with self.assertRaises(BudgetDenied):
            self.send(call('a'))
        self.assertEqual(self.sent, [])

    def test_missing_or_empty_ledger_cannot_restart_the_budget(self):
        for replacement in ('missing', 'zero', 'empty_ledger', 'old_empty_copy'):
            with self.subTest(replacement=replacement):
                self.path = self.path.with_name(replacement + '.db')
                self.open(Limits(global_calls=1))
                empty = self.path.read_bytes()
                self.sent.clear()
                self.send(call('first'))
                original = self.path.with_suffix('.saved')
                self.path.rename(original)
                if replacement == 'zero':
                    self.path.touch()
                elif replacement == 'empty_ledger':
                    other = self.path.with_suffix('.other')
                    BudgetLedger(other, Limits(global_calls=1))
                    self.path.write_bytes(other.read_bytes())
                elif replacement == 'old_empty_copy':
                    self.path.write_bytes(empty)
                with self.assertRaises(BudgetDenied):
                    self.open(Limits(global_calls=1))
                    self.send(call('second'))
                self.assertEqual(len(self.sent), 1)
                if replacement == 'missing':
                    self.assertFalse(self.path.exists())
                original.replace(self.path)
                self.open(Limits(global_calls=1))
                with self.assertRaises(BudgetDenied):
                    self.send(call('third'))
                self.assertEqual([r['attempt_id'] for r in self.ledger.rows()], ['first'])

    def test_open_ledger_must_not_create_missing_file(self):
        self.send(call('first'))
        self.path.rename(self.path.with_suffix('.saved'))
        with self.assertRaises(BudgetDenied):
            self.send(call('second'))
        self.assertFalse(self.path.exists())
        self.assertEqual(len(self.sent), 1)

    def test_nonempty_rollback_before_first_or_later_dispatch_never_reopens_quota(self):
        for already_sent in (0, 1):
            with self.subTest(already_sent=already_sent):
                self.path = self.path.with_name(f'rollback{already_sent}.db')
                limits = Limits(global_calls=already_sent + 1)
                self.open(limits)
                self.sent.clear()
                self.ledger.reserve(call('unused'), 'openai')
                self.ledger.release('unused')
                if already_sent:
                    self.send(call('prior'))
                stale = self.path.read_bytes()
                self.send(call('last'))
                current = self.path.read_bytes()
                self.path.write_bytes(stale)
                with self.assertRaises(BudgetDenied):
                    self.open(limits)
                    self.send(call('extra'))
                self.assertEqual(len(self.sent), already_sent + 1)
                self.path.write_bytes(current)
                self.open(limits)
                self.assertEqual(self.ledger.rows()[-1]['attempt_id'], 'last')

    def test_rollback_to_reserved_copy_of_same_attempt_is_blocked(self):
        self.ledger.reserve(call('a'), 'openai')
        stale = self.path.read_bytes()
        self.ledger.start('a')
        self.path.write_bytes(stale)
        with self.assertRaises(BudgetDenied):
            self.ledger.start('a')

    def test_dispatch_marker_sync_failure_blocks_http_and_reopen(self):
        with patch('src.memory.v3.budget.os.fsync', side_effect=OSError):
            with self.assertRaises(BudgetDenied):
                self.send(call('a'))
        with self.assertRaises(BudgetDenied):
            self.open(Limits(global_calls=1))
        self.assertEqual(self.sent, [])

    def test_missing_marker_blocks_existing_handle_and_restart(self):
        self.ledger.marker.rename(self.path.with_suffix('.saved'))
        with self.assertRaises(BudgetDenied):
            self.send(call('first'))
        with self.assertRaises(BudgetDenied):
            self.open(Limits(global_calls=1))
        self.assertFalse(self.ledger.marker.exists())
        self.assertEqual(self.sent, [])

    def test_host_ledger_still_passes_scoped_recovery_snapshot(self):
        from contextlib import closing
        from types import SimpleNamespace
        from src.memory.recovery import _snapshot
        self.open(Limits(global_calls=2))
        self.send(call('a'))
        self.send(call('b', 'q'))
        with closing(sqlite3.connect(self.path)) as db:
            info = _snapshot(db, 'budget', SimpleNamespace(profile_id='p'), self.path.with_suffix('.copy'))
        self.assertEqual(info['rows']['attempts'], 1)
        with closing(sqlite3.connect(self.path.with_suffix('.copy'))) as scoped:
            self.assertEqual(scoped.execute('SELECT attempt_id FROM response_shapes').fetchall(), [('a',)])
        self.assertEqual(len(self.ledger.rows()), 2)

    def test_unknown_model_evidence_survives_restart_and_cannot_be_overridden(self):
        for reason, model in [('model_mismatch', 'other'), ('timeout', 'other'),
                              ('model_mismatch', None)]:
            with self.subTest(reason=reason, model=model):
                self.path = self.path.with_name(f'{reason}-{model}.db')
                limits = Limits(global_cost=60)
                self.open(limits)
                self.ledger.reserve(call('a'), 'openai')
                self.ledger.start('a')
                self.ledger.unknown('a', reason, 1, actual_model=model)
                self.open(limits)
                for reported in (None, 'm', 'other'):
                    with self.assertRaises(BudgetDenied):
                        self.ledger.settle('a', 'r', Usage(input_tokens=1), actual_model=reported)
                row, = self.ledger.rows()
                self.assertEqual((row['state'], row['actual_model'], row['cost'], row['reserved_cost']),
                                 ('unknown', model, None, 50))
                with self.assertRaises(BudgetDenied):
                    self.send(call('b'))
        self.assertEqual(self.sent, [])

    def test_wrong_model_from_http_blocks_late_receipt_across_days(self):
        self.handler = lambda req: reply(model='other')
        with self.assertRaises(SendError):
            self.send(call('a'))
        self.day = '2030-01-02'
        self.open(Limits(global_cost=60))
        with self.assertRaises(BudgetDenied):
            self.ledger.settle('a', 'r', Usage(input_tokens=1), actual_model='m')
        with self.assertRaises(BudgetDenied):
            self.send(call('b'))
        self.assertEqual(len(self.sent), 1)

    def test_model_conflict_first_reported_by_late_receipt_is_sticky(self):
        self.ledger.reserve(call('a'), 'openai')
        self.ledger.start('a')
        self.ledger.unknown('a', 'timeout', 1)
        with self.assertRaises(BudgetDenied):
            self.ledger.settle('a', 'r', Usage(input_tokens=1), actual_model='other')
        self.open(Limits(global_calls=1))
        with self.assertRaises(BudgetDenied):
            self.ledger.settle('a', 'r', Usage(input_tokens=1))
        row, = self.ledger.rows()
        self.assertEqual((row['state'], row['actual_model'], row['cost']), ('unknown', 'other', None))

    def test_same_model_prefix_still_allows_reconciliation(self):
        self.ledger.reserve(call('a'), 'gemini')
        self.ledger.start('a')
        self.ledger.unknown('a', 'timeout', 1, actual_model='models/m')
        self.assertTrue(self.ledger.settle('a', 'r', Usage(input_tokens=1), actual_model='m'))
        self.assertEqual(self.ledger.rows()[0]['cost'], 2)

    def test_atomic_across_workers_profiles_and_new_day(self):
        limits = Limits(profile_cost=82, global_cost=115)
        self.open(limits)
        self.send(call('1'))
        with self.assertRaises(BudgetDenied):
            self.send(call('2'))
        barrier = threading.Barrier(6)

        def worker(i):
            ledger = BudgetLedger(self.path, limits, day=lambda: self.day)
            client = BudgetTransport(ledger, transport=httpx.MockTransport(self.capture))
            barrier.wait(timeout=5)
            try:
                self.send(call(str(i), str(i)), client=client)
                return 1
            except BudgetDenied:
                return 0
        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sum(pool.map(worker, range(3, 9))), 1)
        self.assertEqual(len(self.sent), 2)
        self.day = '2030-01-02'
        self.send(call('9'))
        self.assertEqual(len(self.sent), 3)

    def test_http_failures_hold_reservation_through_restart(self):
        def timeout(req):
            raise httpx.ReadTimeout('secret')
        handlers = [timeout, lambda req: httpx.Response(429), lambda req: httpx.Response(307, headers={
            'location': 'https://unit.invalid/else'}), lambda req: httpx.Response(200, stream=BrokenStream())]
        for i, handler in enumerate(handlers):
            with self.subTest(i=i):
                self.path = self.path.with_name(f'case{i}.db')
                self.open(Limits(global_calls=1))
                self.handler = handler
                self.sent.clear()
                with self.assertRaises(SendError) as caught:
                    self.send(call('a'))
                self.assertNotIn('secret', str(caught.exception))
                self.day = f'2030-02-0{i+1}'
                self.open(Limits(global_cost=99))
                with self.assertRaises(BudgetDenied):
                    self.send(call('b', 'q'))
                row, = self.ledger.rows()
                self.assertEqual((row['state'], row['reserved_cost'], row['cost']), ('unknown', 50, None))
                self.assertEqual(len(self.sent), 1)

    def test_crash_recovery_receipt_and_replay(self):
        self.ledger.reserve(call('unused'), 'openai')
        self.ledger.recover()
        # Lose all writes after the actual HTTP dispatch, including the error transition.
        def crash(req):
            db = sqlite3.connect(self.path)
            try:
                db.execute("CREATE TRIGGER crash BEFORE UPDATE ON attempts BEGIN SELECT RAISE(ABORT,'stop'); END")
            finally:
                db.close()
            return reply()
        self.handler = crash
        with self.assertRaises(SendError):
            self.send(call('a'))
        self.assertEqual(self.ledger.rows()[1]['state'], 'sending')
        db = sqlite3.connect(self.path)
        try:
            db.execute('DROP TRIGGER crash')
        finally:
            db.close()
        self.open(Limits(global_calls=1))
        self.ledger.recover()
        with self.assertRaises(BudgetDenied):
            self.ledger.release('a')
        self.day = '2030-01-02'
        with self.assertRaises(BudgetDenied):
            self.send(call('b'))
        self.assertEqual(self.ledger.rows()[1]['state'], 'unknown')
        receipt = Usage(input_tokens=2, output_tokens=3)
        self.assertTrue(self.ledger.settle('a', 'receipt', receipt))
        self.assertFalse(self.ledger.settle('a', 'receipt', receipt))
        with self.assertRaises(BudgetDenied):
            self.ledger.settle('a', 'receipt', Usage(input_tokens=3))
        with self.assertRaises(BudgetDenied):
            self.send(call('a'))
        self.handler = lambda req: reply(id='receipt')
        with self.assertRaises(SendError):
            self.send(call('b'))
        self.assertEqual([r['cost'] for r in self.ledger.rows()], [None, 16, None])
        self.assertEqual(len(self.sent), 2)

    def test_missing_usage_returns_completed_text_without_freeing_risk(self):
        self.handler = lambda req: reply(usage=None)
        result = self.send(call('a'))
        self.assertEqual((result.text, result.state), ('answer', 'unknown'))
        self.assertIsNone(self.ledger.rows()[0]['cost'])
        with self.assertRaises(BudgetDenied):
            self.send(call('b'))
        self.assertEqual(len(self.sent), 1)

    def test_unpriced_count_only_mode_does_not_claim_zero(self):
        self.open(Limits(profile_calls=1), strict=False)
        result = self.send(call('a', rates=None))
        row, = self.ledger.rows()
        self.assertEqual((row['state'], result.state), ('unknown', 'unknown'))
        self.assertEqual((row['cost'], row['reserved_cost'], row['input_tokens']), (None, None, 8))
        with self.assertRaises(BudgetDenied):
            self.send(call('b'))
        self.open(Limits(global_cost=100))
        with self.assertRaises(BudgetDenied):
            self.send(call('c'))
        self.assertEqual(len(self.sent), 1)

    def test_sql_scoped_rows_do_not_load_unrelated_parts(self):
        from dataclasses import replace
        self.open(Limits())
        self.send(call('a'))
        self.send(call('b', 'q'))
        self.send(replace(call('c'), job_id='other'))
        def ids(**scope):
            return [r['attempt_id'] for r in self.ledger.rows(**scope)]
        self.assertEqual(ids(profile_id='p'), ['a', 'c'])
        self.assertEqual(ids(job_id='job'), ['a', 'b'])
        self.assertEqual(ids(profile_id=''), [])
        self.assertEqual(ids(job_id="' OR 1=1 --"), [])
        # An out-of-scope row must never reach the JSON decoder.
        db = sqlite3.connect(self.path)
        try:
            with db:
                db.execute("UPDATE attempts SET parts='!' WHERE attempt_id!='a'")
        finally:
            db.close()
        self.assertEqual(ids(profile_id='p', job_id='job'), ['a'])

    def test_midnight_before_start_does_not_dispatch_old_reservation(self):
        self.ledger.day = iter(['2030-01-01', '2030-01-02']).__next__
        with self.assertRaises(BudgetDenied):
            self.send(call('a'))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger.rows()[0]['state'], 'released')

    def test_counter_or_model_mismatch_does_not_settle(self):
        self.open(Limits())
        for i, bad in enumerate([dict(model='other'), dict(model='invalid model detail'),
                dict(usage={'prompt_tokens': 1,
                'completion_tokens': True}), dict(usage={'prompt_tokens': 8, 'completion_tokens': 2,
                'total_tokens': 14}), dict(usage={'prompt_tokens': 12, 'completion_tokens': 2})]):
            self.handler = lambda req: reply(**bad)
            with self.subTest(i=i), self.assertRaises(SendError):
                self.send(call(str(i)))
        self.assertEqual(len(self.sent), 5)
        self.assertEqual([r['state'] for r in self.ledger.rows()], ['unknown'] * 5)
        self.assertNotIn('invalid model detail', str(self.ledger.rows()))
        self.assertEqual(self.ledger.rows()[0]['actual_model'], 'other')

    def test_native_model_in_url_must_match(self):
        with self.assertRaises(BudgetDenied):
            self.client.generate(call('a'), provider='gemini', api_key='k', prompt='x',
                                 url='https://unit.invalid/v1beta/models/other:generateContent')
        self.assertEqual(self.sent, [])

    def test_process_exit_during_dispatch(self):
        code = """
import os, sys, httpx
from src.memory.v3.budget import BudgetLedger, Call, Limits, Rates
from src.memory.v3.transport import BudgetTransport
def die(request):
    print(request.headers['x-attempt-id'], flush=True)
    os._exit(7)
ledger = BudgetLedger(sys.argv[1], Limits(global_calls=1), day=lambda: '2030-01-01')
client = BudgetTransport(ledger, transport=httpx.MockTransport(die))
item = Call('p', 'j', 'migration', 'm', 10, 5, Rates(2, 6), attempt_id='once')
client.generate(item, provider='openai', url='https://unit.invalid/generate', api_key='k', prompt='x')
"""
        result = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code, str(self.path)],
                                capture_output=True, timeout=20, cwd=Path(__file__).resolve().parents[1],
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.assertEqual((result.returncode, result.stdout.splitlines()), (7, [b'once']))
        self.ledger.recover()
        row, = self.ledger.rows()
        self.assertEqual((row['state'], row['reserved_cost']), ('unknown', 50))
        with self.assertRaises(BudgetDenied):
            self.send(call('again'))
        self.assertEqual(self.sent, [])

    def test_response_diagnostics_are_bounded_and_never_replay(self):
        cases = [
            ("stop", {"content":"private draft"}, "string", 13, None),
            ("stop", {"content":None}, "null", None, "empty_response"),
            ("stop", {"content":"  "}, "string", 2, "empty_response"),
            ("content_filter", {"content":""}, "string", 0, "content_filter"),
            ("length", {"content":"truncated"}, "string", 9, "response_truncated"),
            ("stop", {"content":[{}]}, "array", None, "invalid_response"),
            ("private marker", {}, "missing", None, "invalid_response"),
            ("insufficient_system_resource", {}, "missing", None, "provider_interrupted"),
        ]
        self.open(Limits(global_calls=len(cases)))
        for i, (finish, msg, kind, chars, expected) in enumerate(cases):
            with self.subTest(kind=kind, finish=finish):
                msg["reasoning_content"] = "hidden detail"
                self.handler = lambda req: reply(choices=[dict(message=msg, finish_reason=finish)])
                if expected:
                    with self.assertRaises(SendError) as error:
                        self.send(call(str(i)))
                    self.assertEqual(error.exception.public_reason(), expected)
                else:
                    self.assertEqual(self.send(call(str(i))).text, msg["content"])
                with self.ledger._db(write=False) as db:
                    row = db.execute("SELECT * FROM response_shapes WHERE attempt_id=?", (str(i),)).fetchone()
                self.assertEqual(tuple(row), (str(i), "other" if finish == "private marker" else finish,
                                              int("content" in msg), kind, chars))
                self.assertEqual(self.ledger.rows()[-1]["error"], expected)
        self.assertEqual(len(self.sent), len(cases))
        for secret in (b"hidden detail", b"private marker", b"private draft"):
            self.assertNotIn(secret, self.path.read_bytes())

    def test_billed_empty_answer_means_failed_generation_with_known_cost(self):
        self.handler = lambda req: reply(choices=[])
        with self.assertRaises(SendError):
            self.send(call('a'))
        row, = self.ledger.rows()
        self.assertEqual((row['state'], row['cost'], row['error']), ('settled', 33, 'invalid_response'))
        with self.assertRaises(BudgetDenied):
            self.send(call('b', retry=1))
        self.assertEqual(len(self.sent), 1)

    def test_unreported_reasoning_split_with_different_rates(self):
        self.handler = lambda req: reply(usage={'prompt_tokens': 8, 'completion_tokens': 4})
        result = self.send(call('a'))
        self.assertEqual((result.text, result.state), ('answer', 'unknown'))
        self.assertEqual(self.ledger.rows()[0]['reserved_cost'], 50)

    def test_no_implicit_sdk_or_http_retries(self):
        with patch('httpx.HTTPTransport', return_value=httpx.MockTransport(self.capture)) as transport:
            self.handler = lambda req: httpx.Response(503)
            with self.assertRaises(SendError):
                self.send(call('once'), client=BudgetTransport(self.ledger))
            self.assertEqual(transport.call_args.kwargs['retries'], 0)
        self.assertEqual(len(self.sent), 1)
