import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock

import httpx

from src.agent.model_gateway import ModelGateway
from src.agent.public_topics import research_body


class ToolGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def send(self, body, *, google=False, **settings):
        sent = []

        def capture(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, content=b"")

        preset = dict(model="sample", base_url="https://sample.invalid",
                      type="gemini" if google else "openai_compat", **settings)
        path = "/v1beta/models/sample:streamGenerateContent" if google else "/v1/chat/completions"
        async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
            gateway = ModelGateway(preset, 1, authorize=lambda: None, client=client)
            await gateway.relay(dict(method="POST", path=path, body=body), AsyncMock())
        return sent[0]

    async def test_worker_cannot_supply_or_reduce_limit(self):
        for field in ("max_tokens", "max_completion_tokens", "maxOutputTokens"):
            google = field == "maxOutputTokens"
            for value in (None, "", False, 0, -1, 262145):
                with self.subTest(field=field, value=value):
                    raw = {field: 4096}
                    body = {"generationConfig": raw} if google else raw
                    out = await self.send(body, google=google, max_tokens=value)
                    params = out["generationConfig"] if google else out
                    self.assertEqual({k: v for k, v in params.items() if k.startswith("max")},
                                     {field: value} if value == 262145 else {})

    async def test_disabled_sampling_and_duplicate_limits(self):
        out = await self.send(dict(max_completion_tokens=4096, max_tokens=7, temperature=2),
                              unsupported_params=["temperature"], max_tokens=99999)
        self.assertNotIn("temperature", out)
        self.assertEqual(out["max_completion_tokens"], 99999)
        self.assertNotIn("max_tokens", out)

    async def test_public_search_defers_limits_to_gateway(self):
        messages = [dict(role="system", content="test"), dict(role="user", content="test")]
        for field in ("max_tokens", "max_completion_tokens", "maxOutputTokens"):
            google = field == "maxOutputTokens"
            raw = {field: 32768}
            payload = {"generationConfig": raw} if google else raw
            for limit in (None, 99999):
                body = research_body(messages, payload, google=google, followup=True)
                self.assertNotIn("32768", json.dumps(body))
                out = await self.send(body, google=google, max_tokens=limit)
                params = out["generationConfig"] if google else out
                self.assertEqual({k: v for k, v in params.items() if k.startswith("max")},
                                 {field: limit} if limit else {})

    async def test_unsupported_and_extra_body_cannot_reintroduce_limits(self):
        for google in (True, False):
            out = await self.send({}, google=google, max_tokens=80000, unsupported_params=["max_tokens"],
                                  extra_body={"max_tokens": 1, "max_completion_tokens": 2})
            params = out["generationConfig"] if google else out
            self.assertFalse(any(k.startswith("max") for k in params))

    def test_launcher_does_not_set_fixed_model_metadata(self):
        root = Path(__file__).resolve().parents[1] / "integrations/deepseek-harness"
        for file in ("worker.py", "agent.mjs", "fixture.patch.yml", "tests/fixture-plugin.mjs", "tests/smoke.py"):
            with self.subTest(file=file):
                self.assertNotRegex((root / file).read_text(encoding="utf8"),
                                    r"""(?:contextWindow|maxTokens|max_tokens)["']?\s*[:=]\s*\d""")
