"""
STT API — 服务端语音识别（SenseVoice / sherpa-onnx）

POST /stt：接收 WAV 音频（multipart/form-data 字段 "audio" 或 application/octet-stream），
转写后返回 { "text": "..." }；错误时 { "error": "..." }。

前端通过 _blobToWav() 将录音转为 16kHz mono WAV 后发送。
"""

import asyncio
import io
import logging
import os
import re
import threading
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from src.utils.paths import get_models_root, resolve_sense_voice_model_dir

logger = logging.getLogger(__name__)
router = APIRouter()

# ── sherpa-onnx SenseVoice 单例 ───────────────────────────────────────────────
_sherpa_recognizer = None
_sherpa_recognizer_config = None

# SenseVoice 情绪/语言标签，如 <|HAPPY|><|zh|> — 转写后去掉
_SENSE_VOICE_TAG_RE = re.compile(r"<\|[^|]+\|>")

# SenseVoice 对静默/噪声常产生的幻觉字符串（单个韩文字等）
_NOISE_HALLUCINATIONS = frozenset(["그", "그.", "그리", "네", "あ", "え", "ん"])


def _resolve_sherpa_model_dir(cfg_model_path: str) -> str:
    """返回可用的 sherpa-onnx SenseVoice 模型目录（绝对路径），未找到返回空串。"""
    return resolve_sense_voice_model_dir(cfg_model_path or "")


_load_lock = threading.Lock()


def _get_sherpa_recognizer(request):
    with _load_lock:
        return _load_recognizer(request)


def _load_recognizer(request):
    """懒加载 sherpa-onnx SenseVoice；配置变更时重新加载。"""
    global _sherpa_recognizer, _sherpa_recognizer_config
    config = request.app.state.config
    stt_cfg = config.get_stt_config()
    if not stt_cfg.get("enabled"):
        return None

    cfg_path = (stt_cfg.get("model_path") or "").strip()
    model_dir = _resolve_sherpa_model_dir(cfg_path)
    if not model_dir:
        logger.warning("[STT] sherpa-onnx SenseVoice 模型目录未找到，请下载到 models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue")
        return None

    num_threads = int(stt_cfg.get("num_threads", 4))
    lang = request.query_params.get("lang", stt_cfg.get("language", "auto"))
    language = lang if lang in {"zh", "en", "ja", "ko", "yue"} else "auto"
    current_key = (model_dir, num_threads, language)
    if _sherpa_recognizer is not None and _sherpa_recognizer_config == current_key:
        return _sherpa_recognizer

    try:
        import sherpa_onnx
    except ImportError:
        logger.warning("[STT] sherpa_onnx 未安装，请 pip install sherpa-onnx")
        return None

    # 优先 INT8 量化模型，回退到 FP32
    model_file = os.path.join(model_dir, "model.int8.onnx")
    if not os.path.isfile(model_file):
        model_file = os.path.join(model_dir, "model.onnx")
    tokens_file = os.path.join(model_dir, "tokens.txt")

    if not os.path.isfile(model_file):
        logger.warning("[STT] 未找到 model.int8.onnx / model.onnx: %s", model_dir)
        return None
    if not os.path.isfile(tokens_file):
        logger.warning("[STT] 未找到 tokens.txt: %s", model_dir)
        return None

    try:
        _sherpa_recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=model_file,
            tokens=tokens_file,
            use_itn=True, language=language,
            num_threads=num_threads,
            debug=False,
        )
        _sherpa_recognizer_config = current_key
        logger.info("[STT] sherpa-onnx SenseVoice 已加载: %s (threads=%d)", model_dir, num_threads)
        return _sherpa_recognizer
    except Exception as e:
        logger.exception("[STT] 加载 sherpa-onnx 失败: %s", e)
        return None


def _transcribe_sherpa_sync(audio_path, recognizer) -> str:
    """
    执行 sherpa-onnx SenseVoice 转写。
    输入必须是 WAV（前端 _blobToWav() 已转换）。
    使用 soundfile 读取 PCM，无需 ffmpeg。
    """
    import numpy as np

    # 读取 WAV → float32 PCM
    try:
        import soundfile as sf
        samples, sample_rate = sf.read(audio_path, dtype="float32", always_2d=False)
    except Exception:
        # soundfile 读取失败时用 scipy 兜底（仅 WAV）
        import scipy.io.wavfile as wf
        sample_rate, data = wf.read(audio_path)
        samples = data.astype(np.float32) / (32768.0 if data.dtype == np.int16 else 1.0)

    # SenseVoice 要求 16kHz mono
    if samples.ndim > 1:
        samples = samples[:, 0]  # 取第一声道
    if sample_rate != 16000:
        ratio = 16000 / sample_rate
        new_len = int(len(samples) * ratio)
        samples = np.interp(
            np.linspace(0, len(samples) - 1, new_len),
            np.arange(len(samples)),
            samples,
        ).astype(np.float32)
        sample_rate = 16000

    return _decode(samples, recognizer)


def _decode(samples, recognizer):
    sample_rate = 16000
    stream = recognizer.create_stream()
    stream.accept_waveform(sample_rate, samples)
    recognizer.decode_stream(stream)
    text = _SENSE_VOICE_TAG_RE.sub("", stream.result.text).strip()
    return text


def _filter_noise(text: str, min_chars: int) -> str:
    """过滤 SenseVoice 对静默/噪声产生的幻觉输出。"""
    if not text:
        return ""
    # 已知幻觉字符串黑名单
    if text in _NOISE_HALLUCINATIONS:
        return ""
    # 最小字符数过滤（去标点后计算）
    if min_chars > 0:
        clean = re.sub(r"[\s\W]", "", text)
        if len(clean) < min_chars:
            return ""
    return text


# ── 端点 ──────────────────────────────────────────────────────────────────────

@router.get("/stt/config")
async def stt_config(request: Request):
    """返回 STT 配置，供前端显示/隐藏麦克风按钮。"""
    stt_cfg = request.app.state.config.get_stt_config()
    return {
        "enabled": stt_cfg.get("enabled", False),
        "language": stt_cfg.get("language", "zh"),
        "silero": _vad_path().is_file(),
    }


@router.post("/stt")
async def stt_transcribe(
    request: Request,
    audio: Optional[UploadFile] = File(None),
):
    """
    接收 WAV 音频并用 SenseVoice 转写为文字。
    请求：multipart/form-data 字段 "audio" 或 body 为 application/octet-stream。
    响应：{ "text": "识别结果" } 或 { "error": "..." }。
    """
    config = request.app.state.config
    stt_cfg = config.get_stt_config()
    if not stt_cfg.get("enabled"):
        return JSONResponse(
            status_code=503,
            content={
                "error": "STT 未启用：请在「设置 → 语音 → 语音识别」打开「服务端语音识别」，或于 config/app.yaml 设置 stt.enabled: true",
            },
        )

    body = None
    if audio:
        body = await audio.read()
    if not body:
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            # FastAPI 已消费请求流用于解析表单；字段名不对时 audio 为 None，
            # 再读 request.body() 会抛 RuntimeError("Stream consumed")。
            return JSONResponse(
                status_code=400,
                content={"error": 'multipart 表单中未找到音频：字段名应为 "audio"，或直接以 application/octet-stream 发送原始 WAV 字节'},
            )
        try:
            body = await request.body()
        except RuntimeError:
            return JSONResponse(
                status_code=400,
                content={"error": '请求体不可读：请以 multipart 字段 "audio" 或 application/octet-stream 原始字节发送 WAV 音频'},
            )
    if not body:
        return JSONResponse(status_code=400, content={"error": "未收到音频数据"})

    recognizer = await asyncio.to_thread(_get_sherpa_recognizer, request)
    if recognizer is None:
        return JSONResponse(
            status_code=503,
            content={"error": "SenseVoice 模型不可用，请下载模型到 models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue"},
        )

    try:
        text = await asyncio.to_thread(_transcribe_sherpa_sync, io.BytesIO(body), recognizer)
        # An explicit mic recording can carry an intentional single word.
        minimum = 1 if request.query_params.get("short") == "1" else int(stt_cfg.get("min_chars", 2))
        text = _filter_noise(text, minimum)
        return {"text": text or ""}
    except Exception as e:
        logger.exception("[STT] 转写失败: %s", e)
        return JSONResponse(status_code=500, content={"error": str(e)})

def _vad_path():
    return Path(get_models_root()) / "silero_vad.onnx"


def _new_vad(pause_ms, max_ms):
    import hashlib
    import sherpa_onnx

    path = _vad_path()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != "2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f":
        raise ValueError("Invalid Silero VAD v5.1.2 file")
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(path)
    cfg.silero_vad.min_speech_duration = 0.096
    cfg.silero_vad.min_silence_duration = pause_ms / 1000
    cfg.silero_vad.max_speech_duration = max_ms / 1000
    return sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=135)


@router.websocket("/ws/stt")
async def live_stt(ws: WebSocket):
    """16 kHz mono PCM16. Only VAD-confirmed final segments are submitted."""
    await ws.accept()
    try:
        import numpy as np

        pause = max(300, min(5000, int(ws.query_params.get("pause", 500))))
        limit = max(5000, min(120000, int(ws.query_params.get("limit", 30000))))
        recognizer = await asyncio.to_thread(_get_sherpa_recognizer, ws)
        if not recognizer:
            await ws.close(code=1013)
            return
        vad = await asyncio.to_thread(_new_vad, pause, limit)
        await ws.send_json({"type": "ready"})
        # Keep a half-second lead-in, including the sound that triggered barge-in.
        lead = bytearray()
        speaking = False
        next_preview = 0
        while True:
            packet = await ws.receive_bytes()
            if len(packet) != 1024:
                await ws.close(code=1003)
                return
            lead.extend(packet)
            samples = np.frombuffer(packet, dtype="<i2").astype("float32") / 32768
            vad.accept_waveform(samples)
            if not speaking and (vad.is_speech_detected() or not vad.empty()):
                speaking = True
                next_preview = len(lead) + 32000
                await ws.send_json({"type": "speech"})
            if not speaking:
                del lead[:-16000]
                continue
            final = not vad.empty() or len(lead) > (limit + 500) * 32
            if not final and len(lead) < next_preview:
                continue
            # SenseVoice is offline. Decode a bounded number of intermediate
            # snapshots, then decode the whole utterance at the endpoint.
            if not final and next_preview > 32000 * 10:
                continue
            next_preview += 48000
            audio = np.frombuffer(bytes(lead), dtype="<i2").astype("float32") / 32768
            text = await asyncio.to_thread(_decode, audio, recognizer)
            await ws.send_json({"type": "final" if final else "partial",
                                "text": _filter_noise(text, 1)})
            if final:
                lead.clear()
                vad.reset()
                speaking = False
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("Live STT unavailable: %s", exc)
        await ws.close(code=1011)
