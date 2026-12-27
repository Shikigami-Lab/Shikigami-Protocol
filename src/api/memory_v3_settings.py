"""Memory preferences only. This module cannot initialize or switch engines."""
from contextlib import ExitStack, contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from src.config.memory_v3 import (DEFAULTS, GLOBAL_ONLY, PROFILE_ONLY, RECALL_BOUNDS, RECALL_QUOTAS, REVIEW_CLOCK, check_turns, forget_setting, overrides,
                                  prompt_preview, resolve_settings, update_settings)
from src.memory.engine import EngineRegistry, StaleEngine
from src.memory.timeline_query import enabled
from src.memory.v3.api_guard import HEADER, admit_request, inspect_version, version_key


class SettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str
    request_id: UUID
    changes: dict = Field(min_length=1)


def _hash(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@contextmanager
def profile_guard(request, pid, *, write=False, require_key=False):
    from src.api.settings_ext import _PROFILES_DIR
    state = request.app.state
    try:
        with admit_request(request.app, pid):
            cached = getattr(state, "memory_managers", {}).get(pid)
            session = getattr(state, "session_manager", None)
            session = session.get_by_id(pid) if hasattr(session, "get_by_id") else None
            if (pid in getattr(state, "deleting_profiles", ()) or getattr(session, "retired", False)
                    or getattr(session, "profile_id", pid) != pid):
                raise StaleEngine()
            root = (getattr(session, "storage_root", None) or getattr(cached, "_storage_root", None)
                    or Path(_PROFILES_DIR) / pid)
            config = getattr(state, "config", None)
            memory = dict(getattr(config, "memory", {}))
            path = Path(_PROFILES_DIR) / (pid + ".json")
            if not path.is_file():
                raise HTTPException(404, "Profile missing")
            card = json.loads(path.read_text(encoding="utf8"))
            local = card.get("memory_config") or {}
            registry = EngineRegistry(root, pid, legacy_v2=enabled({**memory, **local}))
            version = inspect_version(registry)
            if cached is not None and (version.profile_instance or hasattr(cached, "engine_version")):
                if (getattr(cached, "engine_version", None) != version or
                        getattr(getattr(cached, "engine_registry", None), "root", None) != registry.root):
                    raise StaleEngine()
            if not hasattr(state, "controlled_memory_roots"):
                state.controlled_memory_roots = set()
            if version.profile_instance:
                state.controlled_memory_roots.add(registry.root)
            elif registry.root in state.controlled_memory_roots:
                raise StaleEngine()
            headers = getattr(request, "headers", None)
            supplied = headers.getlist(HEADER) if headers is not None else []
            if (supplied or (write and (require_key or version.profile_instance))) and supplied != [version_key(version)]:
                raise StaleEngine()
            with registry.transaction(version) if write and version.profile_instance else nullcontext():
                yield version, card, registry
    except (StaleEngine, sqlite3.Error):
        raise HTTPException(409, "Refresh memory settings") from None


def _model(state, cfg):
    config = state.config
    name = cfg["extraction_llm_preset"] or config.default_llm
    preset = config.llm_presets.get(name) if name != "__none__" else None
    model = (preset or {}).get("model")
    strict = cfg["v3_daily_cost"] is not None or cfg["v3_total_cost"] is not None
    pricing = getattr(state, "memory_v3_pricing_ready", None)
    try:
        ready = bool(model and callable(pricing) and pricing(preset) is True)
    except Exception:
        ready = False
    reason = None
    if not cfg["enabled"]:
        reason = "disabled"
    elif name == "__none__":
        reason = "generation_disabled"
    elif not model:
        reason = "model_missing"
    elif strict and not ready:
        reason = "pricing_unknown"
    elif strict and preset.get("max_tokens") is None:
        reason = "output_unbounded"
    return {"preset": name, "model": model, "pricing_configured": ready, "strict": strict}, reason


def _view(state, card, version, locale):
    memory = state.config.memory
    local = card.get("memory_config") or {}
    raw = local if version else memory
    cfg = resolve_settings(memory, card)
    values = {k: raw[k] for k in DEFAULTS if raw.get(k) is not None
              and k not in (GLOBAL_ONLY if version else PROFILE_ONLY)}
    values["v3_prompts"] = overrides(raw)
    if "day_summary_enabled" in values or "v3_diary_enabled" in values:
        values["day_summary_enabled"] = cfg["day_summary_enabled"]
    sources = {k: "profile" if version and k in values else "global" if memory.get(k) is not None
               else "default" for k in DEFAULTS}
    _, source = forget_setting(memory, local)
    sources["v3_allow_forget"] = "original" if source == "profile" and "v3_allow_forget" not in values else source
    for key in REVIEW_CLOCK:
        if sources[key] == "default":
            sources[key] = "schedule"
    for key in PROFILE_ONLY - values.keys():
        sources[key] = "default"
    if cfg["v3_diary_enabled"] and not local.get("day_summary_enabled"):
        sources["day_summary_enabled"] = "profile" if local.get("v3_diary_enabled") else "global"
    for key, old in (("v3_portrait_enabled", "user_portrait_config"),
                     ("v3_evolution_enabled", "persona_evolved")):
        if sources[key] == "default" and "enabled" in (card.get(old) or {}):
            sources[key] = "original"
    if sources["v3_evolution_interval"] == "default" and "min_interval_turns" in (card.get("persona_evolved") or {}):
        sources["v3_evolution_interval"] = "original"
    model, reason = _model(state, cfg)
    token = version.token() if version else None
    previews = {lang: prompt_preview(memory, local, lang, profile=bool(version)) for lang in ("zh", "en")}
    inherited = resolve_settings(memory, {}) if version else DEFAULTS
    return dict(values=values, effective=cfg, sources=sources, version=token, model=model,
                inherited_quotas={k: inherited[k] for k in RECALL_QUOTAS},
                shared_revision=shared_revision(memory), recall_bounds=RECALL_BOUNDS,
                presets=list(state.config.llm_presets), paused_reason=reason,
                prompts=previews[locale], prompts_by_locale=previews,
                revision=_hash([token, values, cfg, sources, model, raw.get("day_summary_enabled"),
                                memory.get("v3_prompts"), memory.get("task_prompts")]))


def _write_card(path, card):
    with NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(card, f, ensure_ascii=False, indent=2)
            f.close()
            os.replace(tmp, path)
        finally:
            f.close()
            tmp.unlink(missing_ok=True)


DAY_KEYS = {"enabled", "day_summary_enabled", "v3_diary_enabled"}


def shared_revision(memory):
    # The shared Classic editor can still change its own independent limit.
    shared = {k: memory.get(k, v) for k, v in DEFAULTS.items() if not k.startswith("v3_")}
    shared["max_facts_in_prompt"] = memory.get("max_facts_in_prompt")
    return _hash(shared)


@contextmanager
def _day_transition(state, registry, version, before, after):
    from src.memory.v3 import diary
    from src.memory.v3.store import V3Store
    if version.engine != "v3" or all(before[k] == after[k] for k in DAY_KEYS):
        yield
        return
    manager = getattr(state, "memory_managers", {}).get(version.profile_id)
    if manager is None:
        # The previous save may already have evicted this manager. Bind only the
        # active store, without starting a worker or constructing model clients.
        manager = SimpleNamespace(engine_version=version, facts=V3Store(registry, version))
    # Revoke before publishing and grant only after a successful file replace.
    # A failed enable must never make intervening conversations eligible.
    reduced = {**after, **{k: before[k] and after[k] for k in DAY_KEYS}}
    if any(before[k] != reduced[k] for k in DAY_KEYS):
        diary.sync_settings(manager, settings=reduced)
    yield
    if any(after[k] != reduced[k] for k in DAY_KEYS):
        diary.sync_settings(manager, settings=after)


def save_global(request, yaml, data):
    """Publish global switches and invalidate cached managers even if a grant fails."""
    from src.api.settings_ext import _PROFILES_DIR, _validate_profile_id, _save_yaml
    state = request.app.state
    memory = data["memory"]
    previous = state.config.memory
    managers = getattr(state, "memory_managers", {})
    with ExitStack() as stack:
        if any(previous.get(k, DEFAULTS[k]) != memory.get(k, DEFAULTS[k]) for k in DAY_KEYS):
            for path in Path(_PROFILES_DIR).glob("*.json"):
                pid = path.stem
                if not (path.parent / pid / "memory_control.sqlite3").exists() and pid not in managers:
                    continue
                _validate_profile_id(pid)
                version, card, registry = stack.enter_context(profile_guard(request, pid))
                stack.enter_context(_day_transition(state, registry, version,
                    resolve_settings(previous, card), resolve_settings(memory, card)))
        _save_yaml(yaml, data)
        state.config.memory = dict(memory)
        managers.clear()


def _apply(request, card, version, registry, changes):
    from src.api.settings_ext import _PROFILES_DIR, _load_yaml, _validate_profile_id
    state = request.app.state
    pid = version.profile_id if version else None
    managers = getattr(state, "memory_managers", {})
    root = Path(_PROFILES_DIR)
    try:
        if pid:
            before = resolve_settings(state.config.memory, card)
            memory = card.setdefault("memory_config", {})
            update_settings(memory, changes, profile=True)
            check_turns(state.config.memory, card)
            after = resolve_settings(state.config.memory, card)
            with _day_transition(state, registry, version, before, after):
                if before["group_chat_merge_into_history"] != after["group_chat_merge_into_history"]:
                    from src.memory.source_policy import SourcePolicy
                    SourcePolicy(registry.root, profile_id=pid).merge_changed()
                _write_card(root / (pid + ".json"), card)
                managers.pop(pid, None)
        else:
            yaml, data = _load_yaml()
            memory = data.setdefault("memory", {})
            update_settings(memory, changes, profile=False)
            check_turns(memory, {})
            if {"v3_min_turns", "v3_force_turns"} & changes.keys():
                for path in root.glob("*.json"):
                    _validate_profile_id(path.stem)
                    check_turns(memory, json.loads(path.read_text(encoding="utf8")))
            save_global(request, yaml, data)
    except (ValueError, TypeError):
        raise HTTPException(422, "Invalid setting or inherited turn limits") from None


def _settings(request, body=None):
    state = request.app.state
    pid = request.path_params.get("profile_id")
    locale = "en" if request.query_params.get("locale") == "en" else "zh"
    guard = profile_guard(request, pid, write=bool(body), require_key=True) if pid else nullcontext((None, {}, None))
    with guard as (version, card, registry):
        headers = {"Cache-Control": "no-store"}
        if version:
            headers[HEADER] = version_key(version)
        view = _view(state, card, version, locale)
        if body:
            if not hasattr(state, "memory_settings_receipts"):
                state.memory_settings_receipts = {}
            receipts = state.memory_settings_receipts
            key = (pid, body.request_id)
            signature = _hash([headers, body.revision, body.changes])
            if key in receipts:
                if receipts[key] != (signature, view["revision"]):
                    raise HTTPException(409, "Settings changed")
            else:
                if body.revision != view["revision"]:
                    raise HTTPException(409, "Settings changed")
                _apply(request, card, version, registry, body.changes)
                view = _view(state, card, version, locale)
                if len(receipts) >= 512:
                    receipts.pop(next(iter(receipts)))
                receipts[key] = (signature, view["revision"])
            view.update(status="applied", request_id=str(body.request_id))
        return JSONResponse(view, headers=headers)


async def read_settings(request: Request):
    return _settings(request)


async def patch_settings(request: Request, body: SettingsPatch):
    response = _settings(request, body)
    if {"enabled", "v3_evolution_enabled", "v3_self_evolution_enabled", "extraction_llm_preset"} & body.changes.keys():
        from src.memory.v3.revisit import schedule_anchor
        sm = getattr(request.app.state, "session_manager", None)
        pid = request.path_params.get("profile_id")
        if sm and pid:
            schedule_anchor(request.app, sm.get_by_id(pid))
        elif sm and hasattr(sm, "list_sessions"):
            for session in sm.list_sessions():
                schedule_anchor(request.app, session)
    return response
