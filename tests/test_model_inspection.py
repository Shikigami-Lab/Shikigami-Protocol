"""No network, real settings route and provider SDK with in-memory HTTP."""
from types import SimpleNamespace as NS
import json
import unittest
from unittest.mock import patch

from fastapi import FastAPI
import httpx
from sdk_transport import sdk_http

from src.api.usage import router
from src.usage import recorder
from src.usage.context import scope
from src.usage.diagnostics import manage
from src.utils import debug_logger as log


class Inspection(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import tempfile
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(log, "_LOG_DIR", directory))
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.session_manager = NS(list_sessions=lambda:[NS(profile_id="sample")])
        self.addCleanup(log.withdraw_diagnostics, 'sample')

    async def request(self, action, host='127.0.0.1', client='127.0.0.1', **values):
        url = 'http://' + host
        headers = {'Origin':url, 'X-Shikigami-Local':'diagnostics'}
        headers.update(values.pop('headers',{}))
        transport = httpx.ASGITransport(app=self.app, client=(client,8791))
        async with httpx.AsyncClient(transport=transport, base_url=url) as api:
            return await api.post('/api/settings/usage/diagnostics',headers=headers,
                                  json=dict(profile='sample',action=action,**values))

    async def test_rotating_files_need_no_recording_session(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory, patch.object(log, "_LOG_DIR", directory):
            self.assertEqual((await self.request("disk_on", client="192.0.2.4")).status_code, 403)
            self.assertTrue(log.detailed_logs())
            self.assertTrue((await self.request("disk_on")).json()["detailed_logs"])
            def call(i):
                with scope("sample", "chat"), recorder.attempt("local") as meter:
                    meter.request({"messages":[{"role":"user", "content":"Question " + str(i)}]}, "private-value")
                    meter.observe({"choices":[{"message":{"content":"Reply private-value"}}]})
            call(0)
            self.assertEqual(len(manage("sample", "status")["calls"]), 1)
            for i in range(1, 36):
                call(i)
            self.assertEqual(len(manage("sample", "status")["calls"]), 36)
            saved = Path(directory, "provider_responses.log").read_text("utf8")
            self.assertEqual(len(saved.splitlines()), 36)
            self.assertIn("Reply [redacted]", saved)
            self.assertNotIn("private-value", saved)
            with patch.object(log, "_MAX_BYTES", 1):
                for i in range(5):
                    call(i)
            self.assertEqual(len(list(Path(directory).glob("provider_calls.log*"))), 4)
            self.assertFalse((await self.request("disk_off")).json()["detailed_logs"])
            call(7)
            self.assertNotIn("Question 7", Path(directory, "provider_calls.log").read_text("utf8"))

    async def test_denies_remote_proxies_and_cross_origin(self):
        for kw in [dict(host='example.test'),dict(client='192.0.2.123'),
                   dict(headers={'Origin':'https://example.test'}),
                   dict(headers={'Cf-Connecting-IP':'192.0.2.1'}),
                   dict(headers={'X-Forwarded-For':'127.0.0.1'}),
                   dict(headers={'X-Shikigami-Local':''})]:
            self.assertEqual((await self.request('status',**kw)).status_code,403)
        self.assertTrue((await self.request('status')).json()['detailed_logs'])
        self.assertEqual((await self.request('start',ttl=999999)).status_code,422)

    async def test_real_sdk_call_and_response_are_local_and_sanitized(self):
        from src.llm.openai_compat import OpenAICompatProvider
        provider = OpenAICompatProvider(api_key="fixture-private-header",model='offline',
                                        base_url='https://unit.invalid/v1')
        self.addAsyncCleanup(provider.client.close)
        async def reply(req):
            self.assertIn('fixture-private-header',req.headers['authorization'])
            return sdk_http.Response(200,request=req,json=dict(id='unit',created=10,model='offline',
                object='chat.completion',usage=dict(prompt_tokens=12, completion_tokens=3),
                choices=[dict(index=0,finish_reason='stop',
                    message=dict(role='assistant',content='visible answer',reasoning_content='hidden note'))]))
        transport = sdk_http.MockTransport(reply)
        messages=[dict(role='system',content='sample system'),dict(role='user',content='test password=private-value')]
        with patch.object(provider.client._client,'_transport_for_url',return_value=transport):
            with scope('sample','reflection'):
                self.assertEqual(await provider.chat(messages),'visible answer')
            with scope('other','chat'):
                await provider.chat(messages)
        state=(await self.request('status')).json()
        self.assertNotIn('sample system',str(state))
        meta,=state['calls']
        response=await self.request('status',call_id=meta['id'])
        self.assertEqual(response.headers['cache-control'],'no-store')
        detail=response.json()['detail']
        self.assertEqual(detail['request']['messages'][0],messages[0])
        self.assertEqual(detail['response']['content'],'visible answer')
        self.assertEqual(meta['finish_reason'],'stop')
        self.assertEqual((meta['input'], meta['output']), (12,3))
        for hidden in ['private-value','fixture-private-header','hidden note']:
            self.assertNotIn(hidden,str(detail))
        self.assertFalse((await self.request("disk_off")).json()["detailed_logs"])
        self.assertEqual((await self.request("status",call_id=meta["id"])).json()["detail"],detail)

    async def test_old_files_and_rolling_calls_read_after_restart(self):
        from pathlib import Path
        calls=Path(log._LOG_DIR)/"secondary_llm_calls.log"
        replies=Path(log._LOG_DIR)/"secondary_llm_responses.log"
        with patch.object(log,"_SECONDARY_LLM_CALLS_LOG",str(calls)), patch.object(log,"_SECONDARY_LLM_RESPONSES_LOG",str(replies)):
            key=log.log_secondary_llm_call("memory_rolling",[{"role":"user","content":"original"}],"mock",{},"sample")
            log.log_secondary_llm_response("memory_rolling","summary","mock","sample",call_id=key)
        calls.rename(str(calls)+".1")
        with replies.open("a") as stream:
            stream.write("partial line\\n")
        record=(await self.request("status",call_id=key)).json()
        self.assertEqual(record["calls"][0]["feature"],"rolling_summary")
        self.assertEqual(record["detail"]["response"]["content"],"summary")
        self.assertEqual(record["detail"]["request"]["messages"][0]["content"],"original")

    async def test_streaming_tools_thoughts_and_native_vision(self):
        with scope('sample','tools_user'),recorder.attempt('worker') as m:
            m.request(dict(messages=[dict(role='user',content='brief')],tools=[dict(name='check')]))
            for token in ['<thi','nk>concealed</think>ok sk-','abcdefghijk']:
                m.feed(b'data: '+json.dumps(dict(choices=[dict(delta=dict(content=token))])).encode()+b'\n')
            m.feed(b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"check"}}]},"finish_reason":"tool_calls"}]}')
        with scope('sample','vision'),recorder.attempt('image') as m:
            m.request(dict(contents=[dict(parts=[{'inlineData':{'data':'image-data'}},{'text':'describe'}])]))
            m.observe(dict(candidates=[dict(content=dict(parts=[
                {'text':'hidden','thought':True},{'text':'answer','thoughtSignature':'signature'}]))]))
        native,worker=manage('sample','status')['calls']
        result=manage('sample','status',call_id=worker['id'])['detail']
        self.assertEqual(result['response']['content'],'ok [redacted]')
        self.assertEqual(result['response']['tool_calls'],[{'name':'check'}])
        result=manage('sample','status',call_id=native['id'])['detail']
        self.assertEqual(result['response']['content'],'answer')
        self.assertNotIn('image-data',str(result))
        self.assertNotIn('hidden',str(result))
        with patch('src.utils.debug_logger.time.monotonic',return_value=10**12):
            self.assertEqual(len(manage('sample','status')['calls']),2)

    def test_decision_diagnostics_keep_reason_not_free_text(self):
        data=log._metadata(dict(skip_reason='low_urgency',threshold=.4,urgency=.1,thought='private'))
        self.assertEqual(data,dict(skip_reason='low_urgency',threshold=.4,urgency=.1))
        self.assertEqual(log._metadata(dict(reason='private',skip_reason='private')), {})


    def test_mask_nested_keys_and_header_lines_and_explicit_credential(self):
        from src.usage.diagnostics import _clean
        data = {'body':'Authorization: Bearer test-value\nCookie: a=test-value; b=test-value',
                'other':{'auth_token':'test-value','refresh_token':'test-value','client_secret':'test-value'},
                'token_echo':'a whole example key', 'plain':'this should stay'}
        clean = _clean(data, 'whole example key')
        self.assertNotIn('test-value',str(clean))
        self.assertNotIn('whole example key',str(clean))
        self.assertEqual(clean['plain'],data['plain'])

    async def test_shared_sources_excluded_and_unload_retires_grant(self):
        for feature,message in [
            ('memory_v3',json.dumps({'input':{'rows':{'a':{'source':'group:example','content':'private'}}}})),
            ('group','private')]:
            with scope('sample',feature),recorder.attempt('model') as meter:
                meter.request(dict(messages=[dict(role='user',content=message)]))
        self.assertEqual((await self.request('status')).json()['calls'],[])
        self.app.state.session_manager.list_sessions=lambda:[]
        self.assertEqual((await self.request('status')).status_code,404)
        self.assertIsNone(log.diagnostic_status('sample'))

    async def test_split_and_incomplete_frames_are_reported_without_partial_secrets(self):
        with scope('sample','tools_user'), recorder.attempt('offline') as m:
            m.request(dict(messages=[{'role':'user','content':'hello'}],
                           custom_option='untrusted', headers={'X-Token':'not-in-view'}))
            m.feed(b'data: {"choices":[{"delta":{"content":"sk-"}}]}\n')
            m.feed(b'data: {"choices": [broken frame]\n')
        first, = manage('sample','status')['calls']
        self.assertTrue(first['incomplete'])
        self.assertIn('custom_option',first['excluded_fields'])
        result=manage('sample','status',call_id=first['id'])['detail']
        self.assertNotIn('untrusted',str(result))
        self.assertNotIn('not-in-view',str(result))
        self.assertEqual(result['response'],{'omitted':'incomplete_stream'})

    async def test_retries_do_not_merge_attempts(self):
        async def request(retry):
            await recorder.observe_retry(httpx.Request('POST','https://unit.invalid',
                headers={'x-stainless-retry-count':str(retry)},
                json={'messages':[{'role':'user','content':'hello'}]}))
        with scope('sample','chat'),recorder.attempt('offline') as m:
            await recorder.send(m,request(0))
            await recorder.send(m,request(1))
            m.observe(dict(choices=[dict(message=dict(content='ok'))]))
        second,first=manage('sample','status')['calls']
        self.assertEqual((first['state'],second['state']),('retry','ok'))
        self.assertEqual(first['operation'],second['operation'])
        self.assertNotEqual(first['id'],second['id'])
        self.assertEqual(second['retry'],1)
