import json
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from dotenv import dotenv_values, load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from src.api import agent, memory, preferences, profiles_import, sessions, settings_ext, tools
from src.config.app_config import AppConfig
from src.llm import registry
from src.memory import embedding
from src.memory.embedding import EmbeddingProvider, resolve_embedding_api_key


class SettingsIntegrityTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.profiles = self.root / "profiles"
        self.profiles.mkdir()
        self.env = self.root / ".env"
        self.yaml = self.root / "app.yaml"
        stack.enter_context(patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1"}, clear=True))
        stack.enter_context(patch.object(settings_ext, "_ENV_FILE", str(self.env)))
        stack.enter_context(patch.object(embedding, "_EMBEDDING_ENV_FILE", str(self.env)))
        stack.enter_context(patch.object(settings_ext, "_YAML_PATH", str(self.yaml)))
        stack.enter_context(patch.object(settings_ext, "_PROFILES_DIR", str(self.profiles)))
        stack.enter_context(patch.object(registry, "_ROLE_PROVIDERS", {}))
        self.app = FastAPI()
        self.app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"])
        self.app.middleware("http")(settings_ext.guard_settings_access)
        self.app.include_router(settings_ext.router)
        for module in (agent, memory, preferences, sessions, tools):
            self.app.include_router(module.router)
        stack.enter_context(patch.object(preferences, "_PREFS_FILE", str(self.root / "prefs.json")))
        self.config = self.app.state.config = AppConfig()
        self.client = stack.enter_context(TestClient(self.app, base_url="http://127.0.0.1:7788"))

    def test_annual_dates_normalize_and_match_without_rewriting_old_cards_on_read(self):
        from datetime import datetime
        from src.prompt.segments.time_context import _check_special_dates

        path = self.profiles / "example.json"
        url = "/profiles/example/special_dates"
        old = dict(special_dates=[dict(date=d, label=d) for d in ("3-7", "0307", "2020-03-07", "02-31")])
        path.write_text(json.dumps(old), encoding="utf-8")
        rows = self.client.get(url).json()["dates"]
        self.assertEqual([r["date"] for r in rows], ["03-07"] * 3 + ["02-31"])
        self.assertTrue(rows[-1]["invalid"])
        notices = _check_special_dates(datetime(2027, 3, 7), old, "en")
        for label in ("3-7", "0307", "2020-03-07"):
            self.assertTrue(any(label in item for item in notices))
        for value in ("02-31", "0-1", "13-01"):
            response = self.client.put(url, json=dict(dates=[dict(date=value, label="test")]))
            self.assertEqual(response.status_code, 422)
        self.assertEqual(json.loads(path.read_bytes()), old)
        data = [dict(date="1-1", label="Opening"), dict(date="2-29", label="Leap")]
        self.assertEqual(self.client.put(url, json=dict(dates=data)).status_code, 200)
        card = json.loads(path.read_bytes())
        self.assertEqual([r["date"] for r in card["special_dates"]], ["01-01", "02-29"])
        for now, label, due in ((datetime(2027, 12, 30), "Opening", True),
                                (datetime(2028, 2, 29), "Leap", True),
                                (datetime(2027, 2, 28), "Leap", False)):
            self.assertEqual(any(label in n for n in _check_special_dates(now, card, "zh")), due)

    def test_energy_interval_change_wakes_scheduler_and_clear_restores_inheritance(self):
        signal = Mock()
        self.app.state.session_manager = SimpleNamespace(engine_schedule_changed=signal)
        (self.profiles / "sample.json").write_text("{}", encoding="utf-8")
        api = "/profiles/sample/engine_config"
        self.assertEqual(self.client.post("/settings/engines", json={"energy_interval": 3600}).status_code, 200)
        signal.set.assert_called_once()
        signal.reset_mock()
        self.assertEqual(self.client.put(api, json={"energy_interval": 60}).status_code, 200)
        signal.set.assert_called_once()
        self.assertEqual(self.client.get(api).json()["energy_interval"], 60)
        self.assertEqual(self.client.put(api, json={"energy_interval": None}).status_code, 200)
        result = self.client.get(api).json()
        self.assertIsNone(result["energy_interval"])
        self.assertEqual(result["global_defaults"]["energy_interval"], 3600)

    def test_global_state_switches_survive_restart_and_partial_clients(self):
        path = "/settings/engines"
        flags = {"emotion_enabled": False, "affinity_enabled": True, "energy_enabled": False}
        defaults = self.client.get(path).json()
        self.assertTrue(all(defaults[k] for k in flags))
        card = self.profiles / "studio.json"
        card.write_text(json.dumps({"engine_overrides": {"emotion": {"enabled": True}}}), encoding="utf-8")
        params = dict(emotion_freq=12, affinity_delta_clamp=6, energy_interval=600, emotion_decay_full_secs=1000)
        self.assertEqual(self.client.post(path, json=params).status_code, 200)
        self.assertEqual(self.client.post(path, json=flags).status_code, 200)
        self.assertFalse(self.config.get_engine_config("emotion")["enabled"])
        self.assertEqual(self.client.post(path, json={"affinity_freq": 7}).status_code, 200)
        self.app.state.config = AppConfig.load(str(self.yaml))
        result = self.client.get(path).json()
        self.assertEqual({k: result[k] for k in flags}, flags)
        self.assertEqual(result["affinity_freq"], 7)
        self.assertEqual({k: result[k] for k in params}, params)
        profile = self.client.get("/profiles/studio/engine_config").json()
        self.assertTrue(profile["emotion_enabled"])
        self.assertIsNone(profile["energy_enabled"])
        self.assertEqual({k: profile["global_defaults"][k] for k in flags}, flags)

    def test_saved_builtin_hint_follows_language_but_custom_copy_does_not(self):
        from src.prompt.segments.ase.morning_greeting import AseMorningGreetingSegment as hint
        from src.prompt.segment_text import default_hint, hint_override
        for text in (None, hint.DEFAULT_CONTENT):
            self.assertEqual(hint_override(hint, SimpleNamespace(content=text)), "")
        self.assertEqual(default_hint(hint, "en"), hint.DEFAULT_CONTENT_EN)
        self.assertEqual(hint_override(hint, SimpleNamespace(content="自定义问候")), "自定义问候")

    def test_bilingual_prompt_defaults_and_unchanged_user_overrides(self):
        from src.config.memory_v3 import task_instruction
        for language, sizes in (("zh", ["15–50","20–80","30–100","10–30","40–100"]),
                                ("en", ["8–30","12–45","18–60","5–18","25–60"])):
            for task in ("management","review","organize"):
                default = task_instruction({},task,language)
                for n in sizes if task=="management" else sizes[-1:]:
                    self.assertIn(n,default)
                override = {"v3_prompts":{task:{language:"User text"}}}
                self.assertEqual(task_instruction(override,task,language),"User text")

    def test_one_localized_reflection_system_prompt(self):
        from src.core.reflection import build_reflection_messages
        from src.prompt.base import ReflectionBuildContext
        from src.prompt.segment_config import SegmentConfig
        from src.prompt.segments.reflection.persona import ReflectionPersonaSegment
        from src.prompt.segments.reflection.system import ReflectionSystemSegment

        path = self.profiles / "fixture.json"
        path.write_text(json.dumps(dict(display_name="Alex",base_prompt="Quiet botanist",
                                       reflection_config={"custom_prompt":"Obsolete"})))
        endpoint = "/settings/reflection/prompts"
        def read(pid="fixture"):
            response = self.client.get(endpoint, params={"profile_id":pid})
            self.assertEqual(response.status_code,200,response.text)
            return response.json()
        def save(pid, lang, text, rev, status=200):
            res = self.client.patch(endpoint,json=dict(profile_id=pid,language=lang,text=text,revision=rev))
            self.assertEqual(res.status_code,status,res.text)
            return res.json()
        view = read()
        self.assertEqual(view["previous"], "Obsolete")
        self.assertIn("15–30",view["languages"]["zh"]["default"])
        self.assertIn("8–18",view["languages"]["en"]["default"])
        save("", "zh", "Global", view["global_revision"])
        save("fixture","zh","old",view["revision"],409)
        view = save("fixture","en","Local {{char}}",read()["revision"])
        self.assertEqual(view["languages"]["zh"]["effective"],"Global")
        with (patch("src.core.reflection.load_segment_config",return_value=SegmentConfig()),
              patch("src.prompt.registry.get_registered",return_value=[ReflectionPersonaSegment, ReflectionSystemSegment])):
            for lang, yes, no in (("zh","Global","Local Alex"),("en","Local Alex","Global")):
                ctx=ReflectionBuildContext("fixture",json.loads(path.read_bytes()),[],None,None,0,"Alex","Retired",
                                           None,None,[],None,None,locale=lang,reflection_cfg=self.config.reflection)
                prompt=build_reflection_messages("fixture",ctx)[0]["content"]
                self.assertEqual(prompt.count(yes),1)
                self.assertIn("Quiet botanist",prompt)
                self.assertNotIn("Retired",prompt)
                self.assertNotIn("Obsolete",prompt)
                self.assertNotIn(no,prompt)
                self.assertIn('"next_reflection_in"',prompt)
        self.assertEqual(save("fixture","en","",view["revision"])["languages"]["en"]["source"],"default")
        self.assertEqual(read()["previous"],"Obsolete")

    def test_locale_preview_and_runtime_match_without_rewriting_character(self):
        from src.config import prompt_loader
        from src.core.reflection import _build_system_prompt
        from src.core.ase import _build_ase_segment_list
        from src.prompt.segment_config import SegmentConfig
        from src.prompt.segment_text import english_metadata
        from src.tools.timer import segment as timer
        from src.tools.todo import segment as todo
        from src.prompt.registry import get_registered
        card = self.profiles / "fixture.json"
        card.write_text(json.dumps({"display_name":"Alex", "reflection_config":{"custom_prompt":"自写规则"}}))
        original = card.read_bytes()
        with patch.object(prompt_loader, "_PREFS_FILE", preferences._PREFS_FILE), \
             patch("src.prompt.segment_config.load_segment_config", return_value=SegmentConfig()):
            for lang in ("zh","en","zh"):
                self.assertEqual(self.client.post("/api/preferences",json={"locale":lang}).status_code, 200)
                data = self.client.get("/profiles/fixture/reflection_config").json()
                self.assertEqual(data["default_rules"], data["rules_by_locale"][lang])
                self.assertEqual(data["default_rules"], _build_system_prompt("Alex"))
                self.assertIn("You are", data["rules_by_locale"]["en"])
                self.assertIn("你是", data["rules_by_locale"]["zh"])
                self.assertNotIn("自写规则", data["rules_by_locale"][lang])
                self.assertNotIn("custom_prompt", data)
                self.assertIn("reflection_system", [s["segment_id"] for s in data["segments"]])
                hints = _build_ase_segment_list("fixture")
                self.assertTrue(hints)
                if lang == "en":
                    for hint in hints:
                        self.assertNotRegex(hint["content"], "[一-龥]")
            for segment in [*get_registered(), timer.ActiveTimersSegment, todo.TodosSegment]:
                meta = english_metadata(segment)
                self.assertTrue(meta["label_en"] and meta["description_en"], segment.segment_id)
            self.assertEqual(self.client.post("/api/preferences",json={"locale":"bad"}).status_code, 422)
            self.assertEqual(prompt_loader.get_locale(), "zh")
        self.assertEqual(original,card.read_bytes())

    def test_embedding_test_and_save_reject_retargeting_saved_key(self):
        path = "/settings/embedding"
        saved = {"provider": "openai_compat", "base_url": "https://old.invalid/v1", "api_key": "fake-saved"}
        self.assertEqual(200, self.client.post(path, json=saved).status_code)
        current = {**saved, "api_key": "", "model": "new-model"}
        with patch.object(settings_ext, "_run_embedding_test", return_value=(True, 1, None)) as probe:
            self.assertEqual(200, self.client.post(path + "/test", json=current).status_code)
            self.assertEqual("fake-saved", probe.call_args.args[0]["api_key"])
            probe.reset_mock()
            changed = {**current, "base_url": "https://new.invalid/v1"}
            self.assertEqual(400, self.client.post(path + "/test", json=changed).status_code)
            probe.assert_not_called()
        self.assertEqual(400, self.client.post(path, json=changed).status_code)
        self.assertEqual(saved["base_url"], self.client.get(path).json()["base_url"])
        self.assertEqual("fake-saved", dotenv_values(self.env)["EMBEDDING_API_KEY"])
        self.assertEqual(200, self.client.post(path, json={**changed, "api_key": "fake-new"}).status_code)

    def test_embedding_runtime_uses_binding_and_does_not_borrow_google_keys(self):
        path = "/settings/embedding"
        os.environ["GEMINI_API_KEY"] = "fake-google"
        saved = {"provider": "openai_compat", "base_url": "https://custom.invalid/v1", "api_key": "fake-dedicated"}
        self.assertEqual(200, self.client.post(path, json=saved).status_code)
        with patch("openai.OpenAI") as client, patch.object(EmbeddingProvider, "_embed_compat", return_value=[[1.0]]):
            EmbeddingProvider(self.config.memory["embedding"])
            self.assertEqual("fake-dedicated", client.call_args.kwargs["api_key"])
            EmbeddingProvider({"provider": "openai_compat", "base_url": "https://other.invalid/v1"})
            self.assertEqual("sk-placeholder", client.call_args.kwargs["api_key"])
        with patch.object(EmbeddingProvider, "_embed_gemini", return_value=[[1.0]]):
            gemini = EmbeddingProvider({"provider": "gemini"})
        self.assertEqual("fake-google", gemini._api_key)

    def test_embedding_restart_rejects_inherited_key_paired_with_dotenv_binding(self):
        path = "/settings/embedding"
        saved = {"provider": "openai_compat", "base_url": "https://b.invalid/v1", "api_key": "fake-b"}
        self.assertEqual(200, self.client.post(path, json=saved).status_code)
        for inherited_key, expected in (("fake-a", ""), (None, "fake-b")):
            inherited = {"EMBEDDING_API_KEY": inherited_key} if inherited_key else {}
            with self.subTest(inherited=inherited), patch.dict(os.environ, inherited, clear=True):
                self.assertTrue(load_dotenv(self.env, override=False))
                loaded = AppConfig.load(str(self.yaml)).memory["embedding"]
                loaded.pop(embedding.EMBEDDING_KEY_MANAGED)
                self.assertEqual(expected, resolve_embedding_api_key(loaded))
        with patch.dict(os.environ, {"EMBEDDING_API_KEY": "fake-legacy"}, clear=True):
            self.assertEqual("fake-legacy", resolve_embedding_api_key({"provider": "gemini"}))

    def test_embedding_managed_replacement_and_clear_ignore_inherited_key_after_restart(self):
        path = "/settings/embedding"
        a = {"provider": "openai_compat", "base_url": "https://a.invalid/v1", "api_key": "fake-a"}
        self.assertEqual(200, self.client.post(path, json=a).status_code)

        def restart(expected, url):
            with patch.dict(os.environ, {
                "EMBEDDING_API_KEY": "fake-a", "GEMINI_API_KEY": "fake-google",
            }, clear=True):
                load_dotenv(self.env, override=False)
                loaded = AppConfig.load(str(self.yaml)).memory["embedding"]
                self.assertEqual(url, loaded["base_url"])
                self.assertEqual(expected, resolve_embedding_api_key(loaded))
                self.assertEqual("", resolve_embedding_api_key({**loaded, "base_url": a["base_url"]}))
                self.assertEqual("fake-google", resolve_embedding_api_key({
                    **loaded, "provider": "gemini", "base_url": "",
                }))

        for host, supplied, expected in (("b", "fake-b", "fake-b"), ("c", " ", "")):
            with self.subTest(host=host):
                url = f"https://{host}.invalid/v1"
                self.assertEqual(200, self.client.post(path, json={**a, "base_url": url, "api_key": supplied}).status_code)
                restart(expected, url)

    def test_embedding_yaml_failure_restores_endpoint_key_pair_for_replace_and_clear(self):
        path = "/settings/embedding"
        old = {"provider": "openai_compat", "base_url": "https://a.invalid/v1", "api_key": "fake-a"}
        self.assertEqual(200, self.client.post(path, json=old).status_code)
        before = self.yaml.read_bytes(), self.env.read_bytes()
        for proposed in ("fake-b", " "):
            with self.subTest(proposed=proposed):
                with patch.object(settings_ext, "_save_yaml", side_effect=OSError("synthetic YAML failure")):
                    with self.assertRaises(OSError):
                        self.client.post(path, json={**old, "base_url": "https://b.invalid/v1", "api_key": proposed})
                self.assertEqual(before, (self.yaml.read_bytes(), self.env.read_bytes()))
                self.assertEqual(old["base_url"], self.client.get(path).json()["base_url"])
                self.assertEqual("fake-a", resolve_embedding_api_key(self.config.memory["embedding"]))

    def test_embedding_legacy_custom_gemini_endpoint_and_legacy_key_are_kept(self):
        self.config.memory["embedding"] = {
            "provider": "gemini", "gemini_base_url": "https://old.invalid/v1",
            "gemini_api_key": "fake-legacy",
        }
        path = "/settings/embedding"
        result = self.client.get(path).json()
        self.assertEqual("https://old.invalid/v1", result["base_url"])
        self.assertTrue(result["has_key"])
        self.assertNotIn("fake-legacy", self.client.get("/settings/memory").text)
        self.assertEqual(200, self.client.post(path, json=result).status_code)
        self.assertEqual("fake-legacy", dotenv_values(self.env)["EMBEDDING_API_KEY"])

    def test_proxy_masking_split_round_trip_and_legacy_updates(self):
        path = "/settings/system/env"
        self.env.write_text(
            "HTTP_PROXY=http://user:secret@plain.invalid:1234\n"
            "HTTPS_PROXY=https://other:password@secure.invalid:4321\n",
            encoding="utf-8",
        )
        result = self.client.get(path)
        self.assertNotIn("secret", result.text)
        self.assertNotIn("password", result.text)
        data = result.json()
        self.assertTrue(data["https_proxy"].startswith("https://"))
        legacy = {key: data[key] for key in ("proxy_enabled", "proxy_url")}
        self.assertEqual(200, self.client.post(path, json=legacy).status_code)
        self.assertEqual("https://other:password@secure.invalid:4321", dotenv_values(self.env)["HTTPS_PROXY"])
        res = self.client.post(path, json={
            "proxy_enabled": True, "http_proxy": data["http_proxy"], "https_proxy": "socks5h://new.invalid:2222"
        })
        self.assertEqual(200, res.status_code)
        self.assertEqual({"ok": True, **self.client.get(path).json()}, res.json())
        self.assertEqual("http://user:secret@plain.invalid:1234", dotenv_values(self.env)["HTTP_PROXY"])
        self.assertEqual("socks5h://new.invalid:2222", dotenv_values(self.env)["HTTPS_PROXY"])
        self.assertEqual(200, self.client.post(path, json={
            "proxy_enabled": True, "proxy_url": "changed.invalid:8080"
        }).status_code)
        self.assertEqual("http://changed.invalid:8080", dotenv_values(self.env)["HTTP_PROXY"])
        self.assertEqual("http://changed.invalid:8080", dotenv_values(self.env)["HTTPS_PROXY"])

    def test_invalid_env_values_leave_every_file_unchanged(self):
        self.env.write_text("UNRELATED=keep\n", encoding="utf-8")
        self.yaml.write_text("{}\n", encoding="utf-8")
        before = self.env.read_bytes(), self.yaml.read_bytes()
        for path, payload in (
            ("/settings/system/env", {"proxy_enabled": True, "proxy_url": "proxy.invalid:8080\nINJECTED=bad"}),
            ("/settings/system/env", {"proxy_enabled": True, "http_proxy": "http://good.invalid:8080",
                                      "https_proxy": "https://bad.invalid:8080\r"}),
            ("/settings/embedding", {"api_key": "fake\nINJECTED=bad"}),
            ("/settings/llm/presets", {"name": "bad\nKEY", "api_key": "fake"}),
            ("/settings/llm/presets", {"name": "valid", "api_key": "fake\0key"}),
        ):
            with self.subTest(path=path, payload=payload):
                self.assertEqual(400, self.client.post(path, json=payload).status_code)
                self.assertEqual(before, (self.env.read_bytes(), self.yaml.read_bytes()))

    def test_preset_advanced_fields_round_trip_and_env_name_collision(self):
        path = "/settings/llm/presets"
        preset = {"name": "my preset", "base_url": "https://model.invalid/v1", "api_key": "fake-one",
                  "max_tokens": 96, "extra_body": {"reasoning": {"enabled": False}}}
        self.assertEqual(200, self.client.post(path, json=preset).status_code)
        self.assertEqual(409, self.client.post(path, json={**preset, "name": "MY_PRESET", "api_key": "fake-two"}).status_code)
        self.assertEqual("fake-one", dotenv_values(self.env)["MY_PRESET_API_KEY"])
        edit = {"name": "my preset", "base_url": preset["base_url"], "model": "changed"}
        self.assertEqual(200, self.client.put(path + "/my%20preset", json=edit).status_code)
        loaded = AppConfig.load(str(self.yaml)).llm_presets["my preset"]
        visible = self.client.get(path).json()["presets"]["my preset"]
        for field in ("max_tokens", "extra_body"):
            self.assertEqual(preset[field], loaded[field])
            self.assertEqual(preset[field], visible[field])
        self.assertEqual(200, self.client.put(path + "/my%20preset", json={
            **edit, "max_tokens": None, "extra_body": None,
        }).status_code)
        visible = self.client.get(path).json()["presets"]["my preset"]
        self.assertIsNone(visible["max_tokens"])
        self.assertIsNone(visible["extra_body"])

    def test_preset_yaml_failure_does_not_publish_key_for_uncommitted_endpoint(self):
        path = "/settings/llm/presets"
        for name, old_key, new_name in (("keyed", "fake-a", "keyed"), ("keyless", "", "keyless"),
                                        ("rename", "fake-a", "renamed"), (None, "", "new")):
            with self.subTest(name=name):
                if name:
                    self.assertEqual(200, self.client.post(path, json={
                        "name": name, "base_url": "https://a.invalid", "api_key": old_key,
                    }).status_code)
                before = self.yaml.read_bytes(), self.env.read_bytes()
                body = {"name": new_name, "base_url": "https://b.invalid", "api_key": "fake-b"}
                with patch.object(settings_ext, "_save_yaml", side_effect=OSError("synthetic YAML failure")):
                    with self.assertRaises(OSError):
                        if name:
                            self.client.put(f"{path}/{name}", json=body)
                        else:
                            self.client.post(path, json=body)
                self.assertEqual(before, (self.yaml.read_bytes(), self.env.read_bytes()))
                if name:
                    reloaded = AppConfig.load(str(self.yaml)).llm_presets[name]
                    self.assertEqual(("https://a.invalid", old_key), (reloaded["base_url"], reloaded["api_key"]))
                if new_name != name:
                    self.assertNotIn(new_name, AppConfig.load(str(self.yaml)).llm_presets)

    def test_preset_env_failure_restores_yaml_and_shared_legacy_key(self):
        path = "/settings/llm/presets"
        original = {"type": "openai_compat", "base_url": "https://a.invalid", "api_key": ""}
        with self.yaml.open("w", encoding="utf-8") as f:
            json.dump({"llm_presets": {"shared key": original, "SHARED_KEY": original}}, f)
        self.env.write_text("# unchanged\nSHARED_KEY_API_KEY='fake-shared'\n", encoding="utf-8")
        os.environ["SHARED_KEY_API_KEY"] = "fake-shared"
        self.config.llm_presets = AppConfig.load(str(self.yaml)).llm_presets
        before = self.yaml.read_bytes(), self.env.read_bytes()
        change = {"name": "isolated", "base_url": "https://b.invalid", "api_key": "fake-b"}
        real_replace = os.replace

        def reject_final_key(src, dest):
            if Path(dest) == self.env and b"fake-b" in Path(src).read_bytes():
                raise OSError("synthetic dotenv failure")
            real_replace(src, dest)

        with patch.object(os, "replace", side_effect=reject_final_key), self.assertRaises(OSError):
            self.client.put(f"{path}/shared%20key", json=change)
        self.assertEqual(before, (self.yaml.read_bytes(), self.env.read_bytes()))
        self.assertEqual(200, self.client.put(f"{path}/shared%20key", json=change).status_code)
        env = dotenv_values(self.env)
        self.assertEqual("fake-shared", env["SHARED_KEY_API_KEY"])
        self.assertEqual("fake-b", env["ISOLATED_API_KEY"])

    def test_preset_restart_uses_file_key_and_ignores_inherited_key_during_retarget(self):
        path = "/settings/llm/presets"
        self.assertEqual(200, self.client.post(path, json={
            "name": "managed", "base_url": "https://a.invalid", "api_key": "fake-a",
        }).status_code)
        y, data = settings_ext._load_yaml()
        data["llm_presets"]["legacy"] = {"base_url": "https://legacy.invalid", "api_key": ""}
        settings_ext._save_yaml(y, data)

        def restart(expected):
            with patch.dict(os.environ, {
                "MANAGED_API_KEY": "fake-a",
                "LEGACY_API_KEY": "fake-inherited",
            }, clear=True):
                load_dotenv(self.env, override=False)
                loaded = AppConfig.load(str(self.yaml))
                self.assertEqual("fake-a", loaded.llm_presets["managed"]["api_key"])
                settings_ext.load_managed_preset_keys(loaded)
                self.assertEqual("https://b.invalid", loaded.llm_presets["managed"]["base_url"])
                self.assertEqual(expected, loaded.llm_presets["managed"]["api_key"])
                self.assertEqual("fake-inherited", loaded.llm_presets["legacy"]["api_key"])

        real_write = settings_ext._write_env_file

        def observe_after_yaml(updates):
            if updates.get("MANAGED_API_KEY"):
                restart("")
            real_write(updates)

        with patch.object(settings_ext, "_write_env_file", side_effect=observe_after_yaml):
            self.assertEqual(200, self.client.put(f"{path}/managed", json={
                "name": "managed", "base_url": "https://b.invalid", "api_key": "fake-b",
            }).status_code)
        restart("fake-b")

    def test_preset_create_restores_absent_files_when_first_dotenv_write_fails(self):
        real_replace = os.replace

        def reject_dotenv(src, dest):
            if Path(dest) == self.env:
                raise OSError("synthetic dotenv failure")
            real_replace(src, dest)

        with patch.object(os, "replace", side_effect=reject_dotenv), self.assertRaises(OSError):
            self.client.post("/settings/llm/presets", json={
                "name": "new", "base_url": "https://b.invalid", "api_key": "fake-b",
            })
        self.assertFalse(self.yaml.exists())
        self.assertFalse(self.env.exists())
        self.assertNotIn("NEW_API_KEY", os.environ)
        self.assertNotIn("new", self.config.llm_presets)

    def test_analysis_online_matches_startup_selection_and_unregisters_stale(self):
        self.config.default_llm = "active"
        self.config.llm_presets = {"active": {"model": "fake-active"}, "aux": {"model": "fake-aux"}}
        path = "/settings/secondary_models"
        with patch.object(registry, "get_provider", return_value=object()) as provider:
            self.assertEqual(200, self.client.post(path, json={
                "analysis_enabled": True, "analysis_preset": "", "analysis_max_tokens": 55,
            }).status_code)
            self.assertEqual("fake-active", provider.call_args.args[0]["model"])
            self.assertEqual(55, provider.call_args.args[1]["max_tokens"])
            self.assertIsNotNone(registry.get_provider_for_role("analysis"))
            for name in ("__none__", "missing"):
                self.assertEqual(200, self.client.post(path, json={
                    "analysis_enabled": True, "analysis_preset": name,
                }).status_code)
                self.assertIsNone(registry.get_provider_for_role("analysis"))
                registry.register_role_provider("analysis", object())

    def test_profile_windows_traversal_and_junction_are_rejected(self):
        external = self.root / "external"
        external.mkdir()
        card = external / "card.json"
        card.write_text('{"display_name":"synthetic"}', encoding="utf-8")
        result = self.client.get("/profiles/..%5Cexternal%5Ccard/special_dates")
        self.assertEqual(400, result.status_code)
        alias = self.profiles / "linked"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(alias), str(external)],
                           check=True, capture_output=True)
        else:
            alias.symlink_to(external, target_is_directory=True)
        self.assertEqual(400, self.client.get("/profiles/linked/special_dates").status_code)
        self.assertEqual('{"display_name":"synthetic"}', card.read_text(encoding="utf-8"))

    def test_embedding_is_global_even_with_legacy_profile_fields(self):
        from src.config.memory_prompts import profile_memory_settings

        legacy = {"embedding": {"provider": "gemini"}, "embedding_provider": "gemini",
                  "vector_enabled": False, "recent_fact_quota": 3}
        self.assertEqual(profile_memory_settings(legacy), {"vector_enabled": False, "recent_fact_quota": 3})
        path = "/profiles/example/memory_config"
        (self.profiles / "example.json").write_text(json.dumps({"memory_config": legacy}), encoding="utf-8")
        self.assertEqual(self.client.get(path).json()["memory_config"], profile_memory_settings(legacy))
        self.assertEqual(self.client.put(path, json={"embedding_provider": "local"}).status_code, 200)
        self.assertEqual(self.client.get(path).json()["memory_config"], profile_memory_settings(legacy))

    def test_profile_memory_explicit_null_removes_only_specified_overrides(self):
        (self.profiles / "example.json").write_text(
            '{"memory_config":{"enabled":true,"vector_enabled":true,"max_history_turns":30,'
            '"embedding":{"provider":"local","device":"cpu"}}}',
            encoding="utf-8",
        )
        path = "/profiles/example/memory_config"
        self.app.state.memory_managers = {"example": object()}
        self.assertEqual(200, self.client.put(path, json={
            "enabled": False, "max_history_turns": None, "embedding_provider": None,
        }).status_code)
        self.assertEqual({"memory_config": {
            "enabled": False, "vector_enabled": True,
        }}, self.client.get(path).json())
        self.assertNotIn("example", self.app.state.memory_managers)

    def test_review_schedule_is_saved_independently_from_the_daily_summary_switch(self):
        path = "/settings/memory"
        fields = {"curation_interval_days": 7, "curation_run_at_hour": 0, "curation_run_at_minute": 0}
        response = self.client.post(path, json={**fields, "day_summary_enabled": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.post(path, json={"day_summary_enabled": False}).status_code, 200)
        saved = self.client.get(path).json()
        self.assertFalse(saved["day_summary_enabled"])
        self.assertEqual({key: saved[key] for key in fields}, fields)
        for invalid in ({"curation_interval_days": 0}, {"curation_run_at_hour": 24},
                        {"curation_run_at_minute": 60}, {"curation_interval_days": True}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.client.post(path, json=invalid).status_code, 422)
        self.assertEqual(self.client.post(path, json=dict.fromkeys(fields)).status_code, 200)
        saved = self.client.get(path).json()
        self.assertEqual(saved["curation_interval_days"], 1)
        self.assertIsNone(saved["curation_run_at_hour"])
        self.assertIsNone(saved["curation_run_at_minute"])

    def test_profile_can_override_and_reset_review_schedule_without_changing_other_settings(self):
        (self.profiles / "example.json").write_text(
            '{"memory_config":{"day_summary_enabled":false}}', encoding="utf-8",
        )
        path = "/profiles/example/memory_config"
        settings = {"curation_interval_days": 3, "curation_run_at_hour": 0, "curation_run_at_minute": 15}
        self.assertEqual(self.client.put(path, json=settings).status_code, 200)
        self.assertEqual(self.client.get(path).json()["memory_config"], {"day_summary_enabled": False, **settings})
        self.assertEqual(self.client.put(path, json=dict.fromkeys(settings)).status_code, 200)
        self.assertEqual(self.client.get(path).json()["memory_config"], {"day_summary_enabled": False})


    def test_global_active_fact_limit_defaults_and_survives_legacy_updates(self):
        path = "/settings/memory"
        key = "curation_active_limit"
        self.assertEqual(500, self.client.get(path).json().get(key))
        self.assertEqual(200, self.client.post(path, json={key: 1_000_000}).status_code)
        self.assertEqual(200, self.client.post(path, json={"day_summary_enabled": True}).status_code)
        self.assertEqual(1_000_000, self.client.get(path).json()[key])
        self.assertEqual(1_000_000, AppConfig.load(str(self.yaml)).get_memory_config()[key])

    def test_character_active_fact_limit_overrides_and_can_inherit_again(self):
        (self.profiles / "example.json").write_text("{}", encoding="utf-8")
        path = "/profiles/example/memory_config"
        key = "curation_active_limit"
        self.assertNotIn(key, self.client.get(path).json()["memory_config"])
        self.assertEqual(200, self.client.put(path, json={key: 1}).status_code)
        self.assertEqual(200, self.client.put(path, json={"day_summary_enabled": False}).status_code)
        self.assertEqual({key: 1, "day_summary_enabled": False}, self.client.get(path).json()["memory_config"])
        self.assertEqual(200, self.client.put(path, json={key: None}).status_code)
        self.assertEqual({"day_summary_enabled": False}, self.client.get(path).json()["memory_config"])

    def test_active_fact_limit_rejects_invalid_values(self):
        (self.profiles / "example.json").write_text("{}", encoding="utf-8")
        for value in (0, 1_000_001, 1.5, 500.0, True, "500"):
            for save, path in ((self.client.post, "/settings/memory"),
                               (self.client.put, "/profiles/example/memory_config")):
                with self.subTest(value=value, path=path):
                    self.assertEqual(422, save(path, json={"curation_active_limit": value}).status_code)
        self.assertEqual(422, self.client.post("/settings/memory", json={"curation_active_limit": None}).status_code)

    def test_review_batch_size_is_inheritable_and_preserves_memory_switches(self):
        path = "/settings/memory"
        self.assertEqual(self.client.get(path).json().get("curation_batch_size"), 30)
        fields = {"enabled": False, "vector_enabled": True, "day_summary_enabled": True,
                  "daily_curation_enabled": True, "extraction_frequency": 13}
        self.assertEqual(self.client.post(path, json=fields).status_code, 200)
        self.assertEqual(self.client.post(path, json={"curation_batch_size": 100}).status_code, 200)
        saved = self.client.get(path).json()
        self.assertEqual(saved["curation_batch_size"], 100)
        self.assertEqual({key:saved[key] for key in fields}, fields)
        self.assertEqual(self.client.post(path, json={"enabled": True}).status_code, 200)
        saved = self.client.get(path).json()
        self.assertTrue(saved["vector_enabled"])
        self.assertTrue(saved["daily_curation_enabled"])
        self.assertEqual(saved["curation_batch_size"], 100)

        (self.profiles / "example.json").write_text("{}", encoding="utf-8")
        role_path = "/profiles/example/memory_config"
        self.assertEqual(self.client.put(role_path, json={"curation_batch_size": 15}).status_code, 200)
        self.assertEqual(self.client.put(role_path, json={"enabled": False}).status_code, 200)
        self.assertEqual(self.client.get(role_path).json()["memory_config"]["curation_batch_size"], 15)
        self.assertEqual(self.client.put(role_path, json={"curation_batch_size": None}).status_code, 200)
        self.assertNotIn("curation_batch_size", self.client.get(role_path).json()["memory_config"])
        for value in (0, 101, 30.0, "30", True):
            for save, url in ((self.client.post, path), (self.client.put, role_path)):
                self.assertEqual(save(url, json={"curation_batch_size": value}).status_code, 422)

    def test_delete_profile_retry_yields_and_stops_if_profile_was_recreated(self):
        card = self.profiles / "example.json"
        card.write_text("{}", encoding="utf-8")
        data_dir = self.profiles / "example"
        data_dir.mkdir()
        self.app.state.session_manager = SimpleNamespace(_sessions={}, _current_id=None, remove_session=Mock())

        from src.agent.runtime import AgentRuntime
        runtime = self.app.state.agent_runtime = AgentRuntime(self.app, root=self.root)
        self.addCleanup(runtime.store.close)
        due_at = "2099-01-01T12:00:00+08:00"
        runtime.reminders.schedule("example", due_at, "old persona's reminder")
        runtime.reminders.schedule("another", due_at, "another persona's reminder")

        async def recreate(_delay):
            card.write_text('{"display_name":"recreated"}', encoding="utf-8")
            runtime.reminders.schedule("example", due_at, "new persona's reminder")

        with patch.object(settings_ext.shutil, "rmtree", side_effect=[PermissionError, None]) as remove, \
                patch.object(settings_ext.asyncio, "sleep", new=AsyncMock(side_effect=recreate)) as sleep:
            self.assertEqual(200, self.client.delete("/profiles/example").status_code)
        sleep.assert_awaited_once_with(0.5)
        remove.assert_called_once()
        self.assertTrue(card.exists())
        self.assertTrue(data_dir.exists())
        self.assertEqual([r["label"] for r in runtime.reminders.list_for("example")], ["new persona's reminder"])
        self.assertEqual([r["label"] for r in runtime.reminders.list_for("another")], ["another persona's reminder"])

    def test_adjacent_settings_routes_reject_cross_site_before_dispatch(self):
        for method, path in (
            ("PATCH", "/api/agent/settings"),
            ("GET", "/api/tools"),
            ("PATCH", "/api/profiles/example/tool_configs"),
            ("POST", "/settings/reflection"),
            ("POST", "/api/preferences"),
            ("POST", "/api/setup/pip-install"),
        ):
            with self.subTest(path=path):
                response = self.client.request(method, path, headers={"Sec-Fetch-Site": "cross-site"}, json={})
                self.assertEqual(403, response.status_code)
        same = {"Origin": "http://127.0.0.1:7788"}
        self.assertEqual(200, self.client.post("/api/preferences", headers=same, json={"theme": "test"}).status_code)
        self.assertEqual("test", self.client.get("/api/preferences", headers=same).json()["theme"])

    def test_legacy_screenshot_veto_survives_adaptive_mode_and_old_flags_are_not_exposed(self):
        path = "/settings/reflection"
        self.config.vlm = {"enabled": True, "for_ase": False, "for_chat": True}
        self.config.ase = {"vlm_mode": "always"}
        self.yaml.write_text(json.dumps({"vlm": self.config.vlm, "ase": self.config.ase}), encoding="utf-8")
        cfg = self.client.get(path).json()
        self.assertNotIn("vlm_for_chat", cfg)
        self.assertNotIn("vlm_for_ase", cfg)
        self.assertEqual(cfg["ase_vlm_mode"], "never")
        for enabled in (True, False):
            payload = {"vlm_enabled": True, "vlm_for_reflection": enabled}
            if enabled:
                payload["ase_vlm_mode"] = "random"
            self.assertEqual(self.client.post(path, json=payload).status_code, 200)
            self.assertEqual(self.client.get(path).json()["ase_vlm_mode"], "never")
        self.assertEqual(self.client.post(path, json={"ase_vlm_mode": "always"}).status_code, 200)
        self.assertEqual(self.client.get(path).json()["ase_vlm_mode"], "always")
        self.assertEqual(self.client.post(path, json={"ase_vlm_mode": "always", "vlm_for_ase": False}).status_code, 200)
        self.assertEqual(self.client.get(path).json()["ase_vlm_mode"], "never")
        self.assertEqual(self.client.post(path, json={"ase_vlm_mode": "unknown"}).status_code, 422)

    def test_screen_shortcut_changes_only_global_capture(self):
        path = "/settings/reflection/screen"
        self.yaml.write_text("vlm: {enabled: true, for_reflection: true}\nase: {enabled: true}\n")
        self.config.vlm = {"enabled": True, "for_reflection": True}
        self.config.ase = {"enabled": True}
        self.assertEqual(self.client.patch(path, json={"mode": "off"}).json(),
                         {"previous": "smart", "mode": "off"})
        self.assertTrue(self.config.vlm["enabled"])
        self.assertTrue(self.config.ase["enabled"])
        self.assertEqual(self.config.ase["vlm_mode"], "never")
        self.assertEqual(self.client.patch(path, json={"mode": "always"}).json()["mode"], "legacy")
        self.assertEqual(self.client.patch(path, json={"mode": "off"}).json()["previous"], "always")
        self.assertEqual(self.client.patch(path, json={"mode": "smart"}).json()["mode"], "smart")

    def test_screen_observation_round_trip_and_invalid_budget(self):
        path = "/settings/reflection"
        self.yaml.write_text("{}", encoding="utf-8")
        self.assertFalse(self.client.get(path).json()["vlm_for_reflection"])
        fields = dict(vlm_for_reflection=True, screen_exclusions="Sample window",
                      screen_cooldown_minutes=7, screen_ttl_minutes=18, screen_hourly_limit=6)
        self.assertEqual(self.client.post(path, json=fields).status_code, 200)
        self.assertEqual(self.client.post(path, json={"screen_hourly_limit": 0}).status_code, 422)
        self.assertEqual(self.client.post(path, json={"ase_enabled": False}).status_code, 200)
        values = self.client.get(path).json()
        self.assertEqual({k: values[k] for k in fields}, fields)

    def test_proactive_web_research_setting_round_trips_independently_of_permissions(self):
        path = "/settings/reflection"
        legacy_random = {"enabled": True, "mode": "http", "http_url": "https://old.invalid",
                         "http_json_path": "topic", "builtin_pool": "trivia"}
        self.config.topic_discovery = {"sources": {
            "trend": {"enabled": True}, "random_api": legacy_random, "user_life": {"enabled": False},
        }}
        self.yaml.write_text(json.dumps({"topic_discovery": self.config.topic_discovery}), encoding="utf-8")

        sources = self.client.get(path).json()["topic_discovery"]["sources"]
        self.assertEqual({"enabled": False}, sources["web_research"])
        self.assertNotIn("trend", sources)
        self.assertEqual({"enabled": True, "builtin_pool": "trivia"}, sources["random_api"])
        self.assertEqual(422, self.client.post(path, json={
            "topic_discovery": {"sources": {"web_research": {"enabled": "false"}}},
        }).status_code)

        self.assertEqual(200, self.client.post(path, json={
            "topic_discovery": {"sources": {"web_research": {"enabled": True}}},
        }).status_code)
        sources = self.client.get(path).json()["topic_discovery"]["sources"]
        self.assertEqual({"enabled": True}, sources["web_research"])
        self.assertEqual({"enabled": False}, sources["user_life"])
        self.assertEqual(legacy_random, self.config.topic_discovery["sources"]["random_api"])
        self.assertFalse(self.config.agent)

        reloaded = AppConfig(topic_discovery=settings_ext._load_yaml()[1]["topic_discovery"])
        self.assertEqual(sources, reloaded.get_topic_discovery_config()["sources"])

    def test_trend_routes_are_removed_and_weather_status_is_available(self):
        for method, action in (("POST", "fetch"), ("GET", "status"), ("DELETE", "cache")):
            response = self.client.request(method, f"/api/profiles/example/trend/{action}")
            self.assertEqual(404, response.status_code)
        with patch.object(tools, "_PROFILES_DIR", str(self.profiles)):
            response = self.client.get("/api/profiles/example/weather/status")
        self.assertEqual({"available": False}, response.json())

    def test_cross_origin_memory_and_session_delete_cannot_reach_stores(self):
        clear = Mock()
        self.app.state.session_manager = SimpleNamespace(
            get_by_id=Mock(return_value=SimpleNamespace(conversation_store=SimpleNamespace(clear=clear))),
        )
        with patch.object(memory, "_require_manager", return_value=SimpleNamespace(
            facts=SimpleNamespace(clear_all=Mock(return_value=1)), prune_curation_index=AsyncMock(),
        )) as manager, patch.object(memory, "log_fact_clear_all"):
            for path in ("/memory/example/facts/all", "/sessions/example/history"):
                self.assertEqual(403, self.client.delete(path, headers={"Origin": "http://8.8.8.8"}).status_code)
            clear.assert_not_called()
            manager.assert_not_called()
            lan = "http://192.168.1.15:7788"
            for path in ("/memory/example/facts/all", "/sessions/example/history"):
                self.assertEqual(200, self.client.delete(lan + path, headers={"Origin": lan}).status_code)
            clear.assert_called_once()
            manager.assert_called_once()

    def test_cross_origin_memory_delete_is_guarded_under_asgi_root_path(self):
        with TestClient(self.app, base_url="http://127.0.0.1:7788", root_path="/prefix") as client:
            response = client.delete("/prefix/memory/example/facts/all", headers={"Origin": "http://8.8.8.8"})
        self.assertEqual(403, response.status_code)

    def test_tavern_import_leaves_predictable_temp_alias_untouched(self):
        target = self.root / "unrelated.txt"
        target.write_text("untouched", encoding="utf-8")
        alias = self.profiles / "imported.json.tmp"
        os.link(target, alias)
        with patch.object(profiles_import, "PROFILES_DIR", str(self.profiles)):
            profiles_import._save_profile("imported", {"display_name": "Imported"})
        self.assertEqual("untouched", target.read_text(encoding="utf-8"))
        self.assertTrue(alias.exists())
        self.assertTrue((self.profiles / "imported.json").is_file())

    def test_settings_reject_cross_origin_even_with_cors_and_dns_rebinding(self):
        path = "/settings/system/env"
        with patch.object(settings_ext, "_ENV_FILE", str(self.env)):
            for origin in ("http://8.8.8.8", "http://127.0.0.1:7789", "null", "http://["):
                self.assertEqual(403, self.client.get(path, headers={"Origin": origin}).status_code)
            self.assertEqual(403, self.client.post(path, headers={"Sec-Fetch-Site": "cross-site"}, json={}).status_code)
            self.assertEqual(403, self.client.get("http://rebind.invalid:7788" + path,
                                                  headers={"Origin": "http://rebind.invalid:7788"}).status_code)
            report_url = "http://rebind.invalid:7788/api/agent/daily-report?profile_id=role"
            for method in ("GET", "PUT"):
                self.assertEqual(403, self.client.request(method, report_url,
                    headers={"Origin": "http://rebind.invalid:7788"}).status_code)
            for host in ("127.0.0.1", "192.168.1.15", "[::1]"):
                origin = f"http://{host}:7788"
                self.assertEqual(200, self.client.get(path, headers={
                    "Host": f"{host}:7788", "Origin": origin,
                }).status_code)
            self.assertEqual(200, self.client.get(path).status_code)
            os.environ["SHIKIGAMI_SETTINGS_TRUSTED_HOSTS"] = "other.invalid, app.example.invalid"
            tunnel = "https://app.example.invalid"
            self.assertEqual(200, self.client.get(tunnel + path, headers={"Origin": tunnel}).status_code)
            self.assertEqual(403, self.client.get(tunnel + path, headers={"Origin": "http://app.example.invalid"}).status_code)
