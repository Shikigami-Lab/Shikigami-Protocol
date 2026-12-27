"""Read local rotated JSONL records. Never persist headers, media or reasoning."""
import base64
import binascii
import hashlib
import json
from pathlib import Path
import time
import re
from uuid import uuid4

from src.utils import debug_logger as log
from src.utils.logging_config import error_category


_HIDDEN = '[redacted]'
_CREDENTIAL_LINE = re.compile(
    r'(?i)(?:authorization|(?:set-)?cookie|x-api-key)["\x27]?\s*[:=][^\r\n]*')
_SECRET = re.compile(
    r'(?i)(?:sk-[\w-]{8,}|AIza[\w-]{20,}|gh[pousr]_[\w-]{12,}|github_pat_[\w-]{10,}|'
    r'bearer\s+\S+|(?:api[ _-]?key|access[ _-]?key|secret|password|passwd|'
    r'credential|(?:access|auth|refresh|id)[_-]?token|密钥|密码)["\x27]?\s*[:=]\s*'
    r'(?:"[^"]*"|\x27[^\x27]*\x27|[^\s,;}]+)|data:[\w.+/-]+;base64,[\w+/=]+|'
    r'https?://[^\s/]+:[^\s/]+@|[?&](?:key|signature|token|sig|auth)=[^&\s]+)')
_BASIC = re.compile(r'(?i)\bbasic[ \t]+([a-z0-9+/]+={0,2})')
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


def _basic_credential(match):
    # Headers are always hidden. In prose Basic auth carries a user:password pair.
    token = match.group(1)
    try:
        pair = base64.b64decode(token + "=" * (-len(token) % 4), validate=True)
    except binascii.Error:
        return match.group()
    return _HIDDEN if b":" in pair else match.group()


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
        text = _CREDENTIAL_LINE.sub(_HIDDEN, _THOUGHT.sub('', value))
        return _SECRET.sub(_HIDDEN, _BASIC.sub(_basic_credential, text))
    return value if type(value) in (bool,int,float,type(None)) else None


def _records(stem, profile):
    folder = Path(log._LOG_DIR)
    for index in range(log._BACKUP_COUNT + 1):
        path = folder / (stem + ".log" + (f".{index}" if index else ""))
        if path.is_symlink():
            continue
        try:
            with path.open("rb") as stream:
                for raw in stream:
                    if profile.encode() not in raw and json.dumps(profile)[1:-1].encode() not in raw:
                        continue
                    try:
                        row = json.loads(raw)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(row, dict) and row.get("session_id") == profile:
                        yield row, hashlib.sha256(raw).hexdigest()[:32]
        except FileNotFoundError:
            continue


def manage(profile, action="status", call_id=None):
    if action in ("disk_on", "disk_off"):
        log.set_detailed_logs(action == "disk_on")
    result = dict(detailed_logs=log.detailed_logs(), calls=[])
    records = {}
    # Older request/reply lines have no common ID. Never guess pairing by time.
    for stem in ("provider", "llm", "secondary_llm"):
        for side in ("calls", "responses"):
            for row, identity in _records(stem + "_" + side, profile):
                feature = row.get("feature") or row.get("role") or "chat"
                if feature == "memory_rolling":
                    feature = "rolling_summary"
                if stem == "provider" and feature == "rolling_summary":
                    continue
                key = row.get("id") or identity
                if not isinstance(key, str) or not isinstance(feature, str):
                    continue
                meta = records.setdefault(key, dict(id=key,feature=feature,started=row.get("started") or row.get("ts",0),
                    model=row.get("model",""), state="request"))
                if side == "responses":
                    meta.update(state=row.get("state","response"))
                for field in ("input","output","duration_ms","finish_reason","error","operation","retry","incomplete","excluded_fields","excluded_count"):
                    if field in row:
                        meta[field] = row[field]
                if key == call_id:
                    detail = result.setdefault("detail",dict(request={},response=None))
                    if side == "calls":
                        detail["request"] = _clean(row.get("request") or dict(messages=row.get("messages",[]),
                            gen_kwargs=row.get("gen_kwargs",{})))
                    else:
                        reply = row.get("response")
                        detail["response"] = _clean(reply if isinstance(reply,dict) else
                            dict(content=reply) if isinstance(reply,str) else dict(omitted="metadata"))
    result["calls"] = sorted(records.values(),key=lambda r:r["started"],reverse=True)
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
    if not log.detailed_logs() or meter.profile in ('', 'unknown') or meter.feature in ('group','embedding','vector_index','vector_query'):
        return None
    try:
        if isinstance(payload,(bytes,bytearray)):
            payload = json.loads(payload)
        clean = _clean({key: v for key,v in payload.items() if key in _FIELDS}, secret)
        if _shared_source(clean.get('messages') or clean.get('contents')):
            return None
        if isinstance(clean.get('generation_config'),dict) and 'system_instruction' in clean:
            clean['generation_config'].pop('system_instruction',None)
        if not any(clean.get(k) for k in ('messages','contents')):
            return None
        trace_id = uuid4().hex
        operation = log._metadata({'request_id':meter.operation or meter.id}).get('request_id','')
        omitted = [k for k in payload if k not in _FIELDS and isinstance(k,str)]
        # Parameter names themselves can be user-defined. Only expose conventional labels.
        labels = [k for k in omitted if re.fullmatch('[a-zA-Z][a-zA-Z0-9_]{0,48}',k)
                  and not log._SENSITIVE.search(k)]
        meta = dict(id=trace_id, session_id=meter.profile, feature=meter.feature, model=_clean(meter.model,secret),
                    started=meter.start, state='running', operation=operation,
                    retry=meter.retry, excluded_fields=labels[:24], excluded_count=len(omitted))
        log._write(log._LOG_DIR + "/provider_calls.log", "request", dict(**meta, request=clean))
        return Trace(meta, secret)
    except Exception:
        return None


class Trace:
    """Reassemble visible stream chunks before masking, including split credentials."""
    def __init__(self, meta, secret):
        self.row = dict(meta=meta, text=[], calls={})
        self.secret = secret
        self.incomplete = False

    def observe(self, result):
        try:
            data = _plain(result)
            if not isinstance(data,dict):
                self.incomplete = True
                return
            with log._lock:
                row = self.row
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
                            row['text'].append(text)
                        tool = part.get('functionCall') or part.get('function_call')
                        if tool:
                            row['calls'][len(row['calls'])] = tool
                    for n,tool in enumerate(message.get('tool_calls') or []):
                        call = row['calls'].setdefault(tool.get('index',n), {})
                        for k,val in (tool.get('function') or {}).items():
                            if k in ('name','arguments') and isinstance(val,str):
                                call[k] = call.get(k,'') + val
        except Exception:
            self.incomplete = True

    def finish(self, meter, state, error):
        try:
            with log._lock:
                if not log.detailed_logs():
                    return
                row = self.row
                row['meta'].update(state=state, duration_ms=int(1000*(time.monotonic()-meter.clock)),
                                   model=_clean(meter.model,self.secret), input=meter.counts[0], output=meter.counts[1])
                row['meta']['incomplete'] = self.incomplete
                if error:
                    row['meta']['error'] = error_category(error)
                elif meter.failure and re.fullmatch('[a-z0-9_]{1,60}',meter.failure):
                    row['meta']['error'] = meter.failure
                content = ''.join(row.pop('text'))
                calls = list(row.pop('calls').values())
                reply = ({"omitted":"incomplete_stream"} if self.incomplete else
                         _clean(dict(content=content, tool_calls=calls), self.secret))
                log._write(log._LOG_DIR + "/provider_responses.log", "response", dict(**row["meta"],response=reply))
        except Exception:
            pass
