"""One V3 host dispatch per authorization. No provider SDK, redirect or retry layer."""
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass

import httpx

from src.usage import recorder
from .budget import BudgetDenied, BudgetLedger, Call, Usage


class SendError(RuntimeError):
    """A dispatch was attempted. Reconcile by attempt_id, never replay automatically."""


@dataclass(frozen=True)
class Result:
    attempt_id: str
    state: str
    text: str = ''
    vectors: list | None = None


def _usage(data, native, vector, call):
    if native:
        counts = data.get('usageMetadata')
        if not counts:
            return None
        incoming = counts['promptTokenCount']
        cached = counts.get('cachedContentTokenCount')
        output = counts['candidatesTokenCount']
        reasoning = counts.get('thoughtsTokenCount', 0)
        total = counts.get('totalTokenCount')
    else:
        counts = data.get('usage')
        if not counts:
            return None
        incoming = counts['prompt_tokens']
        cached = (counts.get('prompt_tokens_details') or {}).get('cached_tokens')
        hits = counts.get('prompt_cache_hit_tokens')
        if cached is None:
            cached = hits
        elif hits is not None and hits != cached:
            return None
        details = counts.get('completion_tokens_details') or {}
        reasoning = details.get('reasoning_tokens', 0)
        completion = 0 if vector else counts['completion_tokens']
        if type(completion) is not int:
            raise ValueError
        output = completion - reasoning
        total = counts.get('total_tokens')
    if total is not None and (type(total) is not int or total != incoming + output + reasoning):
        raise ValueError
    if incoming > call.input_bound or output + reasoning > call.output_bound:
        raise ValueError
    if cached is None:
        # Treating the whole input as a miss is unsafe when a hit costs more.
        if call.rates and call.rates.cached is not None and call.rates.cached > call.rates.input:
            return None
        cached = 0
    if vector:
        return Usage(vector_tokens=incoming, cached_tokens=cached)
    # OpenAI completion_tokens includes reasoning. Without the split we cannot
    # choose between different prices for the two components.
    if (not native and output and 'reasoning_tokens' not in details and call.rates
            and call.rates.reasoning not in (None, call.rates.output)):
        return None
    return Usage(incoming, output, cached, reasoning)


def _output(data, native, batch):
    if batch:
        entries = sorted(data['data'], key=lambda r: r['index'])
        if [r['index'] for r in entries] != list(range(batch)):
            raise ValueError
        return '', [r['embedding'] for r in entries]
    if native:
        text = ''.join(p.get('text', '') for p in data['candidates'][0]['content']['parts']
                       if not p.get('thought'))
    else:
        text = data['choices'][0]['message']['content']
    if not isinstance(text, str) or not text:
        raise ValueError
    return text, None


class BudgetTransport:
    """Synchronous, non-streaming. An injected transport must handle exactly one HTTP exchange."""
    def __init__(self, ledger: BudgetLedger, *, transport: httpx.BaseTransport | None = None):
        self.ledger = ledger
        self.transport = transport

    def generate(self, call: Call, *, provider, url, api_key, prompt):
        if not isinstance(prompt, str) or not prompt:
            raise BudgetDenied('empty input')
        if provider == 'gemini':
            payload = {'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
                       'generationConfig': {'maxOutputTokens': call.output_bound, 'candidateCount': 1}}
        elif provider == 'openai':
            payload = {'model': call.model, 'messages': [{'role': 'user', 'content': prompt}],
                       'max_completion_tokens': call.output_bound, 'stream': False, 'n': 1}
        else:
            raise BudgetDenied('unsupported provider')
        return self._send(call, provider, url, api_key, payload)

    def embed(self, call: Call, *, provider, url, api_key, texts):
        if (provider != 'openai' or not isinstance(texts, list) or not texts
                or not all(isinstance(s, str) and s for s in texts)):
            raise BudgetDenied('expected OpenAI-compatible embedding batch')
        return self._send(call, provider, url, api_key, {'model': call.model, 'input': texts})

    def _send(self, call, provider, url, api_key, payload):
        native = provider == 'gemini'
        vector = 'input' in payload
        key = call.attempt_id
        headers = {'x-attempt-id': key}
        if api_key:
            headers.update({'x-goog-api-key': api_key} if native else {'Authorization': 'Bearer ' + api_key})
        try:
            request = httpx.Request('POST', url, headers=headers, json=payload,
                                    extensions={'timeout': httpx.Timeout(90, connect=15).as_dict()})
            valid = request.url.scheme == 'https' and request.url.host and not request.url.userinfo
        except (TypeError, ValueError, httpx.InvalidURL):
            valid = False
        if not valid:
            raise BudgetDenied('invalid endpoint or headers')
        if native and '/models/' in request.url.path:
            target = request.url.path.rsplit('/models/', 1)[1]
            if target != call.model.removeprefix('models/') + ':generateContent':
                raise BudgetDenied('Gemini endpoint does not match priced model')

        # Use the single-exchange transport directly; an HTTP client can log URLs and redirect.
        channel = (nullcontext(self.transport) if self.transport is not None
                   else httpx.HTTPTransport(retries=0, trust_env=False))
        with channel as http:
            self.ledger.reserve(call, provider, vector=vector)
            try:
                self.ledger.start(key)
            except BudgetDenied:
                with suppress(BudgetDenied):
                    self.ledger.release(key)
                raise
            return self._dispatch(http, request, call, native, len(payload.get('input', ())))

    def _dispatch(self, http, request, call, native, batch):
        key = call.attempt_id
        started = time.monotonic()

        def elapsed():
            return int((time.monotonic() - started) * 1000)

        meter = recorder.Attempt(call.model, call.purpose)
        meter.id, meter.profile, meter.operation = key, call.profile_id, call.job_id
        failure = 'interrupted'
        actual = None
        recorded = False
        try:
            response = http.handle_request(request)
            try:
                if not response.is_success:
                    failure = f'http_{response.status_code}'
                    raise ValueError
                response.read()
                data = response.json()
            finally:
                response.close()

            failure = 'invalid_usage'
            model = data.get('modelVersion' if native else 'model') or call.model
            actual = model
            if model.removeprefix('models/') != call.model.removeprefix('models/'):
                failure = 'model_mismatch'
                raise ValueError
            usage = _usage(data, native, bool(batch), call)
            failure = 'invalid_response'
            try:
                text, vectors = _output(data, native, batch)
                error = None
            except (KeyError, ValueError, TypeError, IndexError, AttributeError):
                if usage is None:
                    raise
                error = 'invalid_response'
            if usage is None:
                failure = 'missing_usage'
                return Result(key, 'unknown', text, vectors)
            receipt = data.get('responseId' if native else 'id') or key
            failure = 'settlement_failed'
            self.ledger.settle(key, receipt, usage, elapsed_ms=elapsed(), actual_model=actual, error=error)
            recorded = True
            failure = error
            meter.observe(data)
            if not error:
                return Result(key, 'settled' if call.rates else 'unknown', text, vectors)
        except httpx.TimeoutException:
            failure = 'timeout'
        except Exception:
            pass  # Do not propagate provider exceptions, bodies or credential-bearing URLs.
        finally:
            if failure and not recorded:
                # If the DB also fails, durable 'sending' still charges full risk until recovery.
                with suppress(BudgetDenied):
                    self.ledger.unknown(key, failure, elapsed(), actual)
            meter.finish('error' if failure else 'ok')
        raise SendError(failure)
