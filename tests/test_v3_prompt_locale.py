"""Offline locale checks for V3 model-facing instructions and control frames."""

import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from src.agent import chat_routing as routing
from src.api import chat
from src.config.memory_v3 import task_instruction
from src.config.prompt_loader import get_prompt
from src.memory import batch_curation as batch
from src.memory.long_term_store import LongTermFact
from src.memory.v3 import cognition


class V3PromptLocale(IsolatedAsyncioTestCase):
    def test_effective_management_templates(self):
        for key in ("management", "review", "mandates", "mandate_protocol", "proposal_protocol",
                    "tools", "protocol"):
            with self.subTest(key=key):
                def resolve(lang):
                    if key in ("management", "review", "mandates"):
                        return task_instruction({}, key, lang)
                    return get_prompt("memory_v3." + key, locale=lang)

                zh, en = resolve("zh"), resolve("en")
                self.assertRegex(zh, r"[一-鿿]")
                self.assertRegex(en, r"[A-Za-z]+ [A-Za-z]+")
                self.assertNotRegex(en, r"[一-鿿]")

    def test_review_and_activity_only_change_instructions(self):
        fact = LongTermFact("Original 原文", kind="event")
        review = batch.ReviewBatch(((fact, None),), 1, 2, frozenset(), independent=True)
        payloads = []
        for lang in ("zh", "en"):
            with patch.object(batch, "get_locale", return_value=lang):
                prompt = task_instruction({}, "review", lang)
                system, data = batch.review_batch_messages(review, review_prompt=prompt, activity_targets=(1,))
                plain = batch.review_batch_messages(review, review_prompt=prompt)[0]["content"]
            text = system["content"]
            self.assertIn("逐条独立审核" if lang == "zh" else "Review each numbered subject", text)
            self.assertIn("逐字复制" if lang == "zh" else "Copy the exact short name", text)
            self.assertNotIn("activity", plain)
            for token in ("source_dates", "retention_reason", "keep", "archive", "[1]", "activity", "null"):
                self.assertIn(token, text)
            payloads.append(json.loads(data["content"]))
        self.assertEqual(payloads[0], payloads[1])

    def test_group_protocol(self):
        facts = [LongTermFact("part a"), LongTermFact("part b")]
        group = tuple(f.id for f in facts)
        review = batch.ReviewBatch(tuple((f, None) for f in facts), 2, 1, frozenset(), (group,))
        for lang in ("zh", "en"):
            with patch.object(batch, "get_locale", return_value=lang):
                system, data = batch.review_batch_messages(review, review_prompt="rules")
            self.assertIn("所有成员" if lang == "zh" else "ALL members", system["content"])
            self.assertIn("consolidate", system["content"])
            self.assertEqual([1, 1], [r["event_group"] for r in json.loads(data["content"])["records"]])

    def test_recording_and_scheduling_are_separate_at_both_handoffs(self):
        for lang in ("zh", "en"):
            for render in (routing.tracking_instruction, routing.tracking_worker_instruction):
                instructions, catalog = render([], lang).rsplit("\n", 1)
                self.assertIn("tracking_create", instructions)
                self.assertIn("无需约定时间" if lang == "zh" else "needs no schedule", instructions)
                self.assertIn("分别办理" if lang == "zh" else "handle them separately", instructions)
                self.assertEqual(json.loads(catalog), [])

    def test_tracking_corrections_and_receipts(self):
        receipt = {"status": "denied", "ok": False, "data": "原文\nquote"}
        for lang in ("zh", "en"):
            text = routing.tracking_instruction([{"id": "x", "secret": "hidden"}], lang)
            self.assertNotIn("hidden", text)
            self.assertNotIn("confirm-track", text)
            self.assertNotIn("确认委托", text)
            self.assertNotIn(routing.OPEN, text)
            text = routing.tracking_worker_instruction([], lang)
            self.assertIn("禁止追加" if lang == "zh" else "Never append", text)
            for field in ("tracking_create", "tracking_read", "entry_id", "expected_version"):
                self.assertIn(field, text)
            for formatter in (chat._tracking_result, chat._task_result):
                result = formatter(receipt, lang)
                self.assertIn("以角色身份" if lang == "zh" else "in character", result)
                self.assertEqual([receipt], [json.loads(s) for s in result.splitlines() if s.startswith("{")])
            self.assertIn("不再委派" if lang == "zh" else "Do not emit another handoff",
                          chat._worker_instruction(lang))

    def test_cognition_rules_and_custom_anchor(self):
        for lang in ("zh", "en"):
            manager = SimpleNamespace(_global_memory_cfg={})
            for purpose in ("portrait", "evolution"):
                text = cognition._rules(manager, {}, purpose, lang)
                self.assertIn("只返回一个 JSON" if lang == "zh" else "Return one JSON", text)
                self.assertIn("evidence", json.loads(text.splitlines()[-1]))
            manager._global_memory_cfg = {"v3_prompts": {"anchor": {"zh": "提取", "en": "Extract"}}}
            text = cognition._rules(manager, {}, "anchor", lang)
            self.assertTrue(text.startswith("提取\n只返回" if lang == "zh" else "Extract\nJSON"))
            self.assertTrue(text.endswith('{"core_anchor":"..."}'))

    async def test_retries_preserve_control_contract(self):
        messages = [{"role": "system", "content": "original"}]
        for lang in ("zh", "en"):
            model = SimpleNamespace(chat=AsyncMock(return_value='{"delegate":true}'))
            with patch.object(routing, "get_locale", return_value=lang):
                await routing.reroute(model, messages, lambda: True)
            retry = model.chat.await_args.args[0][0]["content"]
            self.assertIn("尚未执行" if lang == "zh" else "No action has run", retry)
            self.assertIn('{"delegate":true}', retry)
            model.chat.return_value = "ok"
            with patch.object(chat, "get_locale", return_value=lang):
                await chat._recover_character_reply(model, messages, lambda: True)
            self.assertIn("回复重试" if lang == "zh" else "Reply recovery", model.chat.await_args.args[0][0]["content"])
        self.assertEqual("original", messages[0]["content"])
