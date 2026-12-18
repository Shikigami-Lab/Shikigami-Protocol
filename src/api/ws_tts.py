import asyncio
import json
import logging
import os
from contextlib import suppress
from typing import Optional

import httpx
from src.tts.local_service import ensure_local, VoiceStartupError, endpoint, LOCAL
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from src.tts.registry import get_tts_provider
from src.tts.text_preprocessor import preprocess_for_tts
from src.tts.instruct_builder import build_instruct
from src.utils.debug_logger import log_tts_request, log_tts_response
from src.utils.paths import get_project_root

logger = logging.getLogger(__name__)
router = APIRouter()


def _resolve_ref_audio_path(path: str) -> str:
    """将相对路径解析为相对于项目根；绝对路径原样返回。"""
    if not (path and path.strip()):
        return path or ""
    path = path.strip()
    if os.path.isabs(path):
        return path
    return os.path.normpath(os.path.join(get_project_root(), path))


def _build_tts_config(websocket: WebSocket, profile_id_override: Optional[str] = None) -> dict:
    """Build the TTS config dict from app config + profile (session or override).

    When profile_id_override is set (e.g. group chat replay), use that profile's
    TTS overrides; otherwise use the current session's profile.
    """
    app = websocket.scope["app"]
    config = app.state.config
    profile_id = profile_id_override
    if not profile_id:
        session = app.state.session_manager.get_current()
        profile_id = session.profile_id if session else None
    profile = {}
    if profile_id:
        from src.config.profile_loader import ProfileLoader
        if not isinstance(profile_id, str) or any(c in profile_id for c in "/\\:"):
            raise ValueError("Invalid voice profile")
        profile = ProfileLoader().load(profile_id)
    engine = profile.get("tts_engine") or config.default_tts
    cfg = {**config.tts_config.get(engine, {}), "type": engine}
    if engine == "edge_tts":
        cfg["voice"] = config.get_tts_voice()
    elif engine == "gpt_sovits":
        if profile.get("gpt_sovits_ref_text"):
            cfg["prompt_text"] = profile["gpt_sovits_ref_text"]
        if profile.get("gpt_sovits_ref_audio_path"):
            cfg["ref_audio_path"] = profile["gpt_sovits_ref_audio_path"]
        cfg.setdefault("streaming_mode", 2)
    elif engine == "kokoro":
        for key in ("voice", "lang"):
            if profile.get("kokoro_" + key):
                cfg[key] = profile["kokoro_" + key]
    elif engine == "qwen3_tts":
        for key in ("speaker", "instruct", "voice_description", "ref_text", "ref_audio_path"):
            value = profile.get("qwen3_tts_" + key)
            if not value and key.startswith("ref_"):
                value = profile.get("gpt_sovits_" + key)
            if value:
                cfg[key] = value
    if cfg.get("ref_audio_path"):
        cfg["ref_audio_path"] = _resolve_ref_audio_path(cfg["ref_audio_path"])
    return cfg


def _get_emotion_instruct_override(websocket: WebSocket) -> str:
    """为 Qwen3-TTS 等提供情绪→instruct 扩展；预留后续 speed/pitch 等。"""
    try:
        app = websocket.scope.get("app")
        if not (app and hasattr(app, "state")):
            return ""
        emotion_engine = getattr(app.state, "emotion_engine", None)
        sm = getattr(app.state, "session_manager", None)
        if not emotion_engine or not sm:
            return ""
        session = sm.get_current()
        if not session:
            return ""
        state = emotion_engine.load_state(session)
        primary = (state.get("primary_emotion") or "").strip()
        if not primary:
            return ""
        from src.config.profile_loader import ProfileLoader
        profile = ProfileLoader().load(session.profile_id)
        emotion_zh = None
        if profile.get("emotion_config") and isinstance(profile["emotion_config"], dict):
            emotion_zh = profile["emotion_config"].get("emotion_zh_descriptions")
        return build_instruct(
            emotion=primary,
            profile_emotion_zh_descriptions=emotion_zh,
            base_instruct=None,
        )
    except Exception as e:
        logger.debug("[ws/tts] emotion instruct: %s", e)
        return ""


async def _synthesize(ws, cfg, text, turn):
    engine = cfg["type"]
    if engine not in ("edge_tts", "gpt_sovits", "kokoro", "qwen3_tts"):
        raise ValueError("Speech disabled")
    provider = get_tts_provider(cfg)
    mode = cfg.get("streaming_mode", 2)
    if engine == "gpt_sovits" and turn and mode in (2, 3):
        size = 0
        async for rate, pcm in provider.stream_pcm(text, mode):
            if not size:
                await ws.send_json({"turn": turn, "type": "audio", "rate": rate})
            await ws.send_bytes(pcm)
            size += len(pcm)
        return size

    kwargs = {}
    if engine == "qwen3_tts":
        kwargs["instruct_override"] = _get_emotion_instruct_override(ws)
    audio = await provider.synthesize(text, **kwargs)
    if audio:
        if turn:
            await ws.send_json({"turn": turn, "type": "audio", "rate": 0})
        await ws.send_bytes(audio)
    return len(audio or b"")


async def _render(ws, turn, profile, queue):
    cfg = {}
    try:
        cfg = _build_tts_config(ws, profile)
        first = True
        voice = cfg.get("ref_audio_path") or cfg.get("voice") or cfg["type"]
        while True:
            raw = await queue.get()
            if raw is None:
                break
            text = preprocess_for_tts(raw)
            # Stripping a stage direction can leave only quotes or punctuation.
            # Skip before starting a service or asking it for an empty stream.
            if not any(char.isalnum() for char in text):
                continue
            if first and cfg["type"] == "gpt_sovits":
                async def starting():
                    if turn:
                        await ws.send_json({"turn": turn, "type": "starting"})
                await ensure_local(ws, cfg, starting=starting)
                first = False
            log_tts_request(text=text, voice=voice)
            try:
                size = await _synthesize(ws, cfg, text, turn)
                if not size:
                    raise ValueError("No audio returned")
            except Exception as exc:
                log_tts_response(text=text, voice=voice, audio_bytes=0, success=False, error=str(exc))
                raise
            log_tts_response(text=text, voice=voice, audio_bytes=size, success=True)
        if turn:
            await ws.send_json({"turn": turn, "type": "done"})
    except Exception as exc:
        logger.warning("[ws/tts] synthesis error: %s", exc)
        if turn:
            error = {"turn": turn, "type": "error"}
            if isinstance(exc, VoiceStartupError):
                error["code"] = exc.code
            elif cfg.get("type") == "gpt_sovits" and isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                error["code"] = "voice_unreachable"
            await ws.send_json(error)


async def _warm_local(ws):
    # Never send a warm-up sample to an external service.
    cfg = _build_tts_config(ws)
    if cfg["type"] != "gpt_sovits" or cfg.get("host", "127.0.0.1") not in (*LOCAL, "::1"):
        return
    managed = await ensure_local(ws, cfg)
    if not managed:
        host, port = endpoint(cfg)
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=2)
            writer.close()
            await writer.wait_closed()
        except (OSError, asyncio.TimeoutError) as exc:
            raise VoiceStartupError("voice_unreachable") from exc
    provider = get_tts_provider(cfg)
    if not await provider.synthesize("你好。"):
        raise RuntimeError("Warm-up failed")


@router.websocket("/ws/tts")
async def tts_websocket(websocket: WebSocket):
    """One cancellable utterance per connection. Legacy clients receive whole files."""
    await websocket.accept()
    worker = warmup = None
    turn = None
    queue = None

    async def cancel(task):
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    async def warm():
        try:
            await _warm_local(websocket)
        except Exception as exc:
            logger.warning("[ws/tts] preheat: %s", exc)
            if isinstance(exc, VoiceStartupError):
                return exc.code

    async def run(current, profile, parts):
        nonlocal warmup
        if warmup:
            pending = warmup
            stale = pending.done()
            code = await asyncio.shield(pending)
            if pending is warmup:
                warmup = None
            if code and not stale:
                await websocket.send_json({"turn": current, "type": "error", "code": code})
                return
        await _render(websocket, current, profile, parts)

    try:
        while True:
            raw = await websocket.receive_text()
            msg = {}
            if raw.lstrip().startswith("{"):
                with suppress(ValueError):
                    msg = json.loads(raw)
            op = msg.get("op")
            if op == "warm":
                if (not warmup or warmup.done()) and (not worker or worker.done()):
                    warmup = asyncio.create_task(warm())
            elif op in ("start", "cancel"):
                await cancel(worker)
                worker = turn = queue = None
                if op == "start" and msg.get("turn"):
                    turn = msg["turn"]
                    queue = asyncio.Queue(maxsize=128)
                    worker = asyncio.create_task(run(turn, msg.get("profile_id"), queue))
            elif op in ("text", "finish"):
                if turn and msg.get("turn") == turn and not worker.done():
                    if queue.full():
                        await cancel(worker)
                        await websocket.send_json({"turn": turn, "type": "error"})
                    else:
                        queue.put_nowait(msg.get("text", "") if op == "text" else None)
            elif not op:
                legacy = asyncio.Queue()
                legacy.put_nowait(msg["text"] if "profile_id" in msg else raw)
                legacy.put_nowait(None)
                await _render(websocket, None, msg.get("profile_id"), legacy)
    except WebSocketDisconnect:
        pass
    finally:
        await cancel(worker)
        await cancel(warmup)
