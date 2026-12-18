"""Offline voice protocol tests. No models, microphone, or profile files."""
import asyncio
import io
import threading
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import stt, ws_tts
from src.tts.gpt_sovits_provider import GptSoVitsProvider
from src.tts.text_preprocessor import preprocess_for_tts


class SpeechTextTests(unittest.TestCase):
    def test_balanced_asides_have_no_length_limit(self):
        for left, right in [("（", "）"), ("(", ")"), ("（", ")"), ("(", "）"), ("【", "】")]:
            for size in [0, 40, 41, 80, 81, 256, 5000]:
                with self.subTest(pair=left + right, length=size):
                    aside = left + "雨" * size + right
                    self.assertEqual(preprocess_for_tts("早。" + aside + "走吧！"), "早。走吧！")
                    self.assertEqual(preprocess_for_tts(aside), "")

    def test_nested_multiline_asides_and_unmatched_delimiters(self):
        text = "甲。（打开地图（纸质版）。\n【附注】放在桌上。）乙。(pause)（离开）丙。"
        self.assertEqual(preprocess_for_tts(text), "甲。乙。丙。")
        self.assertEqual(preprocess_for_tts("A) B (C"), "A) B (C")
        self.assertEqual(preprocess_for_tts("“再见！”"), "“再见！”")


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_split_header_and_odd_pcm_boundary(self):
        b = io.BytesIO()
        with wave.open(b, "wb") as w:
            w.setparams((1, 2, 32000, 0, 'NONE', ''))
            w.writeframes(b"12345678")
        data = b.getvalue()

        class Response:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            def raise_for_status(self):
                pass

            async def aiter_bytes(self):
                yield data[:19]
                yield data[19:47]
                yield data[47:]

        with patch("src.tts.gpt_sovits_provider.httpx.AsyncClient") as http:
            send = MagicMock()
            http.return_value.__aenter__.return_value.stream = send
            send.return_value = Response()
            provider = GptSoVitsProvider(ref_audio_path="sample.wav", prompt_text="Sample")
            text = "The lighthouse comes on at dusk. The ferry is almost here. " * 6
            for mode in (2, 3):
                with self.subTest(mode=mode):
                    send.reset_mock()
                    out = [part async for part in provider.stream_pcm(text, mode)]
                    self.assertEqual(out, [(32000, b"12"), (32000, b"345678")])
                    send.assert_called_once()
                    args = send.call_args.kwargs["json"]
                    self.assertEqual(args["streaming_mode"], mode)
                    self.assertEqual(args.get("batch_size"), 1)
                    self.assertEqual(args["text"], text)
                    self.assertEqual(args["ref_audio_path"], "sample.wav")
                    self.assertEqual(args["prompt_text"], "Sample")


class VoiceTests(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(ws_tts.router)
        self.app.include_router(stt.router)
        self.app.state.config = SimpleNamespace(
            default_tts="edge_tts", get_tts_voice=lambda: "system",
            tts_config={"gpt_sovits": {"streaming_mode": 3}},
            get_stt_config=lambda: {"enabled": True},
        )
        self.app.state.session_manager = SimpleNamespace(get_current=lambda: None)
        for name in ("log_tts_request", "log_tts_response"):
            self.enterContext(patch.object(ws_tts, name))
        self.load = self.enterContext(patch("src.config.profile_loader.ProfileLoader.load"))
        self.load.return_value = dict(tts_engine="gpt_sovits", gpt_sovits_ref_audio_path="sample.wav",
                                      gpt_sovits_ref_text="reference")

    def test_legacy_and_inheritance(self):
        class Provider:
            async def synthesize(self, text, **kwargs):
                return text.encode()

        with patch.object(ws_tts, "get_tts_provider", return_value=Provider()) as make:
            with TestClient(self.app).websocket_connect("/ws/tts") as ws:
                ws.send_text("hello")
                self.assertEqual(ws.receive_bytes(), b"hello")
                self.assertEqual(make.call_args.args[0]["type"], "edge_tts")
                ws.send_json({"profile_id": "other", "text": "hello"})
                self.assertEqual(ws.receive_bytes(), b"hello")
                cfg = make.call_args.args[0]
                self.assertEqual(cfg["type"], "gpt_sovits")
                self.assertTrue(cfg["ref_audio_path"].endswith("sample.wav"))
                self.assertEqual(cfg["prompt_text"], "reference")

    def test_stream_and_replay_send_only_dialogue_to_the_engine(self):
        class Echo:
            async def stream_pcm(self, text, mode):
                yield 32000, text.encode()

            async def synthesize(self, text):
                return text.encode()

        first = "（" + "翻看图册。" * 32 + "）"
        second = "(" + "a long pause. " * 12 + ")"
        with patch.object(ws_tts, "get_tts_provider", return_value=Echo()):
            with TestClient(self.app).websocket_connect("/ws/tts") as ws:
                ws.send_json({"op": "start", "turn": "a", "profile_id": "sample"})
                for text in (first, "第一页。" + second, "第二页。"):
                    ws.send_json({"op": "text", "turn": "a", "text": text})
                ws.send_json({"op": "finish", "turn": "a"})
                for expected in ("第一页。", "第二页。"):
                    self.assertEqual(ws.receive_json()["type"], "audio")
                    self.assertEqual(ws.receive_bytes().decode(), expected)
                self.assertEqual(ws.receive_json()["type"], "done")
                ws.send_json({"profile_id": "sample", "text": first + "第一页。" + second + "第二页。"})
                self.assertEqual(ws.receive_bytes().decode(), "第一页。第二页。")

    def test_punctuation_does_not_abort_remaining_audio(self):
        calls = []

        class Provider:
            async def stream_pcm(self, text, mode):
                calls.append(text)
                if not any(c.isalnum() for c in text):
                    raise ValueError("Unexpected non-speech request")
                yield 32000, text.encode()

        with patch.object(ws_tts, "get_tts_provider", return_value=Provider()):
            with TestClient(self.app).websocket_connect("/ws/tts") as ws:
                ws.send_json({"op": "start", "turn": "one", "profile_id": "sample"})
                for part in ("“开花了吗？", "”\n", "（点头）！", "…", "7", "开了。", "」"):
                    ws.send_json({"op": "text", "turn": "one", "text": part})
                ws.send_json({"op": "finish", "turn": "one"})
                for text in ("“开花了吗？", "7", "开了。"):
                    self.assertEqual(ws.receive_json()["type"], "audio")
                    self.assertEqual(ws.receive_bytes(), text.encode())
                self.assertEqual(ws.receive_json(), {"type": "done", "turn": "one"})
                self.assertEqual(calls, ["“开花了吗？", "7", "开了。"])

    def test_empty_turn_skips_startup_but_real_stream_failure_is_reported(self):
        class BrokenProvider:
            async def stream_pcm(self, text, mode):
                yield 32000, b"data"
                raise ValueError("Incomplete GPT-SoVITS stream")

        with patch.object(ws_tts, "ensure_local") as start, \
                patch.object(ws_tts, "get_tts_provider", return_value=BrokenProvider()):
            with TestClient(self.app).websocket_connect("/ws/tts") as ws:
                for turn, text in (("empty", "（点头）…”\n"), ("real", "继续。")):
                    ws.send_json({"op": "start", "turn": turn, "profile_id": "sample"})
                    ws.send_json({"op": "text", "turn": turn, "text": text})
                    ws.send_json({"op": "finish", "turn": turn})
                    if turn == "empty":
                        self.assertEqual(ws.receive_json(), {"type": "done", "turn": turn})
                        start.assert_not_awaited()
                    else:
                        self.assertEqual(ws.receive_json()["type"], "audio")
                        self.assertEqual(ws.receive_bytes(), b"data")
                        self.assertEqual(ws.receive_json(), {"type": "error", "turn": turn})

    def test_stop_cancels_stream_and_next_turn_plays(self):
        closed = threading.Event()

        class Provider:
            async def stream_pcm(self, text, mode):
                yield 32000, text.encode()
                if text == "first":
                    try:
                        await asyncio.sleep(60)
                    finally:
                        closed.set()

        with patch.object(ws_tts, "get_tts_provider", return_value=Provider()):
            with TestClient(self.app).websocket_connect("/ws/tts") as ws:
                for turn in ("first", "next"):
                    ws.send_json({"op": "start", "turn": turn, "profile_id": "fixture"})
                    ws.send_json({"op": "text", "turn": turn, "text": turn})
                    ws.send_json({"op": "finish", "turn": turn})
                    self.assertEqual(ws.receive_json(), {"type": "audio", "rate": 32000, "turn": turn})
                    self.assertEqual(ws.receive_bytes(), turn.encode())
                    if turn == "first":
                        ws.send_json({"op": "cancel"})
                self.assertTrue(closed.is_set())
                self.assertEqual(ws.receive_json(), {"type": "done", "turn": "next"})

    def test_live_short_answer_only_sent_at_endpoint(self):
        class Detector:
            n = 0

            def accept_waveform(self, samples):
                self.n += 1

            def is_speech_detected(self):
                return self.n > 3

            def empty(self):
                return self.n < 6

            def reset(self):
                self.n = 0

        with patch.object(stt, "_new_vad", return_value=Detector()), \
                patch.object(stt, "_get_sherpa_recognizer", return_value=object()), \
                patch.object(stt, "_decode", return_value="停！") as decode:
            with TestClient(self.app).websocket_connect("/ws/stt") as ws:
                self.assertEqual(ws.receive_json()["type"], "ready")
                for _ in range(6):
                    ws.send_bytes(bytes(1024))
                self.assertEqual(ws.receive_json()["type"], "speech")
                self.assertEqual(ws.receive_json(), {"type": "final", "text": "停！"})
                self.assertEqual(len(decode.call_args.args[0]), 6 * 512)
        self.assertEqual(stt._filter_noise("。", 1), "")
        self.assertEqual(stt._filter_noise("典", 1), "典")
        self.assertEqual(stt._filter_noise("典", 2), "")


    def test_half_launcher_writes_only_derived_cuda_config(self):
        import tempfile
        from pathlib import Path
        import yaml
        from src.api import setup_guide

        with tempfile.TemporaryDirectory() as td, patch.object(setup_guide, "get_project_root", return_value=td):
            engine = Path(td) / "test engine"
            original = engine / "GPT_SoVITS/configs/tts_infer.yaml"
            original.parent.mkdir(parents=True)
            (engine / "runtime").mkdir()
            (engine / "runtime/python.exe").touch()
            (engine / "api_v2.py").touch()
            before = "custom:\n  device: cuda\n  is_half: false\n  version: v2\n"
            original.write_text(before, encoding="utf-8")
            options = {"dir": str(engine), "port": 12345}
            cfg = SimpleNamespace(tts_config={"gpt_sovits": options})
            self.assertIsNone(setup_guide._half_launch_args(cfg))
            options["half_precision"] = True
            args, cwd = setup_guide._half_launch_args(cfg)
            self.assertEqual(cwd, engine)
            self.assertIn("12345", args)
            self.assertEqual(original.read_text(encoding="utf-8"), before)
            custom = yaml.safe_load(Path(args[-1]).read_text(encoding="utf-8"))["custom"]
            self.assertEqual(custom, {"device": "cuda", "is_half": True, "version": "v2"})
            options["host"] = "remote.invalid"
            with self.assertRaises(ValueError):
                setup_guide._half_launch_args(cfg)

    def test_voice_options_are_validated(self):
        from src.api.settings_ext import TTSSaveBody, ProfileUpdateBody
        self.assertEqual(TTSSaveBody(gptsovits_stream=0).gptsovits_stream, 0)
        self.assertTrue(TTSSaveBody(gptsovits_half=True).gptsovits_half)
        with self.assertRaises(ValueError):
            TTSSaveBody(gptsovits_stream=9)
        with self.assertRaises(ValueError):
            ProfileUpdateBody(display_name="Fixture", tts_engine="unsupported")
