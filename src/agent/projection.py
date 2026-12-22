"""Small UI projections, not copies of native transcripts or file bodies."""
import hashlib
import json
import re
from src.agent.link_store import _FORBIDDEN_KEYS, _THINKING_KEYS, _SECRET


def result_fields(item):
    """Use the same safe shape for live redacted results and persisted events."""
    return {"is_error": bool((item.get("result") or {}).get("is_error")),
            "content": [{"type": "text", "text": item.get("summary", "")}]}


def safe_text(value, limit=900):
    return _SECRET.sub('[redacted]', str(value))[:limit]


def project_arguments(arguments):
    def clean(value, depth=0):
        if depth > 5:
            return '[nested value omitted]'
        if isinstance(value, dict):
            result = {}
            for key, item in list(value.items())[:40]:
                normalized = re.sub(r'[^a-z0-9]', '', str(key).lower())
                if normalized == 'content' and isinstance(item, str):
                    result['content_bytes'] = len(item.encode())
                    result['content_sha256'] = hashlib.sha256(item.encode()).hexdigest()
                elif normalized not in _FORBIDDEN_KEYS | _THINKING_KEYS:
                    result[str(key)[:100]] = clean(item, depth + 1)
            return result
        if isinstance(value, list):
            return [clean(item, depth + 1) for item in value[:20]]
        if isinstance(value, str):
            return safe_text(value, 2000)
        if value is None or type(value) in (bool, int, float):
            return value
        return '[unsupported value]'
    result = clean(arguments)
    encoded = json.dumps(result, ensure_ascii=False).encode()
    if len(encoded) > 4000:
        return {'arguments_omitted': True, 'arguments_bytes': len(encoded),
                'arguments_sha256': hashlib.sha256(encoded).hexdigest()}
    return result


def artifact_preview(files):
    """Keep whole paths and reserve space for the rest of the 8KB run event."""
    result = []
    for file in files[:20]:
        # Filenames may resemble credentials. Leave such files reachable in
        # the scoped workspace inventory, without breaking the receipt commit.
        if _SECRET.search(str(file.get('path', ''))):
            continue
        candidate = result + [file]
        if len(json.dumps(candidate, ensure_ascii=False).encode()) > 4000:
            break
        result = candidate
    return result, len(result) < len(files)


def remember_result(run, name, result):
    """Keep bounded evidence for this turn only, separate from the UI log."""
    if name == 'task_search' and run.envelope.get('origin') == 'user':
        run.task_matches.append(result)
        del run.task_matches[:-4]
    if name == "memory_search":
        run.memory_revisions.update({f["id"]: f["revision"] for f in result["facts"] if f.get("revision")})
    if name in ("history_search", "history_context") and run.access.get("memory_write_enabled"):
        run.memory_sources.update({m["id"]: m["timestamp"] for m in result["messages"] if m["role"] == "user"})
    if name == "summary_read" and run.envelope.get("origin") == "user":
        run.diary_pages.append(result)
        del run.diary_pages[:-4]
    if name == 'memory_search' and run.envelope.get('origin') == 'user':
        for fact in result['facts']:
            run.memory_matches.pop(fact['id'], None)
            run.memory_matches[fact['id']] = {k: v for k, v in fact.items() if k != 'revision'}
        while len(run.memory_matches) > 10:
            del run.memory_matches[next(iter(run.memory_matches))]
    if name in ('history_search', 'history_context') and run.envelope.get('origin') == 'user':
        run.history_checked = True
        for message in reversed(result['messages']):
            run.history_matches.pop(message['id'], None)
            run.history_matches[message['id']] = {
                **message, 'content': safe_text(message['content'], 4000),
            }
        while len(run.history_matches) > 40:
            del run.history_matches[next(iter(run.history_matches))]


def reply_evidence(agent_run, run_row, result, *, screen_allowed):
    """Supply observations to the character. Never publish worker prose directly."""
    run_state = run_row["state"]
    evidence = {
        'state': run_state, 'error': run_row.get('error'),
        'events': result['events'][-20:], 'actions': result['actions'][-20:],
        'artifacts': agent_run.artifacts, 'workspace_warning': agent_run.workspace_warning,
    }
    evidence["committed_actions"] = [
        {"tool": row["tool_name"], "result": row.get("result")}
        for row in result["actions"][-20:] if row.get("status") == "done"
        and row.get("tool_name", "").startswith("todo_")
    ]
    if agent_run.task_matches:
        per_lookup = 10 // len(agent_run.task_matches)
        evidence['prior_task_matches'] = [
            {**lookup, 'matches': lookup['matches'][:per_lookup],
             'has_more_matches': lookup['has_more_matches'] or len(lookup['matches']) > per_lookup}
            for lookup in agent_run.task_matches
        ]
    if getattr(agent_run, "diary_pages", None):
        evidence["summary_pages"] = agent_run.diary_pages
    if getattr(agent_run, "screen_result", None) and screen_allowed:
        evidence["foreground_observation"] = agent_run.screen_result
    if agent_run.memory_matches:
        evidence['fact_memory'] = list(agent_run.memory_matches.values())
    if agent_run.history_checked:
        evidence['history_checked'] = True
    if agent_run.history_matches:
        # Preserve original excerpts separately from the small, newest-first UI preview.
        history = reversed(agent_run.history_matches.values())
        excerpts = sorted(history, key=lambda row: row['role'] != 'user')
        selected = []
        remaining = 24000
        for row in excerpts:
            size = len(row['content']) + 256
            if size <= remaining:
                selected.append(row)
                remaining -= size
        evidence['history_messages'] = selected
        evidence['history_messages_omitted'] = len(excerpts) - len(selected)
        if run_state == 'completed' and agent_run.task_reply.strip():
            evidence['history_task_conclusion'] = safe_text(agent_run.task_reply, 4000).strip()
    elif (run_state == "completed" and agent_run.task_reply.strip()
          and any(row["type"] == "tool_result" and (row.get("result") or {}).get("is_error") is False
                  for row in result["events"])):
        evidence["worker_conclusion"] = safe_text(agent_run.task_reply, 4000).strip()
    return evidence
