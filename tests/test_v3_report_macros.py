"""Compare user macros at the chat, reflection and report prompt boundaries."""
from threading import RLock
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import test_v3_diary as fixture
from src.agent import daily_report_delivery as delivery


class ReportMacros(IsolatedAsyncioTestCase):
    setUp = fixture.DiaryTests.setUp
    chat_prompt = fixture.DiaryTests.chat_prompt
    reflection_prompt = fixture.DiaryTests.reflection_prompt

    async def report(self, during=None):
        self.app.state.config.get_active_llm_preset = lambda: {"model": "stub", "base_url": "http://fixture"}
        runtime = NS(app=self.app, profile_loader=lambda _: self.card, _mutations={}, _state_lock=RLock(),
                     store=NS(revision=lambda _: 1), tools_allowed=lambda _: False)
        prompts = []

        async def stream(messages):
            prompts.append(messages[0]["content"])
            if during:
                during()
            yield "Done."

        with (patch.object(delivery, "get_provider", return_value=NS(stream_chat=stream)),
              patch.object(delivery.broadcast, "push", AsyncMock()),
              patch.object(delivery.broadcast, "push_all", AsyncMock())):
            status = await delivery.run_daily_report(runtime, "fixture", "Outline", lambda: True)
        return status, prompts[0]

    async def test_macro_precedence(self):
        self.card.update(base_prompt="Card[{{user}}|{{persona}}]",
                         reflection_config={"custom_prompt":"Retired", "system_prompts":dict.fromkeys(("en","zh"),"Brief[{{user}}|{{persona}}]")})
        cfg = self.app.state.config
        shared = dict(name="River", introduction="Clay")
        for fallback, global_values, local, expected in (
            ("Reader", shared, {}, "River|Clay"),
            ("Reader", shared, dict(name="", introduction=""), "River|Clay"),
            ("Reader", shared, dict(name="Sky"), "Sky|Clay"),
            ("Reader", shared, dict(introduction="Glass"), "River|Glass"),
            ("Reader", {}, {}, "Reader|"),
            ("", {}, {}, "用户|"),
        ):
            cfg.user_name = fallback
            cfg.user_persona = global_values
            self.card["user_persona"] = local
            status, report = await self.report()
            self.assertEqual(status, "completed")
            reflection = await self.reflection_prompt()
            for source, prompt in (("chat", self.chat_prompt()), ("reflection", reflection), ("report", report)):
                with self.subTest(source=source, local=local, expected=expected):
                    self.assertIn(f"Card[{expected}]", prompt)
                    if source == "reflection":
                        self.assertIn(f"Brief[{expected}]", prompt)

    async def test_changed_global_introduction_invalidates_pending_report(self):
        self.card["base_prompt"] = "Card[{{persona}}]"
        shared = self.app.state.config.user_persona = dict(introduction="Clay")
        status, _ = await self.report(lambda: shared.update(introduction="Glass"))
        self.assertEqual(status, "skipped")
        self.assertEqual(self.chat.memory_tail_id(), 0)
