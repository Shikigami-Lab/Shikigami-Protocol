import asyncio
import logging
from functools import lru_cache
import struct

import httpx

from src.tts.base import TTSProvider

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _ssl_context():
    # httpx builds a trust store even for a local HTTP URL. On Windows,
    # rebuilding it for every phrase can cost more than the first PCM frame.
    return httpx.create_ssl_context(trust_env=False)


async def _client():
    context = await asyncio.to_thread(_ssl_context)
    return httpx.AsyncClient(verify=context, timeout=httpx.Timeout(60, connect=3), trust_env=False)


class GptSoVitsProvider(TTSProvider):
    """GPT-SoVITS local TTS provider.

    Calls the GPT-SoVITS HTTP API (default: http://127.0.0.1:9880/tts).
    Per-character voice samples (ref_text / ref_audio_path) are injected
    by ws_tts.py from the active session's profile card.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9880,
        text_lang: str = "zh",
        prompt_text: str = "",
        prompt_lang: str = "zh",
        ref_audio_path: str = "",
        speed_factor: float = 1.0,
        temperature: float = 1.0,
        top_p: float = 1.0,
        top_k: int = 15,
        repetition_penalty: float = 1.35,
        **kwargs,
    ):
        self.base_url = f"http://{host}:{port}"
        self.text_lang = text_lang
        self.prompt_text = prompt_text
        self.prompt_lang = prompt_lang
        self.ref_audio_path = ref_audio_path
        self.speed_factor = speed_factor
        self.temperature = temperature
        self.top_p = top_p
        self.top_k = top_k
        self.repetition_penalty = repetition_penalty

    def _payload(self, text):
        payload = {
            "text": text,
            "text_lang": self.text_lang,
            "speed_factor": self.speed_factor,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "top_k": self.top_k,
            "repetition_penalty": self.repetition_penalty,
        }
        if self.prompt_text:
            payload["prompt_text"] = self.prompt_text
            payload["prompt_lang"] = self.prompt_lang
        if self.ref_audio_path:
            payload["ref_audio_path"] = self.ref_audio_path
        return payload

    async def stream_pcm(self, text, mode):
        """api_v2 streams a PCM wave header then mono signed 16-bit frames."""
        # API v2 can split a long reply into several sentences. Its streaming
        # decoder consumes one sentence at a time, even on builds defaulting
        # to larger batches. Keep the entire reply in a single HTTP request.
        params = dict(self._payload(text), media_type="wav", streaming_mode=mode, batch_size=1)
        async with await _client() as client:
            async with client.stream("POST", f"{self.base_url}/tts", json=params) as response:
                response.raise_for_status()
                pending = bytearray()
                rate = None
                async for chunk in response.aiter_bytes():
                    pending.extend(chunk)
                    if not rate:
                        if len(pending) < 44:
                            continue
                        fmt, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", pending, 20)
                        if (pending[:4] != b"RIFF" or pending[8:16] != b"WAVEfmt "
                                or pending[36:40] != b"data" or (fmt, channels, bits) != (1, 1, 16)
                                or not 8000 <= rate <= 96000):
                            raise ValueError("Expected mono PCM16 WAV from GPT-SoVITS")
                        del pending[:44]
                    size = len(pending) & ~1
                    if size:
                        yield rate, bytes(pending[:size])
                        del pending[:size]
                if not rate or pending:
                    raise ValueError("Incomplete GPT-SoVITS stream")

    async def synthesize(self, text: str, **kwargs) -> bytes:
        payload = self._payload(text)
        try:
            async with await _client() as client:
                r = await client.post(f"{self.base_url}/tts", json=payload)
                r.raise_for_status()
                return r.content
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise
        except Exception as e:
            logger.warning(f"[GptSoVits] synthesize failed: {e}")
            return b""
