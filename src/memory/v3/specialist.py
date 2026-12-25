"""Single-shot memory generations with host-controlled pricing, routing and scope."""
import asyncio
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import httpx

from .budget import BudgetDenied, Call, Rates
from .transport import BudgetTransport


def pricing_ready(preset):
    from src.agent.model_gateway import model_route
    try:
        route = model_route(preset)
        return not route["native_google"] and _known(route["model"], route["target"])
    except (ValueError, AttributeError, TypeError):
        return False


def _known(model, url):
    endpoint = urlsplit(url)
    return (endpoint.scheme == "https" and endpoint.netloc == "api.deepseek.com"
            and endpoint.path in {"/chat/completions", "/v1/chat/completions"}
            and not endpoint.query and not endpoint.fragment and model == "deepseek-flash")


def price(*, model, provider, url, system, prompt, output_bound):
    # Upper tariff in nanoyuan/token. No cache discount is assumed at admission.
    # https://api-docs.deepseek.com/zh-cn/quick_start/pricing/ (2026-12-21)
    if provider != "openai" or not _known(model, url) or (output_bound is not None and output_bound <= 0):
        raise BudgetDenied("no trusted rate")
    return Rates(2000, 8000, cached=40), len(system.encode()) + len(prompt.encode()) + 512


def quote(app, ledger, model, route, system, prompt, output):
    policy = getattr(app.state, 'memory_rate_policy', None)
    if policy is not None:
        try:
            rates, bound = policy(model=model, provider=route['provider'], url=route['url'],
                                  system=system, prompt=prompt, output_bound=output)
        except Exception:
            if policy is not price or ledger.strict:
                raise BudgetDenied('memory rate policy unavailable') from None
        else:
            if not isinstance(rates, Rates) or type(bound) is not int or bound <= 0:
                raise BudgetDenied('missing trusted rates or input bound')
            return rates, bound
    return None, len(system.encode()) + len(prompt.encode()) + 256


async def generate(app, m, *, purpose, job_id, system, prompt, valid, ledger=None, transport=None,
                   preset=None, minimum_output=0, timeout=90):
    from .decision import _route, _send_guard
    from .host import _ledger
    if not m._cfg.get("enabled") or m.engine_version.engine != 'v3' or valid() is not True:
        raise PermissionError('stale memory scope')
    model, output, route = _route(app.state.config, m._cfg.get('extraction_llm_preset') if preset is None else preset)
    if output is not None:
        output = max(output, minimum_output)
    ledger = ledger or _ledger(m)
    rates, bound = quote(app, ledger, model, route, system, prompt, output)
    call = Call(m.engine_version.profile_id, job_id, purpose, model, bound, output, rates,
                parts={'tools':len(system.encode()),'source':len(prompt.encode())})
    own = None
    if transport is None and preset is not None and (proxy := _proxy(route['url'])):
        # The character's chat model may only be reachable the way chat reaches it.
        transport = own = httpx.HTTPTransport(retries=0, trust_env=False, proxy=proxy)
    client = BudgetTransport(ledger, transport=transport, timeout=timeout)
    try:
        response = await asyncio.to_thread(client.generate, call, system=system, prompt=prompt,
                                           admit_send=_send_guard(valid), **route)
    finally:
        if own:
            own.close()
    if valid() is not True:
        raise PermissionError('memory scope changed')
    return response.text


def _proxy(url):
    """The proxy ordinary chat would use for this host, if any."""
    host, proxies = urlsplit(url).hostname or "", getproxies()
    if proxy_bypass(host) or host in ("localhost", "127.0.0.1", "::1"):
        return None
    return proxies.get(urlsplit(url).scheme) or proxies.get("all")


def snapshot(m, job_id=None):
    """Current generation details only. Hard limits include all generations."""
    from .host import _ledger
    from datetime import date
    mine = m._cfg.get('v3_daily_cost')
    total = m._global_memory_cfg.get('v3_total_cost')
    daily = min((x for x in (mine,total) if x is not None), default=None)
    ready = getattr(m, 'v3_pricing_ready', False)
    owner = m.engine_version.profile_id
    pending = 'reserved','sending','unknown'
    rows = []
    try:
        ledger = _ledger(m, create=False)
        with ledger._db(write=False) as db:
            if job_id is not None:
                rows = db.execute("""SELECT purpose,state,input_tokens,output_tokens,reasoning_tokens,
                    cost,elapsed_ms FROM attempts WHERE profile_id=? AND job_id=? AND state!='released'
                    ORDER BY rowid""", (owner, ledger.namespace + job_id)).fetchall()
            else:
                rows = db.execute("""SELECT profile_id,state,cost,reserved_cost FROM attempts
                    WHERE (day=? AND state='settled') OR state IN (?,?,?)""",
                    (date.today().isoformat(), *pending)).fetchall()
    except FileNotFoundError:
        pass
    except (BudgetDenied, OSError):
        if job_id is not None:
            return dict(calls=None, cost=None, usage=[])
        return dict(daily_cost=daily, spent_cost=None, remaining_cost=None, pending_cost=None,
                    pending_calls=None, pricing_configured=False, reason='ledger_unavailable')

    def amount(records):
        values = [r['reserved_cost' if r['state'] in pending else 'cost'] for r in records]
        return None if None in values else sum(values)

    if job_id is not None:
        return dict(calls=len(rows), cost=None if any(r['state'] in pending for r in rows) else amount(rows),
                    usage=[dict(r) for r in rows])
    own = [r for r in rows if r['profile_id'] == owner]
    open_items = [r for r in own if r['state'] in pending]
    remaining = []
    for cap, scope in ((mine,own),(total,rows)):
        if cap is not None:
            spent = amount(scope)
            if spent is None:
                remaining = []
                break
            remaining.append(max(0, cap - spent))
    return dict(daily_cost=daily, spent_cost=amount(r for r in own if r['state']=='settled'),
                remaining_cost=min(remaining,default=None), pending_calls=len(open_items),
                pending_cost=amount(open_items), pricing_configured=ready)
