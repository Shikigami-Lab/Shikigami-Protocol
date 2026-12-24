import re
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from src.api import settings_ext as settings, vlm
from src.config.app_config import AppConfig
from src.llm import registry


class ModelTokens(unittest.IsolatedAsyncioTestCase):
    def test_preset_partial_edit(self):
        for fields, expected in [({}, 2048), ({"max_tokens": None}, None), ({"max_tokens": 3000001}, 3000001)]:
            preset = {}
            settings._merge_preset_advanced_fields(
                settings.LLMPresetBody(name="fixture", **fields), preset, {"max_tokens": 2048})
            self.assertEqual(preset, {} if expected is None else {"max_tokens": expected})

    async def test_partial_save_and_uncheck(self):
        config = AppConfig()
        request = NS(app=NS(state=NS(config=config)))
        data = {}
        self.enterContext(patch.object(settings, "_load_yaml", return_value=(None, data)))
        self.enterContext(patch.object(settings, "_save_yaml"))
        self.enterContext(patch.dict(registry._ROLE_PROVIDERS))
        for role, save, body in (
            ("reflection", settings.save_reflection_config, settings.ReflectionConfigBody),
            ("analysis", settings.save_secondary_models, settings.SecondaryModelBody),
        ):
            key = role + "_max_tokens"
            for fields, expected in [({key: 2048}, 2048), ({}, 2048), ({key: None}, None)]:
                with self.subTest(role=role, fields=fields):
                    await save(request, body(**fields))
                    for source in (data["secondary_models"], config.secondary_models):
                        params = source[role].get("gen_params", source[role])
                        self.assertEqual(params.get("max_tokens"), expected)
                        self.assertEqual("max_tokens" in params, expected is not None)

    async def test_chat_and_analysis_requests(self):
        client = self.enterContext(patch("src.llm.openai_compat.AsyncOpenAI")).return_value
        self.enterContext(patch("src.llm.openai_compat._HttpClient"))
        self.enterContext(patch.dict(registry._ROLE_PROVIDERS))
        async def chunks():
            yield NS(choices=[NS(delta=NS(content="ok"))])

        def response(**options):
            return chunks() if options["stream"] else NS(choices=[NS(message=NS(content="ok"))])

        create = client.chat.completions.create = AsyncMock(side_effect=response)
        for preset, override in [({}, None), ({"max_tokens": 45678}, None),
                                 ({"max_tokens": 45678}, 2048)]:
            preset = dict(preset, model="fixture")
            config = AppConfig(default_llm="a", llm_presets={"a": preset},
                               secondary_models={"analysis": dict(enabled=True, max_tokens=override)})
            registry.ensure_analysis_provider(config)
            for provider, expected in (
                (registry.get_provider(preset), preset.get("max_tokens")),
                (registry.get_provider_for_role("analysis"), override or preset.get("max_tokens")),
            ):
                messages = [{"role": "user", "content": "ping"}]
                create.reset_mock()
                self.assertEqual(await provider.chat(messages, max_tokens=None), "ok")
                self.assertEqual([x async for x in provider.stream_chat(messages, max_tokens=None)], ["ok"])
                for call in create.await_args_list:
                    self.assertEqual(call.kwargs.get("max_tokens"), expected)
                    self.assertEqual("max_tokens" in call.kwargs, expected is not None)

    async def test_compat_vision_request(self):
        client = self.enterContext(patch("openai.AsyncOpenAI")).return_value
        self.enterContext(patch.object(vlm, "log_secondary_llm_call"))
        self.enterContext(patch.object(vlm, "log_secondary_llm_response"))
        create = client.chat.completions.create = AsyncMock(
            return_value=NS(choices=[NS(message=NS(content="ok"))]))
        for params in ({}, {"max_tokens": 65432}):
            with self.subTest(params=params):
                await vlm._call_vlm(dict(model="fixture", **params), "YQ==")
                sent = create.call_args.kwargs
                self.assertEqual({k: sent[k] for k in sent if k == "max_tokens"}, params)

    def test_recall_preview(self):
        html = Path("static/index.html").read_text(encoding="utf-8")
        self.assertIn("recallResult.trace.estimated_tokens", html)
        self.assertNotIn("recallResult.trace.budget", html)
        self.assertNotIn("recallResult.trace.pinned_overflow", html)
        self.assertRegex(html, r'memory-v3-settings\.js\?v=[a-zA-Z0-9_-]+')

    def test_inputs_accept_any_positive_integer(self):
        html = Path("static/index.html").read_text(encoding="utf-8")
        inputs = re.findall(r'<input [^>]*v-model.number="[^"]*max_tokens"[^>]*>', html)
        self.assertEqual(len(inputs), 3)
        for field in inputs:
            self.assertNotIn(" max=", field)
            self.assertIn('min="1"', field)
            self.assertIn('step="1"', field)
