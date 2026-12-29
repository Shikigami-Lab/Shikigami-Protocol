"""Offline probes for the ordinary log boundary and temporary diagnostics."""
import asyncio
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from src.utils import debug_logger as log
from src.utils.logging_config import setup_app_logging


class LogPrivacyTests(unittest.TestCase):
    def setUp(self):
        # Metadata-only remains available on machines that disable detailed logging.
        self.enterContext(patch.object(log, "detailed_logs", return_value=False))
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(directory.name)
        self.body = "payload-" + uuid4().hex
        self.key = "credential-" + uuid4().hex

    def assert_clean(self, text):
        self.assertNotIn(self.body, text)
        self.assertNotIn(self.key, text)

    def test_bad_yaml_before_logging_uses_defaults_without_logging_path_or_tag(self):
        from src.config.app_config import AppConfig

        config = Path(self.body, "app.yaml")
        config.parent.mkdir()
        config.write_text(f"api_key: !{self.key} value\n", encoding="utf-8")
        with self.assertLogs("src.config.app_config", level="WARNING") as captured:
            self.assertEqual(AppConfig.load(str(config)), AppConfig())
        self.assert_clean("".join(captured.output))

    def test_server_configuration_stderr_before_and_during_lifespan(self):
        # Exercise both startup reads. Stop before any sessions, sockets or models.
        root = Path(self.body).resolve()
        config = root / "config" / "app.yaml"
        config.parent.mkdir(parents=True)
        probe = """
import asyncio, logging, os, runpy, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import src.utils.paths as paths
paths.get_project_root = os.getcwd

class StopStartup(Exception):
    pass

def load_keys(config):
    logging.getLogger('src.api.settings_ext').warning('fixture %s', os.getcwd())
    raise StopStartup()

async def start(app):
    try:
        async with app.router.lifespan_context(app):
            raise AssertionError('unexpected startup')
    except StopStartup:
        print('reached key loading')
    # A subsequent lifespan read can see different YAML from the CLI.
    with open('config/app.yaml', 'w', encoding='utf-8') as f:
        f.write('port: ' + os.path.basename(os.getcwd()))
    try:
        async with app.router.lifespan_context(app):
            raise AssertionError('invalid port accepted')
    except RuntimeError as error:
        assert str(error) == 'Invalid application configuration'
        assert error.__suppress_context__

with (patch('dotenv.load_dotenv'), patch('src.memory.embedding._ensure_pretrained_model_on_transformers'),
      patch('src.api.settings_ext.load_managed_preset_keys', load_keys),
      patch('uvicorn.run', lambda app, **kw: asyncio.run(start(app)))):
    runpy.run_path(os.path.join(sys.argv[1], 'server.py'), run_name='__main__')
"""
        for contents, success in ((f"api_key: !{self.key} value", True),
                                  (f"port: {self.key}", False), (f"log_level: {self.key}", False)):
            with self.subTest(field=contents.split(":")[0]):
                config.write_text(contents, encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", "-c", probe, str(Path(log.__file__).resolve().parents[2])],
                    cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=45,
                )
                self.assert_clean(result.stderr + result.stdout)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(result.returncode == 0, success, result.stderr)
                self.assertEqual("reached key loading" in result.stdout, success)
                self.assertTrue(result.stderr.strip())
                for path in root.rglob("*.log"):
                    self.assert_clean(path.read_text(encoding="utf-8"))

    def test_delete_withdraws_before_drain_and_before_same_name_reuse(self):
        from src.api import settings_ext

        profiles = Path("profiles").resolve()
        profiles.mkdir()
        card = profiles / "p1.json"
        card.write_text("{}", encoding="utf-8")
        batch, other = self.begin(), self.begin("p2")
        self.assertTrue(batch.capture("p1", "s1", self.body, approved=True))
        view = batch.read("p1")
        late = []

        async def stop(profile):
            self.assertEqual(view, {})
            self.assertFalse(batch.capture(profile, "s1", self.body, approved=True))
            late.append(self.begin(profile))
            self.assertTrue(late[0].capture(profile, "s1", self.body, approved=True))

        manager = SimpleNamespace(_current_id=None, remove_session=lambda pid: None)
        state = SimpleNamespace(session_manager=manager, ase_engine=SimpleNamespace(stop_session=stop))
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        with patch.object(settings_ext, "_PROFILES_DIR", str(profiles)):
            self.assertEqual(asyncio.run(settings_ext.delete_profile("p1", request)), {"ok": True})
        self.assertFalse(card.exists())
        card.write_text("{}", encoding="utf-8")
        self.assertIsNone(log.diagnostic_status("p1"))
        self.assertEqual(late[0].read("p1"), {})
        new = self.begin()
        for old in (batch, late[0]):
            self.assertFalse(old.capture("p1", "s1", self.body, approved=True))
        self.assertTrue(new.capture("p1", "s1", self.body, approved=True))
        self.assertTrue(other.capture("p2", "s1", self.body, approved=True))

    def test_replaced_card_during_deletion_keeps_its_new_grant(self):
        from src.api import settings_ext

        profiles = Path("profiles").resolve()
        profiles.mkdir()
        card = profiles / "p1.json"
        card.write_text("{}", encoding="utf-8")
        old = self.begin()

        async def replace(profile):
            replacement = profiles / "replacement.json"
            replacement.write_text("{}", encoding="utf-8")
            replacement.replace(card)
            self.assertTrue(self.begin(profile).capture(profile, "s1", self.body, approved=True))

        state = SimpleNamespace(session_manager=SimpleNamespace(_current_id=None),
                                ase_engine=SimpleNamespace(stop_session=replace))
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        with patch.object(settings_ext, "_PROFILES_DIR", str(profiles)):
            with self.assertRaises(settings_ext.HTTPException) as error:
                asyncio.run(settings_ext.delete_profile("p1", request))
        self.assertEqual(error.exception.status_code, 409)
        self.assertFalse(old.capture("p1", "s1", self.body, approved=True))
        self.assertIsNotNone(log.diagnostic_status("p1"))

    def test_secondary_request_and_reply(self):
        log.log_secondary_llm_call("portrait", [{"content": self.body}],
                                   "model-1", {"api_key": self.key}, "p1")
        log.log_secondary_llm_response("evolution", self.body, "model-1", "p1", 37)
        call = Path(log._SECONDARY_LLM_CALLS_LOG).read_text(encoding="utf-8")
        reply = Path(log._SECONDARY_LLM_RESPONSES_LOG).read_text(encoding="utf-8")
        self.assert_clean(call + reply)
        self.assertEqual(json.loads(call)["message_count"], 1)
        self.assertEqual(json.loads(reply)["duration_ms"], 37)

    def test_error_site_retained_without_dynamic_text(self):
        from src.utils.logging_config import _MetadataFormatter
        formatter = _MetadataFormatter()
        record = logging.LogRecord("src.api.chat", logging.ERROR, self.body, 72,
                                   self.key, (), None)
        rendered = formatter.format(record)
        self.assert_clean(rendered)
        self.assertIn("src.api.chat:72", rendered)

    def test_denying_a_source_purges_in_memory_diagnostic_copy(self):
        from src.memory.source_policy import SourcePolicy
        grant = log.begin_diagnostics("probe", "test", {"single:19"}, ttl_seconds=60)
        self.addCleanup(grant.close)
        self.assertTrue(grant.capture("probe", "single:19", self.body, approved=True))
        SourcePolicy(Path("probe")).restrict("single", 19, "deny_model")
        self.assertEqual(grant.read("probe"), {})

    def test_all_disk_sinks_and_ui_forwarding(self):
        data = {"input_text": self.body, "reason": self.body, "error_code": self.key,
                "model": self.key, "profile_id": self.body, "count": {"value": self.body},
                "status": self.body, "turn_count": 3, "session_id": "p1"}
        log.log_llm_call([data], self.key, data, "p1")
        log.log_llm_response("p1", self.body, self.key)
        log.log_chat_request("p1", self.body, self.body)
        log.log_error(self.body, self.key, data, "trace/" + self.body)
        log.log_app_event(self.body, **data)
        log.log_debug(self.key, **data)
        log.log_emotion_entry(data)
        log.log_affinity_entry(data)
        log.log_ui_debug(self.body, self.key, data, self.body)
        log.log_build_timings("p1", {"segments": {self.body: 5}}, 9, self.key)
        log.log_fact_add("p1", self.key, self.body, self.body, self.body, tags=[self.body])
        log.log_reflection_result("p1", "p1", self.body, self.body, 1, self.body, self.key, False, 1, 3)
        log.log_tts_request(self.body, self.key)
        log.log_vlm_result("p1", self.key, 1, self.body, 7)
        log.log_ase_error("p1", self.key)
        log.log_tool_websearch_result(self.body, self.key, 1, [{"url": self.key}], 2, self.body)
        files = list(Path(log._LOG_DIR).glob("*.log"))
        self.assertEqual(len(files), 14)
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assert_clean(text)
            self.assertTrue(text.strip())
            for line in text.splitlines():
                self.assertIn("event", json.loads(line))
        self.assertEqual(json.loads(Path(log._EMOTION_LOG).read_text())["turn_count"], 3)
        self.assertEqual(data["input_text"], self.body)

    def test_server_sdk_and_http_logging(self):
        from src.llm.openai_compat import OpenAICompatProvider

        output = io.StringIO()
        root = logging.getLogger()
        with ExitStack() as stack:
            stack.enter_context(patch.object(root, "handlers", [logging.StreamHandler(output)]))
            stack.enter_context(patch.object(root, "level", logging.DEBUG))
            for name in ("uvicorn", "uvicorn.access", "openai", "httpx", "httpcore"):
                logger = logging.getLogger(name)
                stack.enter_context(patch.object(logger, "level", logging.DEBUG))
                stack.enter_context(patch.object(logger, "handlers", [logging.StreamHandler(output)]))
            setup_app_logging(SimpleNamespace(log_level="debug"))
            for handler in root.handlers:
                stack.callback(handler.close)
            # Exercise the provider exception path without constructing a transport.
            provider = object.__new__(OpenAICompatProvider)
            provider.model = "model-1"
            provider._gen_kwargs = {}
            provider._extra_body = None
            error = RuntimeError(self.body + " " + self.key)
            completions = SimpleNamespace(create=AsyncMock(side_effect=error))
            provider.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
            response = asyncio.run(provider.chat([{"role": "user", "content": self.body}]))
            self.assertEqual(response, f"[LLM Error: {error}]")
            completions.create.assert_awaited_once()
            self.assert_clean(Path(log._APP_LOG).read_text(encoding="utf-8"))
            for name in ("src.api.chat", "src.core.user_portrait", "src.core.persona_evolution",
                         "src.memory.memory_manager", "uvicorn.error", "uvicorn.access",
                         "openai._base_client", "httpcore.http11", "httpx", "google.genai"):
                try:
                    raise ValueError(self.key)
                except ValueError:
                    logging.getLogger(name).exception("request %s", self.body, stack_info=True)
            self.assertIn("ERROR", output.getvalue())
            disk = Path(log._DEBUG_LOG).read_text(encoding="utf-8")
            self.assertIn("llm_chat_error", disk)
            self.assertIn("ERROR", disk)
            self.assert_clean(output.getvalue() + disk)
            self.assertNotIn("Traceback", output.getvalue() + disk)

    def test_portrait_and_evolution_keep_provider_result(self):
        from src.core import persona_evolution, user_portrait

        async def stream(messages):
            yield self.body

        config = SimpleNamespace(memory={}, get_analysis_preset=lambda: None,
                                 get_active_llm_preset=lambda: {"model": self.key})
        app = SimpleNamespace(state=SimpleNamespace(config=config))
        provider = SimpleNamespace(stream_chat=stream)
        with patch("src.llm.registry.get_provider", return_value=provider), \
                patch.object(user_portrait, "_load_profile_card", return_value={}):
            for module, role in ((user_portrait, "user_portrait_refresh"),
                                 (persona_evolution, "persona_evolve")):
                result = asyncio.run(module._llm_call([{"content": self.body}], app, role, "p1"))
                self.assertEqual(result, self.body)
        for path in (log._SECONDARY_LLM_CALLS_LOG, log._SECONDARY_LLM_RESPONSES_LOG):
            text = Path(path).read_text(encoding="utf-8")
            self.assert_clean(text)
            self.assertEqual([json.loads(line)["role"] for line in text.splitlines()],
                             ["user_portrait_refresh", "persona_evolve"])

    def begin(self, profile="p1", ttl=60):
        batch = log.begin_diagnostics(profile, "inspect sample", {"s1", "s2"}, ttl_seconds=ttl)
        self.addCleanup(batch.close)
        return batch

    def test_diagnostic_scope_and_close(self):
        batch = self.begin()
        self.assertEqual(batch.purpose, "inspect sample")
        self.assertLessEqual(batch.expires_at, log.time.time() + 60)
        self.assertEqual(log.diagnostic_status("p1"),
                         {"purpose": "inspect sample", "expires_at": batch.expires_at})
        self.assertIsNone(log.diagnostic_status("p2"))
        capture = batch.capture
        self.assertFalse(capture("p2", "s1", self.body, approved=True))
        self.assertFalse(capture("p1", "s3", self.body, approved=True))
        self.assertFalse(capture("p1", "s1", self.body))
        self.assertFalse(capture("p1", "s1", self.body, approved="false"))
        self.assertFalse(capture("p1", "s1", "Authorization: Bearer " + self.key, approved=True))
        self.assertFalse(capture("p1", "s1", "api_key=" + self.key, approved=True))
        self.assertFalse(capture("p1", "s1", "<think>" + self.body, approved=True))
        self.assertTrue(capture("p1", "s1", self.body, approved=True))
        self.assertEqual(batch.read("p2"), {})
        view = batch.read("p1")
        self.assertEqual(view, {"s1": self.body})
        log.log_secondary_llm_response("persona_evolve", self.key, "m1", "p1")
        self.assert_clean(Path(log._SECONDARY_LLM_RESPONSES_LOG).read_text())
        self.assertEqual(batch.read("p1"), {"s1": self.body})
        batch.close()
        self.assertEqual(view, {})
        self.assertIsNone(log.diagnostic_status("p1"))
        self.assertFalse(capture("p1", "s1", self.body, approved=True))
        self.assertEqual(batch.read("p1"), {})

    def test_withdrawal_and_replacement(self):
        batch, other = self.begin(), self.begin("p2")
        for source in ("s1", "s2"):
            self.assertTrue(batch.capture("p1", source, self.body, approved=True))
        self.assertTrue(other.capture("p2", "s1", self.body, approved=True))
        view = batch.read("p1")
        log.withdraw_diagnostics("p1", "s1")
        self.assertEqual(view, {"s2": self.body})
        self.assertEqual(batch.read("p1"), {"s2": self.body})
        self.assertFalse(batch.capture("p1", "s1", self.body, approved=True))
        log.withdraw_diagnostics("p1", "unresolved")
        self.assertEqual(batch.read("p1"), {})
        self.assertFalse(batch.capture("p1", "s2", self.body, approved=True))
        self.assertEqual(other.read("p2"), {"s1": self.body})
        current = self.begin("p2")
        self.assertEqual(other.read("p2"), {})
        other.close()
        self.assertTrue(current.capture("p2", "s1", self.body, approved=True))

    def test_expiry_and_invalid_grants(self):
        for ttl in (0, -1, 86401, float("nan"), True):
            with self.assertRaises(ValueError):
                self.begin(ttl=ttl)
        for args in (("", "inspect", {"s1"}), ("p1", " ", {"s1"}), ("p1", "inspect", set())):
            with self.assertRaises(ValueError):
                log.begin_diagnostics(*args, ttl_seconds=1)
        with patch.object(log, "Timer") as timer:
            batch = self.begin(ttl=86400)
            self.assertTrue(batch.capture("p1", "s1", self.body, approved=True))
            view = batch.read("p1")
            timer.return_value.start.assert_called_once()
            delay, expire = timer.call_args.args
            self.assertEqual(delay, 86400)
            expire()
            self.assertEqual(view, {})
            self.assertEqual(batch.read("p1"), {})
            self.assertFalse(batch.capture("p1", "s1", self.body, approved=True))
        batch = self.begin()
        self.assertTrue(batch.capture("p1", "s1", self.body, approved=True))
        with patch.object(log.time, "time", return_value=batch.expires_at):
            self.assertFalse(batch.capture("p1", "s2", self.body, approved=True))
        self.assertEqual(batch.read("p1"), {})
        batch = self.begin()
        self.assertTrue(batch.capture("p1", "s1", self.body, approved=True))
        with patch.object(log.time, "monotonic", return_value=log.time.monotonic() + 61):
            self.assertIsNone(log.diagnostic_status("p1"))
        self.assertEqual(batch.read("p1"), {})

    def test_restart_has_no_grant_or_files_and_preserves_history(self):
        legacy = Path(log._APP_LOG)
        legacy.parent.mkdir(parents=True)
        legacy.write_text("legacy", encoding="utf-8")
        batch = self.begin()
        self.assertTrue(batch.capture("p1", "s1", self.body, approved=True))
        probe = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from src.utils import debug_logger as log; "
            "print(log.diagnostic_status('p1'))"
        )
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", probe,
                                 str(Path(log.__file__).resolve().parents[2])],
                                capture_output=True, text=True, check=True, timeout=10)
        self.assertEqual(result.stdout.strip(), "None")
        batch.close()
        self.assertEqual([p for p in Path().rglob("*") if p.is_file()], [legacy])
        self.assertEqual(legacy.read_text(), "legacy")
