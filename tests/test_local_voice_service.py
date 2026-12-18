import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from src.api import ws_tts
from src.tts import local_service as voice


class LocalSpeechTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.options = {"type": "gpt_sovits", "host": "127.0.0.1", "port": 9987, "dir": "saved"}
        self.app = SimpleNamespace(state=SimpleNamespace(
            config=SimpleNamespace(tts_config={"gpt_sovits": self.options})))
        self.req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"origin": "http://localhost:7000", "host": "localhost:7000"},
            scope={"app": self.app}, send_json=AsyncMock(), send_bytes=AsyncMock())
        self.proc = Mock(returncode=None)
        self.proc.poll.return_value = None
        self.spawn = self.enterContext(patch.object(voice, "spawn_bundle", return_value=self.proc))
        self.probe = self.enterContext(patch.object(voice, "listening", return_value=False))
        self.enterContext(patch.object(voice, "bundle_dir", return_value="saved"))

    async def test_existing_listener_is_reused_and_not_terminated(self):
        self.probe.return_value = True
        self.assertTrue(await voice.ensure_local(self.req, self.options))
        voice.stop_owned(self.app)
        self.spawn.assert_not_called()
        self.proc.terminate.assert_not_called()

    async def test_no_start_for_external_client_host_origin_or_preview_endpoint(self):
        for host, origin, options in [
            ("192.0.2.2", "http://localhost:7000", self.options),
            ("127.0.0.1", "https://example.invalid", self.options),
            ("127.0.0.1", "http://localhost:7000", dict(self.options, port=9988)),
            ("127.0.0.1", "http://localhost:7000", dict(self.options, host="example.invalid")),
        ]:
            self.req.client.host = host
            self.req.headers["origin"] = origin
            self.assertFalse(await voice.ensure_local(self.req, options))
        self.spawn.assert_not_called()
        self.probe.assert_not_called()

    async def test_cancel_and_concurrent_speakers_share_one_process(self):
        ready = asyncio.Event()
        async def starting():
            ready.set()
        task = asyncio.create_task(voice.ensure_local(self.req, self.options, starting=starting))
        await asyncio.wait_for(ready.wait(), timeout=3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.proc.terminate.assert_not_called()
        self.probe.side_effect = [False, True, True, True]
        self.assertEqual([True, True], await asyncio.gather(*[
            voice.ensure_local(self.req, self.options) for _ in range(2)]))
        self.spawn.assert_called_once_with(self.app.state.config, "saved")
        voice.stop_owned(self.app)
        self.proc.terminate.assert_called_once()

    async def test_timeout_and_early_exit_do_not_report_success(self):
        with self.assertRaisesRegex(voice.VoiceStartupError, "voice_start_timeout"):
            await voice.ensure_local(self.req, self.options, timeout=0)
        self.proc.poll.return_value = 1
        with self.assertRaisesRegex(voice.VoiceStartupError, "voice_start_failed"):
            await voice.ensure_local(self.req, self.options)

    async def test_first_text_waits_before_synthesis_and_keeps_its_voice(self):
        for mode in [0, 2, 3]:
            self.probe.side_effect = [False, True]
            cfg = dict(self.options, streaming_mode=mode, ref_audio_path="sample.wav", prompt_text="Example")
            synth = AsyncMock(return_value=32)
            with patch.object(ws_tts, "_build_tts_config", return_value=cfg), \
                    patch.object(ws_tts, "_synthesize", synth), \
                    patch.object(ws_tts, "log_tts_request"), patch.object(ws_tts, "log_tts_response"):
                q = asyncio.Queue()
                for part in ("First.", "Second.", None):
                    q.put_nowait(part)
                self.req.send_json.reset_mock()
                await ws_tts._render(self.req, "aa", "fixture", q)
                self.assertEqual([args[0][0]["type"] for args in self.req.send_json.call_args_list],
                                 ["starting", "done"])
                self.assertEqual(synth.await_count, 2)
                self.assertIs(synth.await_args_list[0].args[1], cfg)

    async def test_unreachable_is_distinct_from_generic_failure(self):
        self.probe.return_value = True
        for error, code in [(httpx.ConnectError("unreachable"), "voice_unreachable"), (ValueError(), None)]:
            with patch.object(ws_tts, "_build_tts_config", return_value=self.options), \
                    patch.object(ws_tts, "_synthesize", side_effect=error), \
                    patch.object(ws_tts, "log_tts_request"), patch.object(ws_tts, "log_tts_response"):
                q = asyncio.Queue()
                q.put_nowait("Example")
                await ws_tts._render(self.req, "a", "fixture", q)
                msg = self.req.send_json.await_args.args[0]
                self.assertEqual(msg["type"], "error")
                self.assertEqual(msg.get("code"), code)
