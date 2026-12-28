import asyncio
import unittest
import tempfile
import json
import time
from pathlib import Path
from unittest.mock import patch
from src.usage.context import scope
from src.usage import recorder
from src.usage.store import UsageStore


class UsageTests(unittest.IsolatedAsyncioTestCase):
    def test_normal_prose_and_http_credentials_in_diagnostic_text(self):
        import base64
        from src.usage.diagnostics import _clean
        sentence = "A basic recipe. Basic sorting works, too."
        self.assertEqual(_clean(sentence), sentence)
        token = base64.b64encode(b"tester:example only").decode()
        for message in ("Basic " + token, "Authorization: Basic " + token, "notes (Basic " + token + ")"):
            self.assertNotIn(token, _clean(message))
        self.assertNotIn("fake-value", _clean("Authorization: Basic fake-value"))
        self.assertNotIn("fake-value", _clean("Bearer fake-value"))

    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = UsageStore(Path(root.name)/'numbers.sqlite')
        self.addCleanup(self.store.close)
        self.enterContext(patch.object(recorder, "sink", self.store))

    def summary(self):
        self.store.queue.join()
        return self.store.summary(0, time.time()+60)['rows']

    async def test_two_profiles_stream_final_usage_and_retry(self):
        async def chat(profile):
            with scope(profile, 'chat'):
                with self.assertRaises(TimeoutError):
                    with recorder.attempt('model'):
                        raise TimeoutError()
                await asyncio.sleep(0)
                with recorder.attempt('model') as attempt:
                    raw = b'data: '+json.dumps({'usage':{'prompt_tokens':80,'completion_tokens':15,
                         'total_tokens':95,'prompt_tokens_details':{'cached_tokens':21},
                         'completion_tokens_details':{'reasoning_tokens':9}}}).encode()+b'\n\n'
                    for ch in raw*2:
                        attempt.feed(bytes([ch]))
                attempt.finish('ok')
        await asyncio.gather(chat('north'),chat('south'))
        rows = self.summary()
        self.assertEqual({r['profile'] for r in rows}, {'north','south'})
        for r in rows:
            self.assertEqual([r[k] for k in ('requests','incomplete','unknown','total','cached','reasoning')],
                             [2,1,1,95,21,9])

    async def test_native_metadata_and_cancel(self):
        with scope('east', 'reflection'):
            with recorder.attempt('alias') as attempt:
                attempt.observe({'modelVersion':'resolved','usageMetadata':{
                    'promptTokenCount':12,'candidatesTokenCount':6,'thoughtsTokenCount':4,'totalTokenCount':22}})
            with self.assertRaises(asyncio.CancelledError):
                with recorder.attempt('resolved'):
                    raise asyncio.CancelledError()
        row, = self.summary()
        self.assertEqual((row['profile'],row['model'],row['total'],row['reasoning'],row['incomplete']),
                         ('east','resolved',22,4,1))

    async def test_prices_are_kept_and_validated(self):
        import httpx
        from fastapi import FastAPI
        from src.api.usage import router
        app = FastAPI()
        app.state.usage = self.store
        app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async def put(**body):
                return (await client.put("/api/settings/usage/prices", json=body)).status_code

            async def prices():
                return (await client.get("/api/settings/usage")).json()["prices"]
            self.assertEqual((await prices())["deepseek-flash"]["source"], "default")
            self.assertEqual(await put(model="m", input=1.5, output=6), 200)
            self.assertEqual(await put(model="deepseek-flash", input=1, output=2, cached=0), 200)
            self.assertEqual((await prices())["m"], dict(input=1.5, output=6, cached=None, source="own"))
            self.assertEqual((await prices())["deepseek-flash"], dict(input=1, output=2, cached=0, source="own"))
            for bad in (dict(model="m", input=1), dict(model="m", input=-1, output=1), dict(model="", input=1, output=1),
                        dict(model="m", cached=1), dict(model="m", input=1, output=1, note="x")):
                self.assertEqual(await put(**bad), 422)
            self.assertEqual(await put(model="m"), 200)
            self.assertEqual(await put(model="deepseek-flash"), 200)
            self.assertNotIn("m", await prices())
            self.assertEqual((await prices())["deepseek-flash"]["source"], "default")

    async def test_failure_never_breaks_reply(self):
        with patch.object(self.store, 'record', side_effect=OSError):
            with recorder.attempt('model') as attempt:
                attempt.feed(b'data: {bogus}\n')
        self.assertEqual(self.summary(), [])

    async def test_openai_transport_retries_and_usage_endpoint(self):
        import httpx
        from fastapi import FastAPI
        from src.api.usage import router
        from src.llm.openai_compat import OpenAICompatProvider
        from openai import AsyncOpenAI

        seen = []
        async def respond(request):
            seen.append(request)
            if len(seen) == 1:
                return httpx.Response(500, json={"error": {"message": "temporarily unavailable"}})
            from openai.types.chat import ChatCompletion, ChatCompletionMessage
            from openai.types.chat.chat_completion import Choice
            from openai.types import CompletionUsage
            reply = ChatCompletionMessage(role="assistant", content="Spectrum measurement: 481 nm")
            completion = ChatCompletion(
                id="spectrometer", created=10, object="chat.completion", model="resolved",
                choices=[Choice(index=0, message=reply, finish_reason="stop")],
                usage=CompletionUsage(prompt_tokens=7, completion_tokens=5, total_tokens=12))
            return httpx.Response(200, json=completion.model_dump(exclude_none=True))
        provider = object.__new__(OpenAICompatProvider)
        provider.model, provider._extra_body, provider._gen_kwargs = 'alias', None, {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond),
                                     event_hooks={"request":[recorder.observe_retry]}) as client:
            provider.client = AsyncOpenAI(api_key="offline", base_url="https://example.invalid/v1",
                                          max_retries=1, http_client=client)
            with scope('east', 'chat'):
                meta = {}
                self.assertEqual(await provider.chat([{"role":"user", "content":"private body"}], response_meta=meta), "Spectrum measurement: 481 nm")
                self.assertEqual(meta, {"finish_reason":"stop"})
        self.store.queue.join()
        app = FastAPI()
        app.state.usage = self.store
        app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            response = await client.get("/api/settings/usage?days=1")
            self.assertNotIn("private body", response.text)
            rows = response.json()["rows"]
            self.assertEqual(sum(r["requests"] for r in rows), len(seen))
            self.assertEqual(sum(r["retries"] for r in rows), 1)
            self.assertEqual(sum(r["total"] or 0 for r in rows), 12)
