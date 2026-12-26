"""Local per-character inspection and separately enabled rotating provider logs."""
import json
import time
import re
from uuid import uuid4

from src.utils import debug_logger as log
from src.utils.logging_config import error_category

_PURPOSE = 'model-inspection'
_MAX_CHARS = 1024 * 1024


class _DiskCall:
    """One provider attempt without any temporary inspection grant."""
    def __init__(self):
        self.calls = {}

    def _active(self):
        return log.detailed_logs()


def _trim(batch):
    # Match the existing file family retention budget, independent of call count.
    limit = log._MAX_BYTES * (1 + log._BACKUP_COUNT)
    while batch.calls and batch.retained > limit:
        key = next(iter(batch.calls))
        batch.retained -= batch.calls.pop(key)["retained"]

_HIDDEN = '[redacted]'
_CREDENTIAL_LINE = re.compile(
    r'(?i)(?:authorization|(?:set-)?cookie|x-api-key)["\x27]?\s*[:=][^\r\n]*')
_SECRET = re.compile(
    r'(?i)(?:sk-[\w-]{8,}|AIza[\w-]{20,}|gh[pousr]_[\w-]{12,}|github_pat_[\w-]{10,}|'
    r'(?:bearer|basic)\s+\S+|(?:api[ _-]?key|access[ _-]?key|secret|password|passwd|'
    r'credential|(?:access|auth|refresh|id)[_-]?token|密钥|密码)["\x27]?\s*[:=]\s*'
    r'(?:"[^"]*"|\x27[^\x27]*\x27|[^\s,;}]+)|data:[\w.+/-]+;base64,[\w+/=]+|'
    r'https?://[^\s/]+:[^\s/]+@|[?&](?:key|signature|token|sig|auth)=[^&\s]+)')
_THOUGHT = re.compile(r'<think(?:\s[^>]*)?>.*?(?:</think>|$)', re.S | re.I)
_FIELDS = frozenset(('model','messages','contents','system_instruction','systemInstruction','tools',
                     'tool_choice','temperature','top_p','top_k','stream','generationConfig',
                     'generation_config','response_format','frequency_penalty','presence_penalty',
                     'reasoning_effort','max_tokens','max_completion_tokens','max_output_tokens',
                     'stop','seed','parallel_tool_calls','stream_options','toolConfig','tool_config'))


def _plain(value):
    if hasattr(value, 'model_dump'):
        return value.model_dump(mode='json', exclude_none=True)
    return value


def _clean(value, secret=""):

    value = _plain(value)
    if isinstance(value, dict):
        return {key: _clean(v, secret) for key, v in value.items() if isinstance(key, str)
                and re.sub(r'[^a-z]', '', key.lower()) not in {
                    'authorization','apikey','password','token','accesstoken','cookie','secret','headers',
                    'refreshtoken','authtoken','clientsecret','secretkey','accesskey','privatekey',
                    'idtoken','passwd','credentials','credential','setcookie','xapikey',
                    'thought','thoughtsignature','reasoning','reasoningcontent','reasoningdetails',
                    'inlinedata','filedata','imagedata','imageurl','inputaudio','audio','signature'}}
    if isinstance(value, (list,tuple)):
        return [_clean(v, secret) for v in value if not isinstance(v,dict) or v.get('thought') is not True]
    if isinstance(value, str):
        if '-----BEGIN ' in value and 'PRIVATE KEY' in value:
            return _HIDDEN
        if secret:
            value = value.replace(secret, _HIDDEN)
        return _SECRET.sub(_HIDDEN, _CREDENTIAL_LINE.sub(_HIDDEN, _THOUGHT.sub('', value)))
    return value if type(value) in (bool,int,float,type(None)) else None


def _active(profile):
    batch = log._batches.get(profile)
    return batch if batch and batch.calls_enabled and batch._active() else None


def manage(profile, action, ttl=1800, call_id=None):
    with log._lock:
        batch = _active(profile)
        if action == 'start':
            if not batch:
                if log.diagnostic_status(profile):
                    raise ValueError('Another diagnostic in progress')
                batch = log.begin_diagnostics(profile, _PURPOSE, {'model-call'}, ttl_seconds=ttl)
                batch.calls_enabled = True
                batch.retained = 0
        elif action == 'stop' and batch:
            batch.close()
            batch = None
        result = dict(active=bool(batch), expires=batch.expires_at if batch else None, calls=[])
        if batch:
            result['calls'] = [dict(item['meta']) for item in reversed(batch.calls.values())]
            if call_id in batch.calls:
                entry = batch.calls[call_id]
                result['detail'] = dict(request=entry['request'], response=entry.get('response'))
        return result


def _shared_source(value):
    """Skip the whole call when a structured memory payload contains a group source."""
    if isinstance(value,dict):
        from .context import has_group_source
        if has_group_source((value,)):
            return True
        return any(_shared_source(x) for x in value.values())
    if isinstance(value,(list,tuple)):
        return any(_shared_source(x) for x in value)
    if isinstance(value,str):
        if value.lstrip().startswith("{"):
            try:
                # Only serialized memory envelopes have source metadata here.
                # A quoted object in ordinary conversation is not a source row.
                data = json.loads(value)
                if isinstance(data, dict) and ("rows" in data or "input" in data):
                    return _shared_source(data)
            except ValueError:
                pass
    return False


def begin(meter, payload, secret=""):
    """Only copy the provider fields needed to reproduce a text prompt, never HTTP headers."""
    from .context import diagnostics_excluded
    if diagnostics_excluded():
        return None
    disk = log.detailed_logs()
    if (not log._batches and not disk) or meter.profile in ('', 'unknown') or meter.feature in ('group','embedding','vector_index','vector_query'):
        return None
    try:
        with log._lock:
            batch = _active(meter.profile)
        if not batch:
            if not disk:
                return None
            batch = _DiskCall()
        if isinstance(payload,(bytes,bytearray)):
            payload = json.loads(payload)
        clean = _clean({key: v for key,v in payload.items() if key in _FIELDS}, secret)
        if _shared_source(clean.get('messages') or clean.get('contents')):
            return None
        if isinstance(clean.get('generation_config'),dict) and 'system_instruction' in clean:
            clean['generation_config'].pop('system_instruction',None)
        if not any(clean.get(k) for k in ('messages','contents')):
            return None
        size = len(json.dumps(clean,ensure_ascii=False,allow_nan=False))
        if size > _MAX_CHARS and not disk:
            clean = {'omitted':'request_size_limit'}
        trace_id = uuid4().hex
        operation = log._metadata({'request_id':meter.operation or meter.id}).get('request_id','')
        omitted = [k for k in payload if k not in _FIELDS and isinstance(k,str)]
        # Parameter names themselves can be user-defined. Only expose conventional labels.
        labels = [k for k in omitted if re.fullmatch('[a-zA-Z][a-zA-Z0-9_]{0,48}',k)
                  and not log._SENSITIVE.search(k)]
        meta = dict(id=trace_id, feature=meter.feature, model=_clean(meter.model,secret),
                    started=meter.start, state='running', operation=operation,
                    retry=meter.retry, excluded_fields=labels[:24], excluded_count=len(omitted))
        with log._lock:
            if not isinstance(batch, _DiskCall) and _active(meter.profile) is not batch:
                return None
            retained = len(json.dumps(clean,ensure_ascii=False).encode())
            batch.calls[trace_id] = dict(meta=meta, request=clean, text=[], calls={}, size=0,
                                         retained=retained, disk=disk)
            if disk:
                log._write(log._LOG_DIR + "/provider_calls.log", "request", dict(**meta, request=clean))
            if not isinstance(batch, _DiskCall):
                batch.retained += retained
                _trim(batch)
        return Trace(batch, trace_id, secret)
    except Exception:
        return None


class Trace:
    """Reassemble visible stream chunks before masking, including split credentials."""
    def __init__(self, batch, key, secret):
        self.batch, self.key = batch, key
        self.secret = secret
        self.incomplete = False

    def observe(self, result):
        try:
            data = _plain(result)
            if not isinstance(data,dict):
                self.incomplete = True
                return
            with log._lock:
                row = self.batch.calls.get(self.key)
                if not row or not self.batch._active() or row.get('omitted'):
                    return
                for choice in (data.get('choices') or data.get('candidates') or [])[:1]:
                    message = choice.get('delta') or choice.get('message') or choice.get('content') or {}
                    finish = choice.get('finish_reason') or choice.get('finishReason')
                    if finish:
                        row['meta']['finish_reason'] = _clean(str(finish)[:72], self.secret)
                    if not isinstance(message,dict):
                        continue
                    body = message.get('content') or message.get('parts') or []
                    if isinstance(body,str):
                        body = [dict(text=body)]
                    for part in body:
                        if not isinstance(part,dict) or part.get('thought'):
                            continue
                        text = part.get('text')
                        if isinstance(text,str) and text:
                            row['size'] += len(text)
                            row['text'].append(text)
                        tool = part.get('functionCall') or part.get('function_call')
                        if tool:
                            row['size'] += len(str(tool))
                            row['calls'][len(row['calls'])] = tool
                    for n,tool in enumerate(message.get('tool_calls') or []):
                        call = row['calls'].setdefault(tool.get('index',n), {})
                        for k,val in (tool.get('function') or {}).items():
                            if k in ('name','arguments') and isinstance(val,str):
                                row['size'] += len(val)
                                call[k] = call.get(k,'') + val
                    if row['size'] > _MAX_CHARS and not row['disk']:
                        row.update(text=[], calls={}, omitted=True)
        except Exception:
            self.incomplete = True

    def finish(self, meter, state, error):
        try:
            with log._lock:
                row = self.batch.calls.get(self.key)
                if not row or not self.batch._active():
                    return
                row['meta'].update(state=state, duration_ms=int(1000*(time.monotonic()-meter.clock)),
                                   model=_clean(meter.model,self.secret), input=meter.counts[0], output=meter.counts[1])
                row['meta']['incomplete'] = self.incomplete or bool(row.get('omitted') or row['request'].get('omitted'))
                if error:
                    row['meta']['error'] = error_category(error)
                elif meter.failure and re.fullmatch('[a-z0-9_]{1,60}',meter.failure):
                    row['meta']['error'] = meter.failure
                content = ''.join(row.pop('text'))
                calls = list(row.pop('calls').values())
                row['response'] = ({'omitted':'incomplete_stream'} if self.incomplete else
                                   {'omitted':'response_size_limit'} if row.get('omitted') else
                                   _clean(dict(content=content, tool_calls=calls), self.secret))
                if row["disk"] and log.detailed_logs():
                    log._write(log._LOG_DIR + "/provider_responses.log", "response",
                               dict(**row["meta"], response=row["response"]))
                if not isinstance(self.batch, _DiskCall):
                    size = len(json.dumps(row["response"], ensure_ascii=False).encode())
                    row["retained"] += size
                    self.batch.retained += size
                    _trim(self.batch)
        except Exception:
            pass
