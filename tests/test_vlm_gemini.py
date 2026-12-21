"""Run the native SDK against an in-memory transport, with synthetic pixels only."""
import base64
import json
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from google import genai
from google.genai import types

from src.api.vlm import VlmRequest, describe_image
from src.config.app_config import AppConfig
from src.core.ase import AseEngine


PIXEL = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='


class NativeVisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sent = []
        self.text = " Test image. "
        self.preset = dict(type="gemini", model="fixture-vision", api_key="synthetic",
                           base_url="https://gateway.invalid/native/")
        self.config = AppConfig(default_llm="fixture", llm_presets={"fixture": self.preset})
        self.config.vlm = dict(enabled=True, model_preset="fixture", ase_wait_seconds=0)
        self.app = SimpleNamespace(state=SimpleNamespace(config=self.config))
        self.request = SimpleNamespace(app=self.app)
        stack = self.enterContext(ExitStack())
        self.log = stack.enter_context(patch('src.api.vlm.log_secondary_llm_call'))
        for name in ['log_secondary_llm_response','log_vlm_request','log_vlm_result','log_vlm_error','log_error']:
            stack.enter_context(patch('src.api.vlm.' + name))
        stack.enter_context(patch("src.api.vlm.get_prompt", side_effect=lambda key, **kwargs: key))
        self.compat = stack.enter_context(patch("openai.AsyncOpenAI", side_effect=AssertionError))
        self.real_client = genai.Client
        self.factory = stack.enter_context(patch("google.genai.Client", side_effect=self.client))

    def client(self, api_key, http_options):
        def handle(request):
            self.sent.append((request.url, json.loads(request.content)))
            return httpx.Response(200, json={"candidates":[{"content":{
                "role":"model", "parts":[{"text":self.text}]}}]})
        http_options.httpx_async_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        return self.real_client(api_key=api_key, http_options=http_options)

    async def test_upload_uses_native_gateway_and_raw_image(self):
        before = self.preset.copy()
        result = await describe_image(VlmRequest(image_b64=PIXEL, image_type="upload"), self.request)
        self.assertEqual(result, {"description":"Test image."})
        self.compat.assert_not_called()
        self.assertEqual(len(self.sent), 1)
        url, body = self.sent[0]
        self.assertEqual(url.host, "gateway.invalid")
        self.assertTrue(url.path.startswith('/native/'))
        self.assertTrue(url.path.endswith('/models/fixture-vision:generateContent'))
        image, prompt = body['contents'][0]['parts']
        self.assertEqual(image['inlineData'].get('mime_type', image['inlineData'].get('mimeType')), 'image/png')
        self.assertEqual(base64.urlsafe_b64decode(image['inlineData']['data']), base64.b64decode(PIXEL))
        self.assertEqual(prompt['text'], 'vlm.upload_image')
        self.assertNotIn('maxOutputTokens', body.get('generationConfig', {}))
        self.assertNotIn('temperature', body.get('generationConfig', {}))
        self.assertNotIn(PIXEL, str(self.log.call_args))
        self.assertEqual(before, self.preset)

    async def test_explicit_vision_limit(self):
        self.preset["max_tokens"] = 67890
        await describe_image(VlmRequest(image_b64=PIXEL), self.request)
        self.assertEqual(self.sent[0][1]["generationConfig"]["maxOutputTokens"], 67890)

    async def test_automatic_screenshot_with_active_native_model(self):
        self.preset['base_url'] = ''
        self.config.vlm['model_preset'] = '__active__'
        session = SimpleNamespace(id='fixture', last_screenshot_b64=None)
        async def upload(*args):
            session.last_screenshot_b64 = '/9j/2Q=='
        with patch('src.core.broadcast.broadcast.push', side_effect=upload):
            result = await AseEngine(self.app)._request_screenshot_and_describe(session)
        self.assertEqual(result, "Test image.")
        url, body = self.sent[0]
        self.assertEqual(url.host, 'generativelanguage.googleapis.com')
        image, prompt = body['contents'][0]['parts']
        self.assertEqual(image['inlineData'].get('mime_type', image['inlineData'].get('mimeType')), 'image/jpeg')
        self.assertEqual(prompt['text'], 'vlm.screenshot')
        self.compat.assert_not_called()

    async def test_adaptive_observation_reuses_screen_prompt(self):
        from src.api.vlm import _call_vlm
        self.assertEqual(await _call_vlm(self.preset, PIXEL, automatic=True), "Test image.")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1]["contents"][0]["parts"][1]["text"], "vlm.screenshot")

    async def test_empty_description_and_bad_data_fail_closed(self):
        self.text = "   "
        result = await describe_image(VlmRequest(image_b64=PIXEL), self.request)
        self.assertEqual(result.status_code, 503)
        self.assertEqual(len(self.sent), 1)
        bad = await describe_image(VlmRequest(image_b64='bad%image'), self.request)
        self.assertEqual(bad.status_code, 503)
        self.assertNotIn(b'bad%image',bad.body)
        self.assertEqual(len(self.sent), 1)
        self.compat.assert_not_called()

    async def test_compat_gateway_is_never_silently_redirected(self):
        self.preset['base_url'] = 'https://gateway.invalid/v1/openai'
        result = await describe_image(VlmRequest(image_b64=PIXEL), self.request)
        self.assertEqual(result.status_code, 503)
        self.compat.assert_not_called()
        self.factory.assert_not_called()
        self.assertFalse(self.sent)
