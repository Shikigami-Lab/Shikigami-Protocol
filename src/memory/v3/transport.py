"""One V3 host dispatch per authorization. No provider SDK, redirect or retry layer."""
import time
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from ipaddress import ip_address

import httpx

from src.usage import recorder
from .budget import BudgetDenied, BudgetLedger, Call, Usage


class SendError(RuntimeError):
    """A dispatch was attempted. Reconcile by attempt_id, never replay automatically."""

    def public_reason(self):
        code = str(self)
        if code in {"invalid_usage", "model_mismatch", "invalid_response", "settlement_failed",
                    "content_filter", "empty_response", "response_truncated", "provider_interrupted",
                    "timeout"}:
            return code
        return "network_error"


def system_proxy(url):
    """The proxy that chat uses for this host, if any. Local models never go through it."""
    target, proxies = urlsplit(url), getproxies()
    host = target.hostname or ""
    if host in ("localhost", "127.0.0.1", "::1") or proxy_bypass(host):
        return None
    return proxies.get(target.scheme) or proxies.get("all")


def _response_shape(data):
    """OpenAI-compatible completions only. No free-form provider strings leave here."""
    choices = data.get("choices") if isinstance(data, dict) else None
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    finish = first.get("finish_reason")
    if finish is None:
        finish = "missing"
    elif not isinstance(finish, str) or finish not in {
        "stop", "length", "content_filter", "tool_calls", "function_call",
        "insufficient_system_resource", "aborted",
    }:
        finish = "other"
    message = first.get("message")
    present = isinstance(message, dict) and "content" in message
    body = message["content"] if present else None
    kind = {str:"string", list:"array", dict:"object", bool:"boolean", int:"number",
            float:"number", type(None):"null"}[type(body)] if present else "missing"
    chars = len(body) if isinstance(body, str) else None
    error = {"content_filter":"content_filter", "length":"response_truncated",
             "insufficient_system_resource":"provider_interrupted", "aborted":"provider_interrupted"}.get(finish)
    if not error:
        if kind in ("null", "string") and (body is None or not body.strip()):
            error = "empty_response"
        elif kind != "string":
            error = "invalid_response"
    return (finish, present, kind, chars), error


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
        if not counts or (vector and counts.get('prompt_tokens') in (None, 0)):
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
        if (call.model.removeprefix('models/').startswith('gemini') and 'reasoning_tokens' not in details
                and type(total) is int and type(incoming) is int and total > incoming + completion):
            # Google's compatible endpoint counts thinking in the total but does not itemize it.
            reasoning = total - incoming - completion
    if total is not None and (type(total) is not int or total != incoming + output + reasoning):
        raise ValueError
    if incoming > call.input_bound or (call.output_bound is not None and output + reasoning > call.output_bound):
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
        entries = data['data']
        if data.get('error') or not isinstance(entries, list) or len(entries) != batch:
            raise ValueError
        # Gemini's compatibility API omits the default index 0. Only infer
        # that index for the first row, and require a complete permutation.
        if 'index' not in entries[0]:
            entries = [dict(entries[0], index=0), *entries[1:]]
        if any(type(row.get('index')) is not int for row in entries):
            raise ValueError("Missing or invalid embedding index")
        entries = sorted(entries, key=lambda r: r['index'])
        if any(type(r['index']) is not int or r['index'] != i for i, r in enumerate(entries)):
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
    def __init__(self, ledger: BudgetLedger, *, transport: httpx.BaseTransport | None = None, timeout=90):
        self.timeout = timeout
        self.ledger = ledger
        self.transport = transport

    def generate(self, call: Call, *, provider, url, api_key, prompt, system=None, admit_send=None):
        if not isinstance(prompt, str) or not prompt:
            raise BudgetDenied('empty input')
        if system is not None and (not isinstance(system, str) or not system.strip()):
            raise BudgetDenied('invalid system instruction')
        if provider == 'gemini':
            payload = {'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
                       'generationConfig': {'candidateCount': 1}}
            if call.output_bound is not None:
                payload['generationConfig']['maxOutputTokens'] = call.output_bound
            if system:
                payload['systemInstruction'] = {'parts': [{'text': system}]}
        elif provider == 'openai':
            payload = {'model': call.model, 'messages': [{'role': 'user', 'content': prompt}],
                       'stream': False, 'n': 1}
            deepseek = urlsplit(url).hostname == 'api.deepseek.com'
            if call.output_bound is not None:
                payload['max_tokens' if deepseek else 'max_completion_tokens'] = call.output_bound
            if deepseek:
                payload.pop('n')
            if system:
                payload['messages'].insert(0, {'role': 'system', 'content': system})
        else:
            raise BudgetDenied('unsupported provider')
        return self._send(call, provider, url, api_key, payload, admit_send)

    def embed(self, call: Call, *, provider, url, api_key, texts, admit_send=None):
        if (provider != 'openai' or not isinstance(texts, list) or not texts
                or not all(isinstance(s, str) and s for s in texts)):
            raise BudgetDenied('expected OpenAI-compatible embedding batch')
        return self._send(call, provider, url, api_key, {
            'model': call.model, 'input': texts, 'encoding_format': 'float'}, admit_send)

    def _send(self, call, provider, url, api_key, payload, admit_send=None):
        native = provider == 'gemini'
        vector = 'input' in payload
        key = call.attempt_id
        headers = {'x-attempt-id': key}
        if api_key:
            headers.update({'x-goog-api-key': api_key} if native else {'Authorization': 'Bearer ' + api_key})
        try:
            request = httpx.Request('POST', url, headers=headers, json=payload,
                                    extensions={'timeout': httpx.Timeout(self.timeout, connect=15).as_dict()})
            endpoint = request.url
            valid = endpoint.scheme == 'https'
            if endpoint.scheme == 'http' and not vector and not self.ledger.strict:
                limits = self.ledger.limits
                if endpoint.host == 'localhost':
                    # Pin localhost to a literal address. Never trust DNS for cleartext.
                    request.url = endpoint = endpoint.copy_with(host='127.0.0.1')
                valid = (limits.global_cost is None and limits.profile_cost is None
                         and '%' not in endpoint.host and ip_address(endpoint.host).is_loopback)
            valid = valid and endpoint.host and not endpoint.userinfo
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
                   else httpx.HTTPTransport(retries=0, trust_env=False, proxy=system_proxy(str(request.url))))
        with channel as http:
            self.ledger.reserve(call, provider, vector=vector)
            try:
                self.ledger.start(key)
            except BudgetDenied:
                with suppress(BudgetDenied):
                    self.ledger.release(key)
                raise
            return self._dispatch(http, request, call, native, len(payload.get('input', ())), admit_send)

    def _authorize(self, key, admit_send):
        try:
            if admit_send() is True:
                return
        except Exception:
            pass  # A failed host check grants nothing. Never expose its exception text.

        # start() can block on SQLite and fsync, so check *after* it. Only here
        # can we prove this sending attempt has not reached handle_request.
        # Keep the durable dispatch sequence monotonic; never release unknowns.
        try:
            with self.ledger._db() as db:
                released = db.execute("""UPDATE attempts SET state='released'
                    WHERE attempt_id=? AND state='sending' AND receipt_id IS NULL""", (key,)).rowcount
        except BudgetDenied:
            released = 0
        if not released:
            raise PermissionError('memory send denied, reservation requires reconciliation')
        raise PermissionError('memory send denied')

    def _dispatch(self, http, request, call, native, batch, admit_send=None):
        key = call.attempt_id
        started = time.monotonic()

        def elapsed():
            return int((time.monotonic() - started) * 1000)

        meter = recorder.Attempt(call.model, call.purpose)
        meter.id, meter.profile, meter.operation = key, call.profile_id, call.job_id
        failure = 'interrupted'
        actual = None
        recorded = False
        shape = response_error = None
        if admit_send is not None:
            self._authorize(key, admit_send)
        try:
            if not batch:
                secret = request.headers.get('x-goog-api-key') or request.headers.get(
                    'authorization','').removeprefix('Bearer ')
                meter.request(request.content, secret)
            response = http.handle_request(request)
            try:
                if not response.is_success:
                    failure = f'http_{response.status_code}'
                    raise ValueError
                response.read()
                failure = "invalid_response"
                data = response.json()
                meter.observe(data)
                if not native and not batch:
                    shape, response_error = _response_shape(data)
                if not isinstance(data, dict):
                    raise ValueError
            finally:
                response.close()

            failure = 'invalid_usage'
            model = data.get('modelVersion' if native else 'model') or call.model
            actual = model
            if model.removeprefix('models/') != call.model.removeprefix('models/'):
                failure = 'model_mismatch'
                raise ValueError
            usage = _usage(data, native, bool(batch), call)
            failure = response_error or "invalid_response"
            try:
                if response_error:
                    raise ValueError
                text, vectors = _output(data, native, batch)
                error = None
            except (KeyError, ValueError, TypeError, IndexError, AttributeError):
                if usage is None:
                    raise
                error = failure
            if usage is None:
                failure = 'missing_usage'
                return Result(key, 'unknown', text, vectors)
            receipt = data.get('responseId' if native else 'id') or key
            failure = 'settlement_failed'
            self.ledger.settle(key, receipt, usage, elapsed_ms=elapsed(), actual_model=actual, error=error)
            recorded = True
            failure = error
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
            if shape is not None:
                # Diagnostics must never undo a completed settlement or cause a retry.
                with suppress(BudgetDenied):
                    self.ledger.record_response_shape(key, *shape)
            meter.failure = failure
            meter.finish('error' if failure else 'ok')
        raise SendError(failure)
