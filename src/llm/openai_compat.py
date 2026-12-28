from src.usage.recorder import attempt, observe_retry, send
import asyncio
from functools import lru_cache
import logging
import traceback
from typing import AsyncGenerator, Dict, List, Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from openai import AsyncOpenAI, DefaultAsyncHttpxClient

from src.llm.base import LLMProvider
from src.llm.message_normalization import normalize_messages as _normalize_messages
from src.llm.think_filter import ThinkTagFilter, strip_think_tags
from src.utils.debug_logger import log_error, log_debug

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _ssl_context():
    """Loading the certificate bundle takes far longer than building the rest of a client."""
    return httpx.create_ssl_context()


class _HttpClient(DefaultAsyncHttpxClient):
    """One client per provider, so proxy and key changes still apply to the next message."""

    def __del__(self):
        # Match the SDK's own client, which releases its connections when dropped.
        try:
            if not self.is_closed:
                asyncio.get_running_loop().create_task(self.aclose())
        except Exception:
            pass


def _normalize_base_url(base_url: str) -> str:
    value = (base_url or "").strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    path = parsed.path.rstrip("/")
    suffix = "/chat/completions"
    if path.lower().endswith(suffix):
        path = path[:-len(suffix)]
    if parsed.hostname == "generativelanguage.googleapis.com" and path in ("", "/v1beta"):
        path = "/v1beta/openai"
    if path != parsed.path.rstrip("/"):
        return urlunsplit((parsed.scheme, parsed.netloc, path or "/", parsed.query, parsed.fragment))
    return value


class OpenAICompatProvider(LLMProvider):
    """Supports any OpenAI-compatible API: OpenAI, DeepSeek, Qwen, Gemini-compat, Ollama, etc."""

    def __init__(self, api_key: str = "", base_url: str = "", model: str = "", **kwargs):
        self.model = model or "gpt-4o-mini"
        # 默认 60 秒，避免网络/代理稍慢就 ConnectTimeout；可在 preset 里用 timeout 覆盖
        timeout = kwargs.get("timeout")
        if timeout is not None:
            timeout = float(timeout)
        else:
            timeout = 60.0
        self.client = AsyncOpenAI(
            api_key=api_key or "sk-placeholder",
            base_url=_normalize_base_url(base_url) or None,
            timeout=timeout,
            http_client=_HttpClient(verify=_ssl_context(), event_hooks={"request": [observe_retry]}),
        )
        unsupported = set(kwargs.get("unsupported_params", []))
        self._usage_stream = (urlsplit(base_url or "").hostname in {
            "api.openai.com", "api.deepseek.com", "generativelanguage.googleapis.com"
        } and "stream_options" not in unsupported)
        all_gen_kwargs: Dict[str, Any] = {
            "temperature": kwargs.get("temperature", 0.9),
            "top_p": kwargs.get("top_p", 0.95),
            "presence_penalty": kwargs.get("presence_penalty", 0.5),
            "frequency_penalty": kwargs.get("frequency_penalty", 0.4),
        }
        max_tokens = kwargs.get("max_tokens")
        if max_tokens is not None:
            all_gen_kwargs["max_tokens"] = int(max_tokens)
        self._gen_kwargs = {k: v for k, v in all_gen_kwargs.items() if k not in unsupported}
        self._extra_body = kwargs.get("extra_body") or None

    async def list_models(self) -> List[str]:
        page = await self.client.models.list()
        model_ids = set()
        if hasattr(page, "__aiter__"):
            async for model in page:
                model_id = getattr(model, "id", None)
                if model_id:
                    model_ids.add(str(model_id))
        else:
            for model in getattr(page, "data", []):
                model_id = getattr(model, "id", None)
                if model_id:
                    model_ids.add(str(model_id))
        return sorted(model_ids, key=str.casefold)

    def _generation_options(self, kwargs):
        if kwargs.get("max_tokens") is None:
            kwargs.pop("max_tokens", None)
        return {**self._gen_kwargs, **kwargs}

    async def stream_chat(
        self, messages: List[Dict[str, str]], **kwargs
    ) -> AsyncGenerator[str, None]:
        merged = self._generation_options(kwargs)
        if self._extra_body:
            merged["extra_body"] = self._extra_body
        try:
            with attempt(self.model) as meter:
                if getattr(self, "_usage_stream", False) and "stream_options" not in (self._extra_body or {}):
                    merged.setdefault("stream_options", {"include_usage": True})
                stream = await send(meter, self.client.chat.completions.create(
                    model=self.model,
                    messages=_normalize_messages(messages),
                    stream=True,
                    **merged,
                ))
                flt = ThinkTagFilter()
                async for chunk in stream:
                    meter.observe(chunk)
                    if not getattr(chunk, "choices", None) or not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    if choice is None:
                        continue
                    delta = getattr(choice, "delta", None)
                    if delta is not None:
                        content = getattr(delta, "content", None)
                        if content:
                            visible = flt.feed(content)
                            if visible:
                                yield visible
                tail = flt.flush()
                if tail:
                    yield tail
        except Exception as e:
            err_msg = str(e)
            logger.error(f"[LLM] stream_chat error: {e}")
            log_error("llm", err_msg, {"model": self.model}, traceback_str=traceback.format_exc())
            log_debug("llm_stream_error", model=self.model, error=err_msg)
            yield f"[LLM Error: {e}]"

    async def chat(self, messages: List[Dict[str, str]], *, response_meta=None, **kwargs) -> str:
        merged = self._generation_options(kwargs)
        if self._extra_body:
            merged["extra_body"] = self._extra_body
        try:
            with attempt(self.model) as meter:
                result = await send(meter, self.client.chat.completions.create(
                    model=self.model,
                    messages=_normalize_messages(messages),
                    stream=False,
                    **merged,
                ))
                meter.observe(result)
                if not getattr(result, "choices", None) or not result.choices:
                    meter.failed = True
                    err = "API returned no choices"
                    log_error("llm", err, {"model": self.model})
                    log_debug("llm_chat_error", model=self.model, error=err)
                    return f"[LLM Error: {err}]"
                choice = result.choices[0]
                if response_meta is not None:
                    response_meta["finish_reason"] = getattr(choice, "finish_reason", None)
                message = getattr(choice, "message", None)
                if message is None:
                    meter.failed = True
                    err = "API returned choice with no message"
                    log_error("llm", err, {"model": self.model})
                    log_debug("llm_chat_error", model=self.model, error=err)
                    return f"[LLM Error: {err}]"
                content = getattr(message, "content", None)
                return strip_think_tags(content) if content else ""
        except Exception as e:
            err_msg = str(e)
            logger.error(f"[LLM] chat error: {e}")
            log_error("llm", err_msg, {"model": self.model}, traceback_str=traceback.format_exc())
            log_debug("llm_chat_error", model=self.model, error=err_msg)
            return f"[LLM Error: {e}]"
