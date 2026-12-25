"""Capture provider-reported counters, not estimated text lengths."""
import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

from .context import current
from . import diagnostics

sink = None
_sending = ContextVar("sending_attempt", default=None)


async def observe_retry(request):
    """Count SDK retries separately without logging URL, headers or request data."""
    meter = _sending.get()
    if meter is not None and request.headers.get("x-stainless-retry-count", "0") != "0":
        meter.finish("retry")
        operation = meter.operation or meter.id
        retry = meter.retry + 1
        meter.__init__(meter.model, meter.feature)
        meter.operation = operation
        meter.retry = retry
    if meter is not None:
        try:
            token = request.headers.get('authorization','').removeprefix('Bearer ')
            meter.request(request.content, token)
        except Exception:
            pass


async def send(meter, request):
    token = _sending.set(meter)
    try:
        return await request
    finally:
        _sending.reset(token)


def value(data, *keys):
    for key in keys:
        v = data.get(key) if isinstance(data, dict) else getattr(data, key, None)
        if v is not None:
            return v


def count(data, *keys):
    number = value(data, *keys)
    return number if type(number) is int and 0 <= number < 2**63 else None


class Attempt:
    def __init__(self, model, feature=None):
        self.profile, category, self.operation = current.get()
        self.feature = feature or category
        self.model = str(model)[:150]
        self.start = time.time()
        self.clock = time.monotonic()
        self.failed = False
        self.failure = None
        self.retry = 0
        self.counts = (None,) * 5
        self.buffer = b""
        self.id = uuid4().hex
        self.trace = None

    def request(self, payload, secret=""):
        self.trace = diagnostics.begin(self, payload, secret)

    def observe(self, response):
        if self.trace:
            self.trace.observe(response)
        if sink is None and not self.trace:
            return
        try:
            actual = value(response, "model", "modelVersion", "model_version")
            if isinstance(actual, str) and actual:
                self.model = actual[:150]
            u = value(response, "usage", "usageMetadata", "usage_metadata")
            if not u:
                return
            incoming = count(u, "prompt_tokens", "input_tokens", "promptTokenCount", "prompt_token_count")
            output = count(u, "completion_tokens", "output_tokens", "candidatesTokenCount", "candidates_token_count")
            cached = count(u, "prompt_cache_hit_tokens", "cachedContentTokenCount", "cached_content_token_count")
            if cached is None:
                cached = count(value(u, "prompt_tokens_details"), "cached_tokens")
            thinking = count(u, "thoughtsTokenCount", "thoughts_token_count")
            if thinking is None:
                thinking = count(value(u, "completion_tokens_details"), "reasoning_tokens")
            total = count(u, "total_tokens", "totalTokenCount", "total_token_count")
            values = (incoming, output, cached, thinking, total)
            self.counts = tuple(old if new is None else new for old, new in zip(self.counts, values))
        except Exception:
            pass

    def feed(self, data):
        if sink is None and not self.trace:
            return
        lines = (self.buffer + data).split(b"\n")
        self.buffer = lines.pop()
        if len(self.buffer) > (4 * 1024 * 1024 if self.trace else 262144):
            self.buffer = b""
            if self.trace:
                self.trace.incomplete = True
        for line in lines:
            line = line.removeprefix(b"data:").strip()
            if line.startswith(b"{"):
                try:
                    self.observe(json.loads(line))
                except (ValueError, RecursionError):
                    if self.trace:
                        self.trace.incomplete = True
            elif self.trace and line and line != b"[DONE]" and not line.startswith((b"event:",b":",b"id:",b"retry:")):
                self.trace.incomplete = True

    def finish(self, state, error=None):
        if self.buffer:
            self.feed(b"\n")
        if self.trace:
            self.trace.finish(self, state, error)
            self.trace = None
        if sink is not None:
            try:
                sink.record((self.id, self.start, self.profile, self.feature, self.operation or self.id,
                             self.model, state, int((time.monotonic()-self.clock)*1000), *self.counts))
            except Exception:
                pass


@contextmanager
def attempt(model, feature=None):
    call = Attempt(model, feature)
    try:
        yield call
    except BaseException as exc:
        call.finish("cancelled" if type(exc).__name__ in {"CancelledError", "GeneratorExit"} else "error", exc)
        raise
    else:
        call.finish("error" if call.failed else "ok")
