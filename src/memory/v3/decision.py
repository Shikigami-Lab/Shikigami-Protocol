"""One authorized page in, one budgeted decision out. No writes or tool execution."""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from src.config.prompt_loader import get_locale, get_prompt
from src.prompt.macros import build_macro_table, expand_macros
from src.utils.persona_context import persona_prompt_parts, resolve_user_name
from ..fact_operations import _protected, extraction_candidate_query, rank_related
from .visibility import revision as fact_action_revision
from . import maintenance
from .budget import BudgetDenied, Call
from .specialist import quote
from .cost_report import InputMeter
from .transport import BudgetTransport


def _route(config, name):
    from src.agent.model_gateway import model_route

    name = (name or '').strip()
    # AppConfig.get_llm_preset silently falls back to chat for missing names.
    presets = getattr(config, 'llm_presets', None)
    if name == '__none__' or (name and presets is not None and not presets.get(name)):
        raise BudgetDenied('memory preset unavailable')
    try:
        preset = config.get_llm_preset(name) if name else config.get_active_llm_preset()
        if not preset:
            raise BudgetDenied('memory preset unavailable')
        route = model_route(preset)
    except (KeyError, ValueError, TypeError, AttributeError):
        raise BudgetDenied('invalid memory preset') from None
    target = route['target']
    provider = 'openai'
    if route['native_google']:
        provider = 'gemini'
        # The existing gateway builds an SSE route. This transport is single-shot.
        url = urlsplit(target)
        target = url._replace(path=url.path.removesuffix(':streamGenerateContent') + ':generateContent',
                              query=url.query.removesuffix('alt=sse').rstrip('&')).geturl()
    output = preset.get('max_tokens')
    if output is not None and (type(output) is not int or output <= 0):
        raise BudgetDenied('invalid output bound')
    return (route['model'], output,
            dict(provider=provider, url=target, api_key=preset.get('api_key')))


def _system(m, profile, app, work, now):
    locale = work.get('locale') or get_locale()
    from src.config.memory_v3 import resolve_settings, task_instruction
    cfg = resolve_settings(getattr(m, '_global_memory_cfg', {}), profile)
    macros = build_macro_table(profile.get('display_name'), resolve_user_name(profile, app),
                               (profile.get('user_persona') or {}).get('introduction'), now)
    persona = expand_macros('\n'.join(persona_prompt_parts(profile)), macros)
    tracking = work.get('tracking_enabled', True) is True
    sections = ['management']
    if tracking:
        sections.append('proposal_protocol')
        if work.get('mandates'):
            sections.extend(['mandates', 'mandate_protocol'])
    rules = []
    for key in [*sections, 'tools', 'protocol']:
        text = (task_instruction(cfg, key, locale) if key in ('management', 'mandates')
                else get_prompt('memory_v3.' + key, locale=locale).strip())
        if not text:
            raise ValueError('missing memory template')
        rules.append(text)
    # A different page of logs should not invalidate every prior review.
    work['_review_rules'] = sha256((rules[0] + '\n' + rules[-1]).encode()).hexdigest()
    template = '\n\n'.join(rules)
    work['template_version'] = sha256(template.encode()).hexdigest()
    return persona, expand_macros(template, macros)


def _select(data, keys):
    return {key: data[key] for key in keys if key in data}


def _local_time(stamp, zone):
    if not zone:
        return datetime.fromtimestamp(stamp).astimezone()
    return datetime.fromtimestamp(stamp, timezone.utc if zone == 'UTC' else ZoneInfo(zone))


def _check_reads(reads, filtered, directory):
    """Fail the page if permissions changed after the host returned a lookup."""
    if not reads:
        return
    # Explicit timeline lookups can include authorized consolidated details.
    facts = {f.id: f for f in filtered}
    topics = {t['id']: t for t in directory}
    for read in reads:
        if not set(read.get('visible_ids', ())).issubset(facts):
            raise ValueError('unauthorized memory target')
        for item in read.get('items', ()):
            # History snippets have no fact ID. Their policy lives in the host.
            if 'id' not in item:
                continue
            key = item['id']
            if 'name' in item:
                current = topics.get(key)
                if not current or any(current.get(k) != v for k, v in item.items()):
                    raise ValueError('stale topic lookup')
            elif key not in facts or item.get('revision') != fact_action_revision(facts[key]):
                raise ValueError('stale fact lookup')


def write_candidates(m, active, query):
    """Reuse local recall for paraphrases without sending another request."""
    from ..recall import _rrf_merge
    from ..recall_ranking import terms
    from . import vectors
    from .recall import _bm25

    by_id = {f.id: f for f in active}
    if not query.strip() or not by_id:
        return [], []
    from . import topics
    primary = {}
    if hasattr(m.facts, "_connection"):
        with m.facts._connection(write=False) as db:
            primary = topics.primary_names(db, active)
    bags = {k: terms(" ".join([f.content, primary.get(k, ""),
                              *(f.timeline.get(field) or "" for field in ("entity", "activity")),
                              *map(str, f.tags or [])])) for k, f in by_id.items()}
    lexical = _bm25(bags, query)
    semantic, related = [], []
    if vectors._enabled(m) and vectors._route(m)[0] == "local":
        semantic, related = vectors.recall_hits(m, query, active, compare=True)
    ranked = _rrf_merge(lexical, [key for key in semantic if key in by_id])
    return [by_id[key] for key in ranked[:6]], related


def _resolve_topics(reply, directory):
    from .topics import proposal
    names = [t["name"] for t in directory]
    for op in reply["operations"]:
        if op.get("op") not in ("add", "update"):
            continue
        # Some providers echo the read-only status alongside event_status.
        # Only an identical redundant copy is safe to discard.
        if "event_status" in op and op.get("status") == op["event_status"]:
            op.pop("status", None)
        reason = op.pop("distinct_topic", None)
        if isinstance(op.get("topic"), str) and op["topic"].strip():
            op["topic"] = proposal(op["topic"], names, distinct=isinstance(reason, str) and bool(reason.strip()))
        related = op.get("related_topics")
        if isinstance(related, list) and all(isinstance(t, str) and t.strip() for t in related):
            op["related_topics"] = [proposal(t, names) for t in related]


def _materials(m, profile, work, context, now, zone, service=None):
    from src.core.user_portrait import recent_context_status, recent_context_ttl_hours
    from . import topics

    rows = {}
    for ref, row in work['rows'].items():
        if row.get('withdrawn') or row.get('denied') or row.get('no_record'):
            raise ValueError('excluded source')
        item = _select(row, ('source', 'id', 'role', 'content', 'timestamp', 'start_char',
                             'end_char', 'speaker', 'speaker_name', 'foreign_speaker', 'timezone'))
        item['local_time'] = _local_time(row['timestamp'], row.get('timezone') or zone).isoformat()
        rows[ref] = item

    query = extraction_candidate_query(rows.values())
    review = {}
    verify_entries = None
    primary, nearest = {}, []
    work['_coverage'] = {}
    work['_review'] = {}
    if getattr(m.facts, 'version', None) is not None:
        from . import visibility
        filtered = visibility.authorized(m)
        verify_entries = getattr(filtered, 'verify', lambda refs: set())
        active = [f for f in filtered if f.is_active()]
        ranked, topic_hits = write_candidates(m, active, query)
        with m.facts.transaction() as db:
            catalog = topics.directory(db, facts=filtered)
            if db is not None and active:
                primary = topics.primary_names(db, filtered)
                nearest = [t["id"] for t in topics.candidates(db, query, facts=filtered, vector_ids=topic_hits)]
                extra, review, work['_coverage'] = maintenance.select(
                    db, active, catalog, ranked, work.get('_review_rules', ''), now.date(),
                    review_all=work.get('review_all') is True)
                work['_review'] = {f.id: fact_action_revision(f) for f in extra}
                ranked = list({f.id: f for f in [*ranked, *extra]}.values())
        _check_reads(context.get('reads'), filtered, catalog)
    else:  # Unversioned test adapters
        active = m.facts.get_recallable()
        ranked = rank_related(active, query, limit=6)
        with m.facts.transaction() as db:
            catalog = topics.directory(db)
    directory = [_select(t, ('id', 'name', 'aliases', 'scope')) for t in catalog]
    for t in directory:
        if t["id"] in nearest:
            t["match_rank"] = nearest.index(t["id"]) + 1
    candidates = [dict(id=f.id, revision=fact_action_revision(f),
                       content=f.content if f.id in work['_review'] else f.content[:600],
                       event_id=f.timeline.get('id'), weight=f.weight, retention_reason=f.retention_reason[:200],
                       status=f.status_on(now.date()), expires_at=f.expires_at,
                       subject=f.subject, kind=f.kind, event_date=f.event_date,
                       topic=primary.get(f.id, f.timeline.get('topic')), event_status=f.event_status, protected=_protected(f))
                  for f in ranked]
    work['visible_ids'] = [f.id for f in ranked]
    cfg = profile.get('user_portrait_config') or {}
    portrait = (profile.get('user_portrait') or {}) if cfg.get('enabled', True) else {}
    recent = recent_context_status(portrait, recent_context_ttl_hours(cfg), now.timestamp())
    mandates = [_select(item, ('id', 'version', 'name', 'title', 'topic', 'scope', 'description',
                               'instruction', 'field', 'fields')) for item in work.get('mandates', [])]
    if service is not None and mandates:
        _recent_entries(service, m.engine_version, mandates, verify_entries, context.get('reads', []))
    work['_entry_targets'] = [[task['id'], row['entry_id'], row['version']]
                              for task in mandates for row in task.get('recent_entries', ())]
    work['_next_pages'] = [f"{task['id']}:{task['entry_page']+1}" for task in mandates
                           if task.get('has_older_entries')]
    return dict(now=now.isoformat(), portrait=portrait.get('content', ''),
                recent_context='' if recent['expired'] else recent['content'],
                state=work.get('state', ''), topics=directory, candidates=candidates, rows=rows,
                maintenance=review,
                mandates=mandates, coverage_remaining=work.get('remaining', 0),
                reason=work.get('reason', 'auto'), allow_forget=work.get('allow_forget') is True,
                requests_left=work.get('requests_left'), context=_select(
                    context, ('reads', 'results', 'unresolved', 'remaining')))


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate decision key')
    return result


def _parse(text):
    try:
        result = json.loads(text, object_pairs_hook=_unique)
        _json(result).encode()  # Reject non-finite numbers and unpaired surrogates.
    except (ValueError, RecursionError):
        raise ValueError('invalid memory JSON') from None
    if (not isinstance(result, dict) or set(result) - {'operations', 'reads', 'continue', 'remaining', 'cognition'}
            or not isinstance(result.get('operations'), list)
            or not all(isinstance(op, dict) for op in result['operations'])
            or not isinstance(result.get('reads', []), list)
            or not isinstance(result.get('remaining', []), (str, list))
            or type(result.get('continue', False)) is not bool):
        raise ValueError('invalid memory decision')
    for read in result.get('reads', []):
        if (not isinstance(read, dict) or set(read) != {'name', 'query'}
                or read['name'] not in ('history_search', 'memory_search', 'topic_read', 'timeline', 'entry_page')
                or not isinstance(read['query'], str) or not 0 < len(read['query'].strip()) <= 256):
            raise ValueError('invalid memory read')
    return {'reads': [], 'continue': False, 'remaining': [], **result}


def _send_guard(check):
    """Let the transport worker recheck the runner's lease on its SQLite owner loop."""
    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()

    async def verify():
        if owner.done() or (hasattr(owner, 'cancelling') and owner.cancelling()):
            return False
        return check() is True

    def admit():
        pending = asyncio.run_coroutine_threadsafe(verify(), loop)
        try:
            return pending.result(timeout=15)
        finally:
            pending.cancel()

    return admit


def _recent_entries(service, version, mandates, verify, reads=()):
    owner = version.profile_id, version.profile_instance
    active = {t['id']: t for t in service.active(*owner)}
    for task in mandates:
        current = active.get(task['id'])
        if not current or any(current.get(k) != v for k, v in task.items()):
            raise PermissionError('stale mandate')
        view = service.preview(*owner, task['id'])
        if view['task'] != current:
            raise PermissionError('changed mandate')
        page = next((r["entry_page"] for r in reads if "entry_page" in r
                     and r.get("commitment_id") == task["id"]), 0)
        end = max(0, len(view["rows"]) - page * 5)
        rows = view["rows"][max(0, end-5):end]
        task["entry_page"] = page
        task["has_older_entries"] = end > 5
        if verify is not None:
            # An updated row may still contain fields from every earlier revision.
            evidence, imported = {}, set()
            for row in rows:
                history = row.get('history', [])
                if not history or not all(item.get('source_refs') for item in history):
                    continue
                # Only a host-confirmed import can establish the initial row.
                # Every later change still depends on its own live chat sources.
                first = history[0]
                origin = first['source_refs'][0]
                if (current.get('imported') and current.get('has_file') and isinstance(origin, dict)
                        and origin.get('source') == 'import' and type(origin.get('id')) is int
                        and origin['id'] > 0 and first['version'] == 1
                        and first['source_id'] == f"import:{origin['id']}"
                        and len(first['source_refs']) == 1):
                    history = history[1:]
                    if not history:
                        imported.add(row['entry_id'])
                        continue
                refs = [ref for item in history for ref in item['source_refs']]
                if all(isinstance(r, dict) and r.get('source') == 'single' for r in refs):
                    evidence[row['entry_id']] = [dict(r, speaker_role='user') for r in refs]
            allowed = verify(evidence) if evidence else set()
            rows = [r for r in rows if r['entry_id'] in allowed or r['entry_id'] in imported]
        entries = []
        for row in rows:
            values = _select(row['values'], current['fields'])
            entry = dict(entry_id=row['entry_id'], version=row['version'], values=values)
            if len(_json(values)) > 512:
                # Short measurements take precedence over long annotations.
                # Keep the revision visible and mark the preview as incomplete.
                small = {}
                for key, val in sorted(values.items(), key=lambda kv: len(_json(kv[1]))):
                    preview = val[:96] + '…' if isinstance(val, str) and len(val) > 96 else val
                    if len(_json({**small, key:preview})) <= 512:
                        small[key] = preview
                entry.update(values=small, truncated=True)
            entries.append(entry)
        task['recent_entries'] = entries


def make_decider(m, profile, app, ledger, *, transport=None):
    """Use one instance per runner job. The runner owns continuation and commit."""
    client = BudgetTransport(ledger, transport=transport)
    meter = InputMeter()

    async def decide(work, context):
        if not work['rows'] and not any(context.values()) and not work.get('mandates'):
            work['visible_ids'] = []
            return {'operations': [], 'reads': [], 'continue': False, 'remaining': []}
        check = work.get('_admit_send')
        if not callable(check) and (
                '_admit_send' in work or getattr(m.facts, 'version', None) is not None):
            raise PermissionError('missing memory send authorization')
        model, output, route = _route(app.state.config, m._cfg.get('extraction_llm_preset'))
        zone = work.get('timezone') or m._cfg.get('timezone')
        now = _local_time(time.time(), zone)
        active_profile = profile
        if getattr(m.facts, 'version', None) is not None:
            from .cognition import effective
            active_profile = effective(m, profile)
        persona, rules = _system(m, active_profile, app, work, now)
        service = getattr(app.state, 'memory_commitments', None)
        # An offline encoder can be slow on cold start. Only the V3 store
        # owns independent per-thread connections; other adapters stay on the host.
        args = m, active_profile, work, context, now, zone, service
        from . import vectors
        if (getattr(m.facts, "version", None) is not None and vectors._enabled(m)
                and vectors._route(m)[0] == "local"):
            data = await asyncio.to_thread(_materials, *args)
        else:
            data = _materials(*args)
        if context.get("last_error") == "invalid_decision":
            data["context"]["last_error"] = "invalid_decision"
            rules += ("\nThe previous command was invalid. Check the schema, operation types and visible references."
                      if work.get("locale") == "en" else
                      "\n上一份指令未通过校验，请检查输出格式、操作类型和允许引用的记录。")
        user_evidence = any(row.get('role') == 'user' and row.get('source') != 'reflection'
                            and not row.get('foreign_speaker') for row in data['rows'].values())
        data['cognition_enabled'] = [kind for kind in ('portrait', 'evolution')
                                     if m._cfg.get('v3_'+kind+'_enabled', True)
                                     and (kind != 'portrait' or user_evidence)]
        system = '\n\n'.join((persona, rules)).strip()
        prompt = _json(data)
        measured = meter.measure(dict(
            persona=persona, catalog=_json([data['topics'], data['candidates'], data['maintenance']]),
            mandates=_json(data['mandates']), source=_json(data['rows']),
            tools=rules + _json(data['context'])))
        rates, bound = quote(app, ledger, model, route, system, prompt, output)
        call = Call(m.engine_version.profile_id, work['key'], 'memory_v3', model,
                    bound, output, rates=rates,
                    parts={**measured['sections'], 'repeated': measured['repeated']})
        guard = _send_guard(check) if check is not None else None
        response = await asyncio.to_thread(client.generate, call, system=system, prompt=prompt,
                                           admit_send=guard, **route)
        reply = _parse(response.text)
        _resolve_topics(reply, data["topics"])
        if not user_evidence and isinstance(reply.get('cognition'), list):
            reply['cognition'] = [kind for kind in reply['cognition'] if kind != 'portrait']
        return maintenance.bind(reply, work, context)

    return decide
