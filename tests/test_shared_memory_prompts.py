import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api import settings_ext
from src.config.app_config import AppConfig
from src.memory.conversation_store import Message
from src.memory.memory_manager import MemoryManager
from src.prompt.segments.persona import PersonaSegment


class SharedMemoryPromptsTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = AppConfig(default_llm="fixture", llm_presets={"fixture": {"model": "fixture"}},
                                memory={"enabled": True, "day_summary_enabled": True}, user_name="Human")
        self.app = FastAPI()
        self.app.state.config = self.config
        self.app.include_router(settings_ext.router)
        self.config_path = self.root / "app.yaml"
        self.config_path.write_text(
            "memory:\n  enabled: true\n  day_summary_enabled: true\n  extraction_frequency: 30\n",
            encoding="utf-8",
        )
        self.enterContext(patch.object(settings_ext, "_YAML_PATH", str(self.config_path)))
        self.enterContext(patch("src.utils.debug_logger.log_secondary_llm_call"))
        self.enterContext(patch("src.utils.debug_logger.log_secondary_llm_response"))
        self.enterContext(patch("src.memory.memory_manager.log_summary_generate"))
        self.enterContext(patch("src.memory.memory_manager.log_memory_startup"))
        self.manager = MemoryManager("fixture", str(self.root),
            app_memory_cfg=self.config.get_memory_config(), profile_memory_cfg={
                "extraction_prompt": "STALE_PRIVATE_EXTRACT", "day_summary_prompt": "STALE_PRIVATE_DIARY",
            })
        self.messages = []

        async def stream_chat(messages):
            self.messages.append(messages)
            yield "[]" if len(self.messages) % 2 else "Synthetic diary."

        self.enterContext(patch("src.llm.registry.get_provider", return_value=SimpleNamespace(stream_chat=stream_chat)))

    async def invoke_both(self, profile):
        ts = datetime(2026, 1, 15, 12).timestamp()
        rows = [{"id": 101, "role": "user", "content": "A fixture utterance.", "timestamp": ts}]
        await self.manager._extract_facts_llm(rows, profile, self.app)
        await self.manager.generate_day_summary("2026-01-15", None, profile, self.app, force=True,
            day_msgs_override=[Message("user", "A fixture utterance.", ts)])

    async def test_legacy_card_macros_are_expanded_in_both_memory_requests(self):
        profile = {"display_name": "Fixture", "base_prompt": "<CHAR> talks to <USER>."}
        await self.invoke_both(profile)
        for messages in self.messages:
            self.assertIn("Fixture talks to Human.", messages[0]["content"])

    async def test_backfill_keeps_only_prior_diaries_and_preserves_speakers(self):
        self.manager.day_store.add_summary("2026-01-14", "PRIOR_ENTRY")
        self.manager.day_store.add_summary("2026-01-16", "LATER_ENTRY")
        ts = datetime(2026, 1, 15, 12).timestamp()
        rows = [Message("assistant", "First utterance", ts, "Speaker One"),
                Message("assistant", "Second utterance", ts + 1, "Speaker Two")]
        await self.manager.generate_day_summary("2026-01-15", None, {"display_name": "Diary Author"},
                                                 self.app, force=True, day_msgs_override=rows)
        context = self.messages[-1][1]["content"]
        self.assertIn("Diary Author", context)
        self.assertIn("PRIOR_ENTRY", context)
        self.assertNotIn("LATER_ENTRY", context)
        self.assertIn("Speaker One: First utterance", context)
        self.assertIn("Speaker Two: Second utterance", context)

    async def test_wizard_and_autofill_share_the_localized_system_instructions(self):
        calls = []
        async def stream_chat(messages):
            calls.append(messages[0]["content"])
            yield json.dumps(dict(display_name="Fixture", reflection_custom_prompt="obsolete",
                                  reflection_system_prompt="Draft", memory_extraction_prompt="unused"))
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://localhost") as client:
            for lang, size in [("zh", "15–30"), ("en", "8–18")]:
                with (patch("src.llm.registry.get_provider",return_value=SimpleNamespace(stream_chat=stream_chat)),
                      patch("src.config.prompt_loader.get_locale",return_value=lang)):
                    body = {"description":"A synthetic character."}
                    ordinary = (await client.post("/profiles/wizard",json=body)).json()["profile"]
                    self.assertNotIn("reflection_system_prompt",ordinary)
                    self.assertNotIn("reflection_custom_prompt",ordinary)
                    body["disable_reflection"] = False
                    result = (await client.post("/profiles/wizard",json=body)).json()["profile"]
                    self.assertEqual(result["reflection_language"],lang)
                    self.assertEqual(result["reflection_system_prompt"], "Draft")
                    self.assertIn(size, calls[-1])
                    self.assertNotIn("reflection_custom_prompt", calls[-1])
                    payload = dict(scopes=["reflection"],snapshot={"base_prompt":"Very patient synthetic guide."})
                    result = (await client.post("/profiles/prompt_autofill",json=payload)).json()
                    self.assertEqual(result["patch"], {"reflection_system_prompt":"Draft"})
                    self.assertIn(size,calls[-1])
                    payload["snapshot"]["reflection_system_prompt"]="Keep"
                    result = (await client.post("/profiles/prompt_autofill",json=payload)).json()
                    self.assertNotIn("reflection_system_prompt",result["patch"])

    async def test_wizard_does_not_send_or_accept_legacy_memory_prompt_fields(self):
        retired = {"memory_extraction_prompt": "OLD_EXTRACT", "memory_day_summary_prompt": "OLD_DIARY"}
        calls = []
        async def stream_chat(messages):
            calls.append(messages)
            yield json.dumps({"display_name": "Fixture", "style_constraint": "Fixture style",
                              "code_expression_constraint": "Explain units", "core_anchor": "Patient", **retired})

        with patch("src.llm.registry.get_provider", return_value=SimpleNamespace(stream_chat=stream_chat)):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://localhost") as client:
                generated = await client.post("/profiles/wizard", json={"description": "A synthetic character."})
                self.assertTrue(generated.json()["ok"])
                self.assertTrue(retired.keys().isdisjoint(generated.json()["profile"]))
                self.assertEqual(generated.json()["profile"]["core_anchor"], "Patient")
                self.assertNotIn("code_expression_constraint", generated.json()["profile"])
                filled = await client.post("/profiles/prompt_autofill", json={
                    "snapshot": {"base_prompt": "A synthetic character for testing.", **retired},
                    "scopes": ["style"],
                })
                self.assertTrue(filled.json()["ok"])
                self.assertTrue(retired.keys().isdisjoint(filled.json()["patch"]))
                self.assertNotIn("code_expression_constraint", filled.json()["patch"])
                for messages in calls:
                    text = "\n".join(message["content"] for message in messages)
                    self.assertNotIn("code_expression_constraint", text)
                    for key, value in retired.items():
                        self.assertNotIn(key, text)
                        self.assertNotIn(value, text)

    async def test_wizard_update_preserves_avatar_and_unrelated_settings(self):
        from src.utils.persona_context import persona_prompt_parts
        path = self.root / "sample.json"
        path.write_text(json.dumps({"code_expression_constraint":"Show units", "avatar":"old.png", "chaos_config":{"enabled":True},
                                    "tool_configs":{"agent":{"enabled":False}}}), encoding="utf8")
        with patch.object(settings_ext, "_PROFILES_DIR", str(self.root)):
            body = settings_ext.ProfileUpdateBody(display_name="Guide", base_prompt="Sample",
                                                  style_constraint="Warm")
            await settings_ext.update_profile("sample", body)
        saved = json.loads(path.read_text("utf8"))
        self.assertEqual(persona_prompt_parts(saved), ["Sample", "Warm", "Show units"])
        self.assertEqual(saved["avatar"], "old.png")
        self.assertTrue(saved["chaos_config"]["enabled"])
        self.assertFalse(saved["tool_configs"]["agent"]["enabled"])

    async def test_all_semantic_guidance_is_replaceable_without_losing_the_schema(self):
        from src.memory.fact_operations import FORMAT
        from src.config.prompt_loader import get_prompt
        for lang, text in (("zh","同一件事有新进展"), ("en","A short reply"),
                           ("zh","前一步完成不代表后续也完成"), ("en","Completing one step"),
                           ("zh","短期细节"), ("en","short-lived logistics")):
            self.assertIn(text, get_prompt("memory.extraction_task",locale=lang))
            self.assertNotIn(text, FORMAT)
        self.config.memory["task_prompts"] = {"extraction_prompt":"CUSTOM EXTRACTION ONLY"}
        messages = self.manager._extraction_messages(
            [{"id":1,"role":"user","timestamp":1700000000,"content":"Hello"}],{},self.app)
        system = messages[0]["content"]
        self.assertIn("CUSTOM EXTRACTION ONLY",system)
        self.assertIn("expected_version",system)
        self.assertIn("retry_id",system)
        self.assertNotIn("同一件事有新进展",system)
        self.assertNotIn("One instance is not a habit",system)
        self.assertNotIn("不得将",messages[1]["content"])
        self.assertNotIn("Do not persist floating dates",messages[1]["content"])

    async def test_retired_fields_are_absent_from_profile_apis_and_cannot_be_resaved(self):
        from src.config import profile_loader
        stale = dict(extraction_prompt="old extraction", day_summary_prompt="old diary")
        current = dict(extraction_llm_preset="mine", max_facts_in_prompt=7, custom_extension="kept")
        path = self.root / "sample.json"
        card = dict(profile_id="sample", memory_config={**stale, **current},
                    reflection_config={"custom_prompt":"still used"})
        path.write_text(json.dumps(card), encoding="utf8")
        self.app.state.session_manager = SimpleNamespace(_profile_order=["sample"])
        self.enterContext(patch.object(settings_ext, "_PROFILES_DIR", str(self.root)))
        self.enterContext(patch.object(profile_loader, "PROFILES_DIR", str(self.root)))
        self.assertTrue(stale.keys().isdisjoint(settings_ext.ProfileMemoryConfigBody.model_fields))
        self.assertTrue(stale.keys().isdisjoint(self.manager._cfg))
        for loaded in (profile_loader.load_profile_card("sample"), profile_loader.ProfileLoader().load("sample"),
                       profile_loader.ProfileLoader().list_profiles()[0]):
            self.assertEqual(loaded["memory_config"], current)
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://fixture") as client:
            url = "/profiles/sample/memory_config"
            self.assertEqual((await client.get(url)).json()["memory_config"], current)
            self.assertEqual((await client.get("/profiles")).json()["profiles"][0]["memory_config"], current)
            self.assertEqual(json.loads(path.read_text(encoding="utf8")), card)
            response = await client.put(url, json={**stale, "max_facts_in_prompt":8})
            self.assertEqual(response.status_code, 200)
        saved = json.loads(path.read_text(encoding="utf8"))
        self.assertEqual(saved, {**card, "memory_config":{**current, "max_facts_in_prompt":8}})
        profile_loader.save_profile_card("sample", card)
        self.assertEqual(json.loads(path.read_text(encoding="utf8"))["memory_config"], current)
        self.assertIn("extraction_prompt", card["memory_config"])

    async def test_shared_defaults_hot_reload_and_persona_resolution(self):
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://localhost") as client:
            original = (await client.get("/settings/memory/prompts")).json()
            self.assertTrue(original["defaults"]["extraction_prompt"])
            self.assertTrue(original["defaults"]["day_summary_prompt"])
            self.assertTrue(original["defaults"]["review_prompt"])
            self.assertEqual(original["overrides"]["extraction_prompt"], None)
            edited = await client.patch("/settings/memory/prompts", json={
                "extraction_prompt": "GLOBAL FACT TASK", "day_summary_prompt": "GLOBAL DIARY TASK",
                "review_prompt": "GLOBAL REVIEW TASK",
            })
            self.assertEqual(edited.status_code, 200, edited.text)

            profiles = [
                {"display_name": "One", "base_prompt": "OLD SOURCE",
                 "style_constraint": "BASE STYLE", "persona_evolved": {
                     "enabled": True, "base_prompt": "Long evolved profile " + "x" * 3000 + " END OF PERSONA",
                     "style_constraint": "ACTIVE STYLE",
                 }, "reflection_config": {"custom_prompt": "UNRELATED REFLECTION"}},
                {"display_name": "Two", "base_prompt": "SECOND SOURCE", "style_constraint": "SECOND STYLE",
                 "persona_evolved": {"enabled": False, "base_prompt": "DISABLED EVOLUTION"}},
            ]
            for profile in profiles:
                await self.invoke_both(profile)
                chat = PersonaSegment().build(SimpleNamespace(profile=profile)).messages[0]["content"]
                # The final chat-only agency block has a heading and a paragraph separated by one newline.
                persona_text = chat.rsplit("\n\n", 1)[0]
                for messages, task in zip(self.messages[-2:], ("GLOBAL FACT TASK", "GLOBAL DIARY TASK")):
                    self.assertEqual(messages[0]["role"], "system")
                    self.assertIn(persona_text, messages[0]["content"])
                    self.assertIn(task, messages[0]["content"])
                    self.assertNotIn("STALE_PRIVATE", messages[0]["content"])
                    self.assertNotIn("UNRELATED REFLECTION", messages[0]["content"])
                    self.assertNotIn("DISABLED EVOLUTION", messages[0]["content"])
                    self.assertIn("A fixture utterance.", messages[1]["content"])

            reset = await client.patch("/settings/memory/prompts", json={"extraction_prompt": None})
            self.assertEqual(reset.status_code, 200, reset.text)
            self.assertEqual(reset.json()["overrides"], {"extraction_prompt": None,
                             "day_summary_prompt": "GLOBAL DIARY TASK", "review_prompt": "GLOBAL REVIEW TASK"})
            from src.memory.curation import fixed_review_prompt, review_model_key
            from src.memory.curation_plan import review_messages
            from src.memory.long_term_store import LongTermFact
            current = fixed_review_prompt(self.app)
            self.assertEqual(current, "GLOBAL REVIEW TASK")
            self.assertIn("GLOBAL REVIEW TASK", review_messages(
                [LongTermFact("Synthetic note")], review_prompt=current)[0]["content"])
            old_key = review_model_key({"model": "fixture"}, review_prompt=current)
            review_reset = await client.patch("/settings/memory/prompts", json={"review_prompt": None})
            self.assertEqual(review_reset.status_code, 200, review_reset.text)
            self.assertEqual(fixed_review_prompt(self.app), original["defaults"]["review_prompt"])
            self.assertNotEqual(old_key, review_model_key({"model": "fixture"},
                                                        review_prompt=fixed_review_prompt(self.app)))
            await self.invoke_both(profiles[1])
            self.assertIn(original["defaults"]["extraction_prompt"], self.messages[-2][0]["content"])
            self.assertNotIn("GLOBAL FACT TASK", self.messages[-2][0]["content"])
            self.assertIn("GLOBAL DIARY TASK", self.messages[-1][0]["content"])
            saved = self.config_path.read_text(encoding="utf-8")
            self.assertIn("extraction_frequency: 30", saved)
            self.assertIn("GLOBAL DIARY TASK", saved)
            self.assertNotIn("GLOBAL FACT TASK", saved)
