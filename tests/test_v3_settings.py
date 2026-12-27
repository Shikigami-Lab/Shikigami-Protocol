import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api import settings_ext as settings
from src.config.app_config import AppConfig
from src.memory.engine import EngineRegistry
from src.memory.v3.api_guard import HEADER, version_key

GLOBAL = "/settings/memory/v3"
OLD = "/profiles/unit/memory_config"
PROFILE = OLD + "/v3"


class SettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(settings, "_PROFILES_DIR", str(self.root)))
        self.enterContext(patch.object(settings, "_YAML_PATH", str(self.root / "options.yaml")))
        self.card = self.root / "unit.json"
        self.original = {"memory_config": {"extension": 31, "extraction_prompt": "archived",
                                          "v3_prompts": {"day": "Calendar"}},
                         "user_portrait_config": {"enabled": False}}
        self.card.write_text(json.dumps(self.original), encoding="utf8")
        self.reg = EngineRegistry(self.root / "unit", "unit")
        self.version = self.reg.activate(self.reg.ensure(), "v3", uuid4().hex)
        self.app = FastAPI()
        self.app.include_router(settings.router)
        self.state = self.app.state
        self.state.memory_managers = {}
        self.state.config = AppConfig(default_llm="t", llm_presets={"t": {"model": "clock", "api_key": "hidden"}})
        self.client = await self.enterAsyncContext(AsyncClient(transport=ASGITransport(app=self.app),
                                                              base_url="http://test"))

    async def read(self, url):
        res = await self.client.get(url)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertNotIn("hidden", res.text)
        if url == PROFILE:
            self.assertEqual(res.headers[HEADER], version_key(self.version))
        return res.json()

    async def save(self, url, changes, status=200):
        before = await self.read(url)
        body = dict(changes=changes, revision=before["revision"], request_id=str(uuid4()))
        headers = {HEADER: version_key(self.version)} if url == PROFILE else {}
        res = await self.client.patch(url, json=body, headers=headers)
        self.assertEqual(res.status_code, status, res.text)
        return res.json()

    async def test_recall_counts_and_rebuild_inheritance(self):
        defaults = dict(semantic_fact_quota=20, recent_fact_quota=5, diary_recent_days=4, context_turns=2,
                        link_seed_limit=3, linked_fact_limit=2, topic_member_limit=5, diary_older_limit=3,
                        topic_summary_limit=2, topic_directory_limit=40,
                        v3_auto_rebuild=False)
        view = await self.read(PROFILE)
        self.assertEqual({k: view["effective"][k] for k in defaults}, defaults)
        self.assertEqual(view["effective"]["max_facts_in_prompt"], 30)
        self.assertNotIn("max_facts_in_prompt", view["recall_bounds"])
        await self.save(PROFILE, {"max_facts_in_prompt": 9}, 422)
        self.assertEqual(view["recall_bounds"]["diary_recent_days"], [0, 365])
        await self.save(PROFILE, {"reflection_fact_limit": 4}, 422)
        await self.save(PROFILE, {"recall_budget": 512}, 422)
        zero = dict.fromkeys(defaults, 0)
        zero["v3_auto_rebuild"] = False
        await self.save(GLOBAL, dict(defaults, v3_auto_rebuild=True))
        self.assertIs((await self.read(PROFILE))["effective"]["v3_auto_rebuild"], True)
        view = await self.save(PROFILE, zero)
        self.assertEqual(view["effective"]["max_facts_in_prompt"], 0)
        for k in defaults:
            self.assertEqual(view["effective"][k], zero[k])
            self.assertEqual(view["sources"][k], "profile")
        view = await self.save(PROFILE, dict.fromkeys(defaults))
        self.assertIs(view["effective"]["v3_auto_rebuild"], True)
        await self.save(GLOBAL, zero)
        view = await self.read(PROFILE)
        for k in defaults:
            self.assertEqual(view["effective"][k], zero[k])
            self.assertEqual(view["sources"][k], "global")
        await self.save(GLOBAL, dict.fromkeys(defaults))
        self.assertEqual((await self.read(PROFILE))["effective"]["diary_recent_days"], 4)

    async def test_legacy_cap_cannot_clip_the_effective_slots(self):
        self.state.config.memory.update(max_facts_in_prompt=3, recent_fact_quota=10)
        view = await self.read(GLOBAL)
        self.assertNotIn("max_facts_in_prompt", view["values"])
        self.assertEqual(view["effective"]["max_facts_in_prompt"], 35)
        view = await self.save(PROFILE, {"semantic_fact_quota": 15, "recent_fact_quota": 5})
        self.assertEqual(view["effective"]["max_facts_in_prompt"], 25)
        view = await self.save(PROFILE, {"semantic_fact_quota": None, "recent_fact_quota": None})
        self.assertEqual(view["effective"]["max_facts_in_prompt"], 35)
        self.assertEqual(self.state.config.memory["max_facts_in_prompt"], 3)

    async def test_count_bounds(self):
        limits = dict(context_turns=200, link_seed_limit=50, linked_fact_limit=50, topic_member_limit=50,
                      diary_recent_days=365, diary_older_limit=50,
                      topic_summary_limit=50, topic_directory_limit=500)
        await self.save(PROFILE, limits)
        for k, limit in limits.items():
            await self.save(GLOBAL, {k: limit + 1}, 422)
        for bad in (True, -1, 0.5, "7"):
            await self.save(PROFILE, {"diary_recent_days": bad}, 422)
        await self.save(GLOBAL, {"v3_auto_rebuild": 1}, 422)

    def test_forget_precedence_with_raw_and_defaulted_config(self):
        from src.config.memory_v3 import resolve_settings
        from src.memory.memory_manager import MemoryManager
        from src.memory.v3.host import options

        daily = "daily_curation_enabled"
        flag = "v3_allow_forget"
        for shared, local, expected in (
            ({}, {}, False),
            ({"daily_forgetting_enabled": True}, {}, False),
            ({"allow_forget": True}, {}, True),
            ({daily: True}, {}, True),
            ({daily: True, flag: False}, {}, False),
            ({daily: True, "allow_forget": False}, {}, False),
            ({flag: True}, {daily: False}, False),
            ({flag: False}, {daily: True}, True),
            ({flag: True}, {"allow_forget": False, daily: True}, False),
            ({daily: True}, {flag: False, "allow_forget": True}, False),
            ({daily: True}, {flag: None, daily: None}, True),
            ({daily: True}, {flag: "false"}, False),
            ({daily: 1}, {}, False),
        ):
            with self.subTest(shared=shared, local=local), patch("src.memory.memory_manager.log_memory_startup"):
                expanded = AppConfig(memory=shared).get_memory_config()
                for cfg in (shared, expanded):
                    self.assertIs(resolve_settings(cfg, {"memory_config": local})[flag], expected)
                manager = MemoryManager("unit", str(self.reg.root), local, expanded)
                self.assertIs(options(manager)["allow_forget"], expected)
                manager.shutdown()

    async def test_review_switch_round_trip_and_factory(self):
        from datetime import datetime
        from types import SimpleNamespace
        from src.api.memory import get_or_create_manager_for_session
        from src.memory.v3 import host

        flag = "v3_allow_forget"
        self.state.config.memory = dict(enabled=True, daily_curation_enabled=True, v3_auto_enabled=False)
        Path(settings._YAML_PATH).write_text(json.dumps({"memory": self.state.config.memory}), encoding="utf8")
        session = SimpleNamespace(profile_id="unit", storage_root=str(self.reg.root))
        self.enterContext(patch("src.config.profile_loader.ProfileLoader.load",
                                side_effect=lambda pid: json.loads(self.card.read_text(encoding="utf8"))))
        self.enterContext(patch("src.memory.memory_manager.log_memory_startup"))
        review = self.enterContext(patch("src.memory.v3.batch_review.run"))

        async def check(expected, source):
            view = await self.read(PROFILE)
            self.assertIs(view["effective"][flag], expected)
            self.assertEqual(view["sources"][flag], source)
            self.assertEqual(flag in view["values"], source == "profile")
            manager = get_or_create_manager_for_session(self.app, session)
            self.assertIs(host.options(manager)["allow_forget"], expected)
            self.assertIs(host.options(manager)["auto_enabled"], False)
            review.reset_mock()
            await host.scheduled_review(self.app, session, manager, datetime.now())
            self.assertEqual(review.await_count, int(expected))
            manager.shutdown()

        await check(True, "global")
        await self.save(PROFILE, {flag: False})
        await check(False, "profile")
        await self.save(PROFILE, {flag: None})
        await check(True, "global")
        await self.save(GLOBAL, {flag: False})
        await check(False, "global")
        cleared = await self.save(GLOBAL, {flag: None})
        self.assertNotIn(flag, cleared["values"])
        self.assertIs(cleared["effective"][flag], True)
        await check(True, "global")
        self.original["memory_config"]["daily_curation_enabled"] = False
        self.card.write_text(json.dumps(self.original), encoding="utf8")
        await self.save(PROFILE, {flag: True})
        await check(True, "profile")
        await self.save(PROFILE, {flag: None})
        await check(False, "original")
        self.assertEqual(json.loads(self.card.read_text(encoding="utf8")), self.original)

    def test_runtime_resolution(self):
        from src.config.memory_v3 import resolve_settings
        from src.config.memory_v3 import update_settings
        legacy = {"recall_budget": 512, "v3_auto_rebuild": "false"}
        update_settings(legacy, {"topic_summary_limit": 0}, profile=False)
        self.assertEqual(legacy["recall_budget"], 512)
        self.assertIs(resolve_settings(legacy, {})["v3_auto_rebuild"], False)
        cfg = resolve_settings({"v3_prompts": {"day": "A", "write": "B"}}, self.original)
        self.assertEqual(cfg["v3_prompts"], {"day": "Calendar", "write": "B"})
        self.assertFalse(cfg["v3_portrait_enabled"])
        self.assertTrue(cfg["v3_evolution_enabled"])
        self.assertFalse(cfg["v3_diary_enabled"])
        self.assertIsNone(cfg["v3_daily_cost"])

    async def test_inheritance_reset_and_raw_card(self):
        await self.save(GLOBAL, {"enabled": True, "v3_auto_enabled": False,
                                 "v3_prompts": {"write": "List", "day": "Date"}})
        self.state.memory_managers["other"] = object()
        result = await self.save(PROFILE, {"v3_auto_enabled": True, "v3_daily_cost": 1,
                                          "v3_prompts": {"write": "Row", "day": "  "}})
        self.assertTrue(result["effective"]["v3_auto_enabled"])
        self.assertEqual(result["effective"]["v3_prompts"], {"write": "Row", "day": "Date"})
        self.assertNotIn("day", result["prompts"])
        self.assertEqual(result["paused_reason"], "pricing_unknown")
        self.assertIn("other", self.state.memory_managers)
        self.assertEqual(self.reg.inspect(), self.version)
        await self.save(PROFILE, {"v3_auto_enabled": None, "v3_daily_cost": None, "v3_prompts": {"write": None}})
        saved = json.loads(self.card.read_text(encoding="utf8"))
        self.original["memory_config"].pop("v3_prompts")
        self.assertEqual(saved, self.original)
        self.assertFalse((await self.read(PROFILE))["effective"]["v3_auto_enabled"])

    async def test_effective_bounds_and_strict_types(self):
        await self.save(PROFILE, {"v3_force_turns": 12})
        await self.save(GLOBAL, {"v3_min_turns": 13}, 422)
        for changes in ({"v3_min_turns": 13}, {"engine": "v3"}, {"memory_v2_enabled": True},
                        {"v3_daily_cost": 0}, {"v3_daily_cost": 1.1}, {"v3_daily_cost": True},
                        {"v3_auto_enabled": 1}, {"v3_prompts": {"protocol": "bad"}},
                        {"v3_total_cost": 1}, {"recall_budget": 95}):
            await self.save(PROFILE, changes, 422)
        self.assertEqual(self.reg.inspect(), self.version)

    async def test_budget_model_and_global_reload(self):
        await self.save(GLOBAL, {"enabled": True})
        self.assertIsNone((await self.read(PROFILE))["paused_reason"])
        await self.save(GLOBAL, {"v3_total_cost": 123456789})
        self.assertEqual((await self.read(PROFILE))["paused_reason"], "pricing_unknown")
        self.state.memory_v3_pricing_ready = lambda preset: preset["model"] == "clock"
        self.assertEqual((await self.read(PROFILE))["paused_reason"], "output_unbounded")
        self.state.config.llm_presets["t"]["max_tokens"] = 25000
        self.assertIsNone((await self.read(PROFILE))["paused_reason"])
        self.assertEqual(settings.load_yaml()[1]["memory"]["v3_total_cost"], 123456789)
        self.assertEqual((await self.save(PROFILE, {"extraction_llm_preset": "absent"}))["paused_reason"], "model_missing")
        self.assertEqual((await self.save(PROFILE, {"extraction_llm_preset": "__none__"}))["paused_reason"], "generation_disabled")

    async def test_diary_boundaries_survive_cache_eviction_and_legacy_global_form(self):
        from src.memory.v3.store import V3Store
        from types import SimpleNamespace
        facts = V3Store(self.reg, self.version)
        self.state.memory_managers["unit"] = SimpleNamespace(
            engine_registry=self.reg, engine_version=self.version, facts=facts)

        def window():
            with facts.transaction() as db:
                return tuple(db.execute("SELECT day_since,diary_since FROM v3_day_settings").fetchone())

        await self.save(GLOBAL, {"enabled": True, "v3_diary_enabled": True})
        self.assertNotIn("unit", self.state.memory_managers)
        first = window()[0]
        self.assertIsNone(window()[1])
        self.assertIsNotNone(first)
        await self.save(PROFILE, {"v3_diary_enabled": False})
        self.assertEqual(window(), (None, None))
        await self.save(PROFILE, {"v3_diary_enabled": None})
        self.assertGreater(window()[0], first)
        res = await self.client.post("/settings/memory", json={"enabled": False})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(window(), (None, None))

    async def test_chinese_and_english_preview_and_reset_only_one_prompt(self):
        view = await self.read(PROFILE)
        english = await self.read(PROFILE + "?locale=en")
        self.assertIn("organize", view["prompts"])
        self.assertEqual(set(view["prompts"]), {"management", "mandates", "organize", "review", "daily_summary", "evolution"})
        for key, item in view["prompts"].items():
            self.assertTrue(item["default"])
            self.assertNotEqual(item["default"], english["prompts"][key]["default"])
        await self.save(PROFILE, {"v3_prompts": {"anchor": "Keep shape", "portrait": "Use only evidence"}})
        result = await self.save(PROFILE, {"v3_prompts": {"anchor": None}})
        self.assertEqual(result["values"]["v3_prompts"], {"portrait": "Use only evidence", "day": "Calendar"})

    async def test_five_prompts_inherit_reset_and_preserve_classic(self):
        from src.config.memory_prompts import memory_task_prompt
        from src.config.memory_v3 import task_instruction
        old = dict(extraction_prompt="Classic only", review_prompt="Prior review", day_summary_prompt="Prior day")
        self.state.config.memory["task_prompts"] = old.copy()
        view = await self.read(PROFILE)
        self.assertEqual(view["prompts"]["daily_summary"]["effective"], "Prior day")
        self.assertEqual(view["prompts"]["review"]["effective"], "Prior review")
        keys = ("management", "daily_summary", "review", "mandates", "organize", "evolution")
        global_rules = {key: {"zh":"G "+key, "en":"EN "+key} for key in keys}
        await self.save(GLOBAL, {"v3_prompts":global_rules})
        personal = await self.save(PROFILE, {"v3_prompts":{k:{"zh":"P "+k} for k in keys}})
        for k in keys:
            self.assertEqual(personal["prompts"][k]["effective"], "P "+k)
            self.assertEqual(personal["prompts_by_locale"]["en"][k]["effective"], "EN "+k)
            self.assertEqual(task_instruction(personal["effective"], k, "zh"), "P "+k)
        reset = await self.save(PROFILE, {"v3_prompts":{k:{"zh":None} for k in keys}})
        for k in keys:
            self.assertEqual(reset["prompts"][k]["effective"], "G "+k)
        self.assertEqual(json.loads(self.card.read_text(encoding="utf8"))["memory_config"]["extraction_prompt"],"archived")
        self.assertEqual(memory_task_prompt({"task_prompts": old}, "extraction_prompt"), "Classic only")

    async def test_localized_merge_preview_and_sparse_reset(self):
        from src.config.memory_v3 import v3_override
        await self.save(GLOBAL, {"v3_prompts": {"management": "Base", "topics": "Group",
                                                "mandates": "Both"}})
        old = await self.save(PROFILE, {"v3_prompts": {"write": "Record", "maintenance": "Review"}})
        merged = "Base\n\nRecord\n\nGroup\n\nReview"
        self.assertEqual(old["prompts"]["management"]["merged"], merged)
        result = await self.save(PROFILE, {"v3_prompts": {"management": {"zh": "新规则"},
                                                        "mandates": {"en": "English"}}})
        cfg = result["effective"]
        self.assertEqual(v3_override(cfg, "management", "zh"), "新规则")
        self.assertEqual(v3_override(cfg, "management", "en"), merged)
        self.assertEqual(v3_override(cfg, "mandates", "zh"), "Both")
        self.assertEqual(v3_override(cfg, "mandates", "en"), "English")
        self.assertEqual((await self.read(PROFILE+"?locale=en"))["prompts"]["management"]["effective"], merged)
        reset = await self.save(PROFILE, {"v3_prompts": {"management": {"zh": None}}})
        self.assertEqual(reset["prompts"]["management"]["effective"], merged)
        self.assertEqual(reset["values"]["v3_prompts"]["write"], "Record")
        for bad in ({"de": "x"}, {"zh": 3}):
            await self.save(PROFILE, {"v3_prompts": {"management": bad}}, 422)

    async def test_profile_parts_extend_only_the_inherited_complete_language(self):
        from src.config.memory_v3 import v3_override
        await self.save(GLOBAL, {"v3_prompts": {"management": {"zh": "全局"},
                                                "topics": "Global topics"}})
        view = await self.save(PROFILE, {"v3_prompts": {"write": "Record", "maintenance": "Review"}})
        zh = "全局\n\nRecord\n\nReview"
        en = view["prompts_by_locale"]["en"]["management"]["default"] + "\n\nRecord\n\nGlobal topics\n\nReview"
        for lang, expected in (("zh", zh), ("en", en)):
            item = view["prompts_by_locale"][lang]["management"]
            self.assertEqual(v3_override(view["effective"], "management", lang), expected)
            self.assertEqual(item["effective"], expected)
            self.assertEqual(item["merged"], expected)
            self.assertEqual(item["source"], "profile")
        self.assertEqual(view["prompts"]["management"]["inherited"], "全局")
        explicit = await self.save(PROFILE, {"v3_prompts": {"management": {"zh": "本地"}}})
        self.assertEqual(explicit["prompts"]["management"]["effective"], "本地")
        self.assertEqual(explicit["prompts"]["management"]["merged"], zh)
        self.assertEqual(v3_override(explicit["effective"], "management", "en"), en)
        reset = await self.save(PROFILE, {"v3_prompts": {"management": {"zh": None}}})
        self.assertEqual(reset["prompts"]["management"]["effective"], zh)

    async def test_legacy_string_conversion_keeps_other_language_and_preview(self):
        from src.config.memory_v3 import v3_override
        self.assertEqual(v3_override({}, "management", "zh"), "")
        old = await self.save(GLOBAL, {"v3_prompts": {"write": "Append"}})
        item = old["prompts"]["management"]
        self.assertEqual(item["merged"], item["default"] + "\n\nAppend")
        await self.save(GLOBAL, {"v3_prompts": {"management": "Old", "mandates": "Both"}})
        new = await self.save(GLOBAL, {"v3_prompts": {"management": {"en": "New"}, "mandates": {"zh": "新"}}})
        self.assertEqual(new["prompts"]["management"]["effective"], "Old\n\nAppend")
        english = new["prompts_by_locale"]["en"]
        self.assertEqual(english["management"]["effective"], "New")
        self.assertEqual(english["management"]["merged"], "Old\n\nAppend")
        self.assertEqual(english["mandates"]["effective"], "Both")
        self.assertEqual(new["revision"], (await self.read(GLOBAL+"?locale=en"))["revision"])
        reset = await self.save(GLOBAL, {"v3_prompts": {"management": {"en": None}}})
        self.assertEqual(reset["prompts_by_locale"]["en"]["management"]["effective"], "Old\n\nAppend")
        self.assertEqual(reset["prompts"]["management"]["effective"], "Old\n\nAppend")

    async def test_legacy_day_and_explicit_off(self):
        await self.save(GLOBAL, {"day_summary_enabled": False})
        old = await self.save(GLOBAL, {"v3_diary_enabled": True})
        self.assertTrue(old["values"]["day_summary_enabled"])
        self.original["memory_config"]["day_summary_enabled"] = False
        self.card.write_text(json.dumps(self.original), encoding="utf8")
        # The inherited diary still runs. The selector must allow switching it off.
        self.assertTrue((await self.read(PROFILE))["values"]["day_summary_enabled"])
        off = await self.save(PROFILE, {"day_summary_enabled": False})
        self.assertFalse(off["effective"]["day_summary_enabled"])
        self.assertFalse(off["effective"]["v3_diary_enabled"])
        again = await self.save(PROFILE, {"day_summary_enabled": None})
        self.assertTrue(again["effective"]["day_summary_enabled"])
        off = await self.save(GLOBAL, {"day_summary_enabled": False})
        self.assertFalse(off["effective"]["day_summary_enabled"])

    async def test_old_global_autosave_cannot_undo_intervening_switch_change(self):
        old = await self.client.get("/settings/memory")
        saved = await self.save(GLOBAL, {"enabled": True})
        current = await self.client.get("/settings/memory")
        self.assertEqual(current.headers["X-Memory-Settings"], saved["shared_revision"])
        response = await self.client.post("/settings/memory", json={"enabled": False},
            headers={"X-Memory-Settings": old.headers["X-Memory-Settings"]})
        self.assertEqual(response.status_code, 409)
        self.assertTrue((await self.read(GLOBAL))["effective"]["enabled"])

    async def test_failed_save_does_not_start_diary_coverage(self):
        from src.memory.v3.store import V3Store
        from src.memory.v3 import diary
        from types import SimpleNamespace
        facts = V3Store(self.reg, self.version)
        manager = SimpleNamespace(engine_version=self.version, facts=facts)
        diary.sync_settings(manager, settings={"enabled": False})
        with patch("src.api.memory_v3_settings._write_card", side_effect=OSError):
            with self.assertRaises(OSError):
                await self.save(PROFILE, {"enabled": True, "v3_diary_enabled": True})
        with facts.transaction() as db:
            self.assertIsNone(db.execute("SELECT diary_since FROM v3_day_settings").fetchone()[0])

    async def test_epoch_revision_and_replay(self):
        prior = await self.read(PROFILE)
        headers = {HEADER: version_key(self.version)}
        body = dict(changes={"v3_idle_minutes": 18}, revision=prior["revision"], request_id=str(uuid4()))
        self.assertEqual((await self.client.patch(PROFILE, json=body)).status_code, 409)
        for _ in range(2):
            self.assertEqual((await self.client.patch(PROFILE, json=body, headers=headers)).status_code, 200)
        body["changes"]["v3_idle_minutes"] = 20
        self.assertEqual((await self.client.patch(PROFILE, json=body, headers=headers)).status_code, 409)
        body["request_id"] = str(uuid4())
        self.assertEqual((await self.client.patch(PROFILE, json=body, headers=headers)).status_code, 409)
        self.reg.activate(self.version, "classic", "legacy")
        self.assertEqual((await self.client.patch(PROFILE, json=body, headers=headers)).status_code, 409)
        for h in ({}, headers):
            self.assertEqual((await self.client.put(OLD, headers=h, json={"enabled": True})).status_code, 409)
        self.assertNotIn("enabled", json.loads(self.card.read_text(encoding="utf8"))["memory_config"])

    async def test_review_recall_and_history_round_trip(self):
        shared = dict(curation_active_limit=710, curation_batch_size=9, curation_interval_days=4,
                      daily_run_at_hour=7, daily_run_at_minute=21, recent_days=6, recent_fact_quota=3,
                      semantic_fact_quota=2, semantic_distance=0.34,
                      max_history_turns=55, rolling_summary_enabled=True, reflection_history_enabled=True,
                      rolling_summary_interval_turns=20, rolling_summary_keep_turns=10,
                      rolling_summary_max_chars=900, day_summary_max_messages=110,
                      day_summary_max_conv_chars=24000)
        await self.save(GLOBAL, shared)
        own = dict(curation_batch_size=1, recent_fact_quota=0, semantic_distance=0,
                   curation_run_at_hour=0, rolling_summary_enabled=False)
        await self.save(PROFILE, own)
        data = await self.read(PROFILE)
        for k, v in {**shared, **own}.items():
            self.assertEqual(data["effective"][k], v)
            self.assertEqual(data["sources"][k], "profile" if k in own else "global")
        self.assertEqual(data["effective"]["curation_run_at_minute"], 21)
        data = await self.save(PROFILE, dict.fromkeys(own))
        self.assertEqual(data["effective"]["curation_run_at_hour"], 7)
        for k, v in shared.items():
            self.assertEqual(data["effective"][k], v)
        self.assertEqual(self.reg.inspect(), self.version)

    async def test_review_bounds_and_legacy_only(self):
        for key, value in dict(curation_active_limit=1000001, curation_interval_days=31,
                               curation_batch_size=True, recent_days=0, semantic_fact_quota=-1,
                               semantic_distance=1.01, recent_fact_quota=21, max_facts_in_prompt=-1,
                               extraction_weight_threshold=0.3, vector_dedup_distance_threshold=0.2).items():
            await self.save(PROFILE, {key: value}, 422)

    async def test_group_history_change_revokes_once_and_is_profile_only(self):
        with patch("src.memory.source_policy.SourcePolicy.merge_changed") as revoke:
            await self.save(GLOBAL, {"group_chat_merge_into_history": False}, 422)
            await self.save(PROFILE, {"group_chat_merge_into_history": False, "max_history_turns": 32})
            await self.save(PROFILE, {"group_chat_self_recap_max_groups": 7})
            revoke.assert_called_once()
            await self.save(PROFILE, {"group_chat_merge_into_history": None})
            self.assertEqual(revoke.call_count, 2)

    async def test_read_preexisting_values_without_rewriting_card(self):
        self.state.config.memory.update(curation_run_at_hour=0, curation_batch_size=44, recent_days=9,
                                        semantic_distance=0.38, vector_dedup_distance_threshold=0.15)
        self.original["memory_config"].update(curation_active_limit=320, semantic_fact_quota=0,
                                               recent_days=None, extraction_weight_threshold=0.6)
        raw = json.dumps(self.original)
        self.card.write_text(raw, encoding="utf8")
        result = await self.read(PROFILE)
        for key, value in dict(curation_active_limit=320, curation_run_at_hour=0, curation_batch_size=44,
                               recent_days=9, semantic_fact_quota=0, semantic_distance=0.38).items():
            self.assertEqual(result["effective"][key], value)
        self.assertNotIn("extraction_weight_threshold", result["effective"])
        self.assertNotIn("vector_dedup_distance_threshold", result["effective"])
        self.assertEqual(self.card.read_text(encoding="utf8"), raw)
