"""
settings_ext.py — Extended settings endpoints (P5-A)

Provides persistent CRUD for:
  • LLM presets (GET/POST/PUT/DELETE + set-active)
  • TTS config (voices list + save)
  • Profiles (GET/POST/PUT/DELETE) — each profile is bound 1:1 to a session
  • System config (log_level, max_history_turns)

All writes use ruamel.yaml to preserve YAML comments in config/app.yaml.
Profile CRUD operates directly on profiles/*.json files and syncs SessionManager.
"""

import asyncio
import ipaddress
import json
import logging
import os
import sys
import re
import shutil
import tempfile
import time
from pathlib import Path, PureWindowsPath
from typing import Literal, Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from src.utils.memory_time import annual_date

from src.api import memory_v3_settings as v3_settings
from src.config.app_config import DEFAULT_CURATION_ACTIVE_LIMIT, DEFAULT_CURATION_BATCH_SIZE, MAX_CURATION_BATCH_SIZE
from src.config.emotion_keys import emotion_keys_csv_for_wizard
from src.config.memory_prompts import memory_prompt_settings, profile_memory_settings
from src.llm.registry import get_provider
from src.lorebooks.entry_utils import normalize_lorebook_entry_for_storage
from src.memory.embedding import (
    EMBEDDING_ENDPOINT_ENV,
    EMBEDDING_KEY_ENV,
    EMBEDDING_KEY_MANAGED,
    bind_legacy_embedding_config,
    embedding_credential_values,
    embedding_endpoint,
    embedding_key_binding,
    resolve_dedicated_embedding_key,
    resolve_embedding_api_key,
)
from src.utils.paths import get_project_root

_STATIC_AVATARS_DIR = "static/avatars"

logger = logging.getLogger(__name__)

_YAML_PATH = os.path.join(get_project_root(), "config", "app.yaml")
_ENV_FILE_PATH = os.path.join(get_project_root(), ".env")
_PROFILES_DIR = os.path.join(get_project_root(), "profiles")


def _has_control(value: str) -> bool:
    return bool(re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", value))


def _validate_path_component(name: str) -> None:
    if (not name or name.endswith((".", " ")) or _has_control(name)
            or any(char in name for char in '/\\:<>|"*?')
            or PureWindowsPath(name).is_reserved()):
        raise HTTPException(400, detail="Invalid profile path")


def _contained_path(root: str, *parts: str) -> str:
    base = Path(root).resolve()
    path = base.joinpath(*parts)
    try:
        # A redirected path can also alias another profile within this root.
        if not path.is_relative_to(base) or path.resolve() != path:
            raise ValueError("redirected profile path")
    except (ValueError, OSError, RuntimeError):
        raise HTTPException(400, detail="Invalid profile path") from None
    return str(path)


def _validate_profile_id(profile_id: str) -> None:
    _validate_path_component(profile_id)
    _contained_path(_PROFILES_DIR, f"{profile_id}.json")
    _contained_path(_PROFILES_DIR, f"{profile_id}.json.tmp")
    _contained_path(_PROFILES_DIR, profile_id)
    for filename in ("segments_config.json", "user_portrait_changelog.json",
                     "persona_changelog.json", "affinity_state.json"):
        _contained_path(_PROFILES_DIR, profile_id, filename)


async def _validate_profile_request(request: Request) -> None:
    profile_id = request.path_params.get("profile_id")
    if profile_id is not None:
        _validate_profile_id(profile_id)


router = APIRouter(dependencies=[Depends(_validate_profile_request)])


def _http_origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.path or parts.query or parts.fragment):
        raise ValueError("Invalid HTTP origin")
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def _local_settings_host(host: str, configured_host: str) -> bool:
    trusted = os.environ.get("SHIKIGAMI_SETTINGS_TRUSTED_HOSTS", "").lower().split(",")
    if host in ("localhost", configured_host.lower()) or host in map(str.strip, trusted):
        return True
    try:
        address = ipaddress.ip_address(host)
        return address.is_loopback or address.is_private or address.is_link_local
    except ValueError:
        return False


async def guard_settings_access(request: Request, call_next):
    """Protect the settings/profile surface independently of CORS."""
    path = request.scope["path"]
    root_path = request.scope.get("root_path", "").rstrip("/")
    if root_path and path.startswith(root_path + "/"):
        path = path[len(root_path):]
    guarded = ("/settings", "/profiles", "/memory", "/sessions", "/lorebooks",
               "/api/settings", "/api/agent/settings", "/api/agent/daily-report", "/api/tools", "/api/profiles",
               "/api/preferences", "/api/setup")
    if any(path == prefix or path.startswith(prefix + "/") for prefix in guarded):
        origins = request.headers.getlist("origin")
        hosts = request.headers.getlist("host")
        config = getattr(request.app.state, "config", None)
        try:
            if len(hosts) != 1 or len(origins) > 1:
                raise ValueError("Invalid settings request headers")
            target = _http_origin(f"{request.scope['scheme']}://{hosts[0]}")
            if (not _local_settings_host(target[1], getattr(config, "host", ""))
                    or request.headers.get("sec-fetch-site") in ("cross-site", "same-site")
                    or (origins and _http_origin(origins[0]) != target)):
                raise ValueError("Untrusted settings origin")
        except ValueError:
            return JSONResponse(status_code=403, content={"detail": "Open settings from this application"})
        if path.startswith("/api/profiles/") or path == "/api/tools":
            profile_id = (
                path.removeprefix("/api/profiles/").split("/", 1)[0]
                if path.startswith("/api/profiles/") else request.query_params.get("profile_id")
            )
            if profile_id:
                try:
                    _validate_profile_id(profile_id)
                except HTTPException as exc:
                    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return await call_next(request)


@router.get("/settings/emotion_keys")
async def get_emotion_keys(request: Request):
    """Ordered emotion keys for settings UI ."""
    from src.config.emotion_keys import emotion_keys_for_api

    return {"keys": emotion_keys_for_api()}


# ─────────────────────────────────────────────────────────────────────────────
# YAML helpers (ruamel preserves comments)
# ─────────────────────────────────────────────────────────────────────────────

def load_yaml():
    """读取 app 配置 YAML（ruamel 保留注释）。供设置类 API 模块复用。"""
    from ruamel.yaml import YAML
    y = YAML()
    y.preserve_quotes = True
    if not os.path.exists(_YAML_PATH):
        return y, {}
    with open(_YAML_PATH, "r", encoding="utf-8") as f:
        return y, y.load(f)


def save_yaml(y, data):
    """原子写 app 配置 YAML。"""
    os.makedirs(os.path.dirname(_YAML_PATH), exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=os.path.dirname(_YAML_PATH), delete=False,
    ) as f:
        staged = Path(f.name)
        try:
            y.dump(data, f)
            f.close()
            os.replace(staged, _YAML_PATH)
        finally:
            f.close()
            staged.unlink(missing_ok=True)


# 历史私有名保留为兼容别名（模块内部沿用）
_load_yaml = load_yaml
_save_yaml = save_yaml


_ENV_FILE = _ENV_FILE_PATH


def _env_key_name(preset_name: str) -> str:
    """Return the .env variable name for a given preset (matches app_config.py convention)."""
    return f"{preset_name.upper().replace(' ', '_')}_API_KEY"


def _ensure_bg_loops(app, session) -> None:
    """Start ASE (and reflection if needed) background loops for a session
    that was loaded after server startup. Safe to call on already-running sessions."""
    if session is None:
        return
    ase_engine = getattr(app.state, "ase_engine", None)
    if ase_engine and hasattr(ase_engine, "_start_session_loop"):
        ase_cfg = getattr(app.state, "config", None)
        if ase_cfg:
            ase_cfg = ase_cfg.get_ase_config() if hasattr(ase_cfg, "get_ase_config") else {}
        if ase_cfg and ase_cfg.get("enabled"):
            ase_engine._start_session_loop(session)


def _validate_env_value(value: str) -> None:
    if _has_control(value) or "${" in value:
        raise HTTPException(400, detail="Invalid environment value")


def _validate_env_updates(updates: dict[str, str]) -> None:
    for name, value in updates.items():
        if not re.fullmatch(r"[\w.-]+", name):
            raise HTTPException(400, detail="Invalid environment variable name")
        _validate_env_value(value)


def _write_env_file(updates: dict[str, str]) -> None:
    from dotenv import dotenv_values, set_key, unset_key

    if not updates:
        return
    destination = Path(_ENV_FILE)
    if not destination.exists() and not any(updates.values()):
        return
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as f:
        staged = Path(f.name)
    try:
        if destination.exists():
            shutil.copyfile(destination, staged)
        existing = dotenv_values(staged, interpolate=False)
        for name, value in updates.items():
            if value:
                set_key(staged, name, value.replace("\\", "\\\\"))
            elif name in existing:
                unset_key(staged, name)
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


def _publish_env_updates(updates: dict[str, str]) -> None:
    # Remove replaced values before publishing their new metadata. A runtime
    # reader may briefly see no embedding key, but never an old key newly bound.
    if EMBEDDING_KEY_ENV in updates:
        os.environ.pop(EMBEDDING_KEY_ENV, None)
    for name, value in updates.items():
        if name == EMBEDDING_KEY_ENV:
            continue
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)
    if updates.get(EMBEDDING_KEY_ENV):
        os.environ[EMBEDDING_KEY_ENV] = updates[EMBEDDING_KEY_ENV]


def _update_env(updates: dict[str, str]) -> None:
    """Validate and replace a group of dotenv values in one file operation."""
    _validate_env_updates(updates)
    _write_env_file(updates)
    _publish_env_updates(updates)


# ─────────────────────────────────────────────────────────────────────────────
# LLM Presets
# ─────────────────────────────────────────────────────────────────────────────

def _check_preset_env_name(name: str, other_names) -> str:
    env_name = _env_key_name(name)
    if not name.strip() or not re.fullmatch(r"[\w.-]+", env_name):
        raise HTTPException(400, detail="Invalid preset name")
    if env_name == EMBEDDING_KEY_ENV or any(_env_key_name(other) == env_name for other in other_names):
        raise HTTPException(409, detail={"code": "preset_env_key_conflict"})
    return env_name


def load_managed_preset_keys(config: Any) -> None:
    """Settings-managed presets use the dotenv file, even if a launcher inherited a stale key."""
    from dotenv import dotenv_values

    managed = [(name, preset) for name, preset in config.llm_presets.items()
               if preset.get("api_key_env_managed") is True]
    if managed:
        values = dotenv_values(_ENV_FILE)
        for name, preset in managed:
            preset["api_key"] = (values.get(_env_key_name(name)) or "").strip()


def _restore_config_file(path: Path, content: Optional[bytes]) -> None:
    if content is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        staged = Path(f.name)
        try:
            f.write(content)
            f.close()
            os.replace(staged, path)
        finally:
            f.close()
            staged.unlink(missing_ok=True)


def _save_yaml_with_credentials(y, data: dict, updates: dict[str, str]) -> None:
    """Commit in an order that cannot pair a file credential with the wrong endpoint."""
    from dotenv import dotenv_values

    _validate_env_updates(updates)
    if not updates:
        _save_yaml(y, data)
        return

    yaml_path, env_path = Path(_YAML_PATH), Path(_ENV_FILE)
    prior_yaml = yaml_path.read_bytes() if yaml_path.exists() else None
    prior_env = env_path.read_bytes() if env_path.exists() else None
    existing = dotenv_values(env_path, interpolate=False)
    neutral = {name: "" for name in updates if name in existing}
    _write_env_file(neutral)
    yaml_saved = False
    try:
        _save_yaml(y, data)
        yaml_saved = True
        _write_env_file({name: value for name, value in updates.items() if value})
    except Exception:
        # If YAML restoration fails, leave dotenv neutralized. The committed
        # config then remains keyless instead of borrowing the prior key.
        if yaml_saved:
            _restore_config_file(yaml_path, prior_yaml)
        if neutral:
            _restore_config_file(env_path, prior_env)
        raise
    _publish_env_updates(updates)


def _refresh_analysis_provider(config: Any) -> None:
    from src.llm.registry import ensure_analysis_provider, unregister_role_provider

    # Startup has no previously registered provider. A live edit can remove
    # the selection, so clear the old provider before using the startup resolver.
    unregister_role_provider("analysis")
    ensure_analysis_provider(config)


@router.get("/settings/llm/presets")
async def get_llm_presets(request: Request):
    """Return all LLM presets.  API keys are never returned — only has_key bool."""
    config = request.app.state.config
    result = {}
    for name, p in config.llm_presets.items():
        result[name] = {
            "type":                   p.get("type", "openai_compat"),
            "base_url":               p.get("base_url", ""),
            "model":                  p.get("model", ""),
            "has_key":                bool(p.get("api_key", "")),
            "temperature":            p.get("temperature", 1.0),
            "top_p":                  p.get("top_p", 0.95),
            "presence_penalty":       p.get("presence_penalty", 0.0),
            "frequency_penalty":      p.get("frequency_penalty", 0.0),
            "unsupported_params":     p.get("unsupported_params", []),
            "max_tokens":             p.get("max_tokens"),
            "extra_body":             p.get("extra_body"),
            "safety_settings":        p.get("safety_settings"),
        }
    return {
        "presets": result,
        "active":  config.default_llm,
    }


@router.get("/settings/llm/presets/{name}/models")
async def list_llm_preset_models(name: str, request: Request):
    """List model IDs available to a saved LLM preset without exposing its API key."""
    config = request.app.state.config
    preset = config.llm_presets.get(name)
    if not preset:
        raise HTTPException(status_code=404, detail={"code": "preset_not_found"})

    try:
        provider = get_provider(preset)
        list_models = getattr(provider, "list_models", None)
        if not callable(list_models):
            raise HTTPException(status_code=501, detail={"code": "model_listing_unsupported"})
        return {"models": await list_models()}
    except HTTPException:
        raise
    except Exception as exc:
        upstream_status = getattr(exc, "status_code", None)
        logger.warning(
            "[settings] model discovery failed for preset %s (%s)",
            name,
            upstream_status or type(exc).__name__,
        )
        return JSONResponse(
            status_code=502,
            content={
                "detail": {
                    "code": "model_discovery_failed",
                    "upstream_status": upstream_status,
                }
            },
        )


class LLMPresetBody(BaseModel):
    name: str
    type: str = "openai_compat"
    api_key: Optional[str] = None          # None = keep existing; "" = clear
    base_url: str = ""
    model: str = ""
    temperature: float = 1.0
    top_p: float = 0.95
    presence_penalty: float = 0.0
    frequency_penalty: float = 0.0
    unsupported_params: List[str] = []
    max_tokens: Optional[int] = Field(default=None, gt=0)
    extra_body: Optional[Dict[str, Any]] = None
    safety_settings: Optional[List[Dict[str, Any]]] = None  # 仅 type=gemini 生效


def _merge_preset_advanced_fields(body: LLMPresetBody, preset: dict, previous: dict) -> None:
    for name in ("max_tokens", "extra_body", "safety_settings"):
        value = getattr(body, name) if name in body.model_fields_set else previous.get(name)
        if value is not None:
            preset[name] = value


@router.post("/settings/llm/presets")
async def create_llm_preset(request: Request, body: LLMPresetBody):
    """Create a new LLM preset and persist it to app.yaml."""
    config = request.app.state.config
    if body.name in config.llm_presets:
        raise HTTPException(status_code=409, detail=f"Preset '{body.name}' already exists")

    y, data = _load_yaml()
    if "llm_presets" not in data:
        data["llm_presets"] = {}
    env_name = _check_preset_env_name(body.name, config.llm_presets.keys() | data["llm_presets"].keys())

    # Write api_key to .env (source of truth); YAML only stores empty string
    final_api_key = body.api_key or ""

    preset_data: Dict[str, Any] = {
        "type":                  body.type,
        "api_key":               "",   # key lives in .env, not YAML
        "api_key_env_managed":   True,
        "base_url":              body.base_url,
        "model":                 body.model,
        "temperature":           body.temperature,
        "top_p":                 body.top_p,
    }
    if body.presence_penalty != 0.0:
        preset_data["presence_penalty"] = body.presence_penalty
    if body.frequency_penalty != 0.0:
        preset_data["frequency_penalty"] = body.frequency_penalty
    if body.unsupported_params:
        preset_data["unsupported_params"] = body.unsupported_params
    _merge_preset_advanced_fields(body, preset_data, {})

    data["llm_presets"][body.name] = preset_data
    _save_yaml_with_credentials(y, data, {env_name: final_api_key})

    # Hot-reload: keep actual key in memory (not the empty YAML value)
    config.llm_presets[body.name] = dict(preset_data)
    config.llm_presets[body.name]["api_key"] = final_api_key

    # Re-register analysis provider in case this preset is used for analysis
    _refresh_analysis_provider(config)

    return {"ok": True, "name": body.name}


@router.put("/settings/llm/presets/{name}")
async def update_llm_preset(name: str, request: Request, body: LLMPresetBody):
    """Update an existing LLM preset and persist. Hot-reloads immediately."""
    config = request.app.state.config

    y, data = _load_yaml()
    presets = data.get("llm_presets", {})
    existing = config.llm_presets.get(name)
    if existing is None:
        raise HTTPException(404, detail={"code": "preset_not_found"})
    other_names = (config.llm_presets.keys() | presets.keys()) - {name}
    env_name = _check_preset_env_name(body.name, other_names)
    old_env_name = _env_key_name(name)

    # Determine final api_key: None means keep existing; empty string means clear
    existing_key = existing.get("api_key", "")
    final_key = existing_key if body.api_key is None else body.api_key

    # Keeping the stored key while base_url changes would send that key to the new endpoint on the
    # next call, so anyone able to reach this API could point a preset at a server they control.
    # Changing base_url requires entering the key again (or clearing it explicitly).
    existing_endpoint = (existing.get("type", "openai_compat"), existing.get("base_url") or "")
    if body.api_key is None and existing_key and (body.type, body.base_url) != existing_endpoint:
        raise HTTPException(
            status_code=400,
            detail="Enter or clear the API key to change the provider or base URL.",
        )

    rename = body.name != name
    old_key_shared = old_env_name == EMBEDDING_KEY_ENV or any(
        _env_key_name(other) == old_env_name for other in other_names
    )
    if rename and old_key_shared and body.api_key is None:
        raise HTTPException(409, detail={"code": "preset_env_key_conflict"})
    updates = {env_name: final_key}
    if old_env_name != env_name and not old_key_shared and re.fullmatch(r"[\w.-]+", old_env_name):
        updates[old_env_name] = ""
    preset_data: Dict[str, Any] = {
        "type":                  body.type,
        "api_key":               "",   # key lives in .env, not YAML
        "api_key_env_managed":   True,
        "base_url":              body.base_url,
        "model":                 body.model,
        "temperature":           body.temperature,
        "top_p":                 body.top_p,
    }
    # Only include penalty params if not in unsupported
    if "presence_penalty" not in body.unsupported_params:
        preset_data["presence_penalty"] = body.presence_penalty
    if "frequency_penalty" not in body.unsupported_params:
        preset_data["frequency_penalty"] = body.frequency_penalty
    if body.unsupported_params:
        preset_data["unsupported_params"] = body.unsupported_params
    _merge_preset_advanced_fields(body, preset_data, existing)

    data["llm_presets"] = presets
    if rename:
        presets.pop(name, None)
        if config.default_llm == name:
            data["default_llm"] = body.name
    presets[body.name] = preset_data
    _save_yaml_with_credentials(y, data, updates)

    # Hot-reload: keep actual key in memory (not the empty YAML value)
    if rename:
        config.llm_presets.pop(name, None)
        if config.default_llm == name:
            config.default_llm = body.name
    config.llm_presets[body.name] = {**preset_data, "api_key": final_key}

    # Re-register analysis provider in case this preset is used for analysis
    _refresh_analysis_provider(config)

    return {"ok": True, "name": body.name}


@router.delete("/settings/llm/presets/{name}")
async def delete_llm_preset(name: str, request: Request):
    """Delete a preset. Refuses if it is currently the active preset."""
    config = request.app.state.config
    if config.default_llm == name:
        raise HTTPException(status_code=400, detail="Cannot delete the active preset. Switch to another preset first.")

    y, data = _load_yaml()
    presets = data.get("llm_presets", {})
    if name not in presets:
        raise HTTPException(status_code=404, detail=f"Preset '{name}' not found")

    del presets[name]
    env_name = _env_key_name(name)
    remaining_names = (config.llm_presets.keys() | presets.keys()) - {name}
    updates = {}
    if (env_name != EMBEDDING_KEY_ENV and re.fullmatch(r"[\w.-]+", env_name)
            and all(_env_key_name(other) != env_name for other in remaining_names)):
        updates[env_name] = ""
    _save_yaml_with_credentials(y, data, updates)
    config.llm_presets.pop(name, None)
    _refresh_analysis_provider(config)
    return {"ok": True}


class SetActiveBody(BaseModel):
    name: str


@router.post("/settings/llm/active")
async def set_active_llm(request: Request, body: SetActiveBody):
    """Set the active LLM preset. Takes effect immediately for the next chat request."""
    config = request.app.state.config
    if body.name not in config.llm_presets:
        raise HTTPException(status_code=404, detail=f"Preset '{body.name}' not found")

    config.default_llm = body.name

    # Persist to YAML
    y, data = _load_yaml()
    data["default_llm"] = body.name
    _save_yaml(y, data)

    # Re-register analysis provider in case it uses the active model (preset = "")
    _refresh_analysis_provider(config)

    return {"ok": True, "active": body.name}


@router.post("/settings/llm/presets/{name}/test")
async def test_llm_preset(name: str, request: Request):
    """测试指定 LLM 预设是否可用，并返回响应时间（毫秒）。"""
    config = request.app.state.config
    preset = config.llm_presets.get(name)
    if not preset:
        raise HTTPException(status_code=404, detail=f"Preset '{name}' not found")
    try:
        provider = get_provider(preset)
        t0 = time.perf_counter()
        out = await provider.chat([{"role": "user", "content": "Hi"}])
        latency_ms = (time.perf_counter() - t0) * 1000
        if out and out.strip().startswith("[LLM Error:"):
            return JSONResponse(status_code=503, content={"ok": False, "error": out.strip("[]")})
        return {"ok": True, "latency_ms": round(latency_ms, 1)}
    except Exception as e:
        return JSONResponse(status_code=503, content={"ok": False, "error": str(e)})


# ─────────────────────────────────────────────────────────────────────────────
# TTS
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/settings/tts/voices")
async def get_tts_voices(language: str = "zh-CN"):
    """Return a filtered list of Edge TTS voices for the given language."""
    try:
        import edge_tts
        voices_raw = await edge_tts.list_voices()
        voices = [
            {"value": v["ShortName"], "label": f"{v['ShortName']} ({v.get('Gender', '')})"}
            for v in voices_raw
            if v.get("Locale", "").startswith(language.split("-")[0])
        ]
        return {"voices": voices}
    except Exception as e:
        logger.warning(f"[settings_ext] tts voices error: {e}")
        return {"voices": []}


_KOKORO_VOICE_GROUPS = {
    "Chinese Female": ["zf_xiaobei", "zf_xiaoni", "zf_xiaoxiao", "zf_xiaoyi"],
    "Chinese Male":   ["zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang"],
    "Japanese Female":["jf_alpha", "jf_gongitsune", "jf_nezumi", "jf_tebukuro"],
    "Japanese Male":  ["jm_kumo"],
    "American Female":["af_alloy","af_aoede","af_bella","af_heart","af_jessica","af_kore","af_nicole","af_nova","af_river","af_sarah","af_sky"],
    "American Male":  ["am_adam","am_echo","am_eric","am_fenrir","am_liam","am_michael","am_onyx","am_puck","am_santa"],
    "British Female": ["bf_alice","bf_emma","bf_isabella","bf_lily"],
    "British Male":   ["bm_daniel","bm_fable","bm_george","bm_lewis"],
    "Other":          ["ff_siwis","ef_dora","em_alex","em_santa","hf_alpha","hf_beta","hm_omega","hm_psi","if_sara","im_nicola","pf_dora","pm_alex","pm_santa"],
}

_KOKORO_VOICES_CANDIDATES = ["voices-v1.0.bin", "voices-v0_19.bin"]


def _get_kokoro_voice_groups() -> dict:
    """Try to load actual voice keys from the voices.bin file; fall back to hardcoded list."""
    root = get_project_root()
    search_dirs = [os.path.join(root, "models"), root]
    for d in search_dirs:
        for fname in _KOKORO_VOICES_CANDIDATES:
            p = os.path.join(d, fname)
            if not os.path.isfile(p):
                continue
            try:
                import numpy as np
                data = np.load(p, allow_pickle=True)
                keys = list(data.keys())
                if keys:
                    # Build groups from actual keys using prefix matching
                    groups: dict = {}
                    for group_name, prefixes_samples in [
                        ("Chinese Female",  ["zf_"]),
                        ("Chinese Male",    ["zm_"]),
                        ("Japanese Female", ["jf_"]),
                        ("Japanese Male",   ["jm_"]),
                        ("American Female", ["af_"]),
                        ("American Male",   ["am_"]),
                        ("British Female",  ["bf_"]),
                        ("British Male",    ["bm_"]),
                    ]:
                        matched = [k for k in keys if any(k.startswith(px) for px in prefixes_samples)]
                        if matched:
                            groups[group_name] = sorted(matched)
                    others = [k for k in keys if not any(
                        k.startswith(px)
                        for px in ["zf_","zm_","jf_","jm_","af_","am_","bf_","bm_"]
                    )]
                    if others:
                        groups["Other"] = sorted(others)
                    return groups
            except Exception:
                pass
    return _KOKORO_VOICE_GROUPS


@router.get("/settings/tts/kokoro/voices")
async def get_kokoro_voices():
    """Return grouped Kokoro voice list; reads actual keys from voices.bin if available."""
    groups = _get_kokoro_voice_groups()
    all_voices = [v for vlist in groups.values() for v in vlist]
    return {"voices": all_voices, "groups": groups}


class TTSSaveBody(BaseModel):
    engine: str = "edge_tts"
    # Edge TTS fields
    voice: str = "zh-CN-XiaoxiaoNeural"
    rate_pct: int = 0   # -50 to +100 (percent offset)
    language: str = "zh-CN"
    # GPT-SoVITS fields
    gptsovits_host: str = "127.0.0.1"
    gptsovits_port: int = 9880
    gptsovits_dir: str = ""
    gptsovits_text_lang: str = "zh"
    gptsovits_prompt_lang: str = "zh"
    gptsovits_half: bool = False
    gptsovits_stream: Literal[0, 2, 3] = 2
    gptsovits_speed: float = 1.0
    gptsovits_temperature: float = 1.0
    gptsovits_top_p: float = 1.0
    gptsovits_top_k: int = 15
    gptsovits_repetition_penalty: float = 1.35
    # GPT-SoVITS default reference audio (global fallback for profiles without per-profile config)
    gptsovits_ref_audio_path: str = ""
    gptsovits_prompt_text: str = ""
    # Qwen3-TTS default (female Vivian when no profile override)
    qwen3_mode: str = "custom_voice"
    qwen3_model_id: str = ""
    qwen3_device: str = "cuda:0"
    qwen3_dtype: str = "bfloat16"
    qwen3_language: str = "Chinese"
    qwen3_speaker: str = "Vivian"
    qwen3_instruct: str = ""
    qwen3_voice_description: str = ""
    qwen3_ref_audio_path: str = ""
    qwen3_ref_text: str = ""
    qwen3_temperature: float = 0.9
    qwen3_top_p: float = 1.0
    qwen3_top_k: int = 50
    qwen3_repetition_penalty: float = 1.05
    qwen3_attn_implementation: str = "eager"
    qwen3_use_torch_compile: bool = False
    qwen3_use_sentence_chunking: bool = False
    qwen3_sentence_max_chars: int = 0
    # KokoroTTS fields
    kokoro_voice: str = ""
    kokoro_lang: str = "zh"
    kokoro_speed: float = 1.0
    kokoro_auto_detect_lang: bool = True


@router.get("/settings/tts/config")
async def get_tts_config(request: Request):
    """Return the current TTS engine + full config for the settings UI."""
    config = request.app.state.config
    return {
        "engine": config.default_tts,
        "edge_tts": config.tts_config.get("edge_tts", {}),
        "gpt_sovits": config.tts_config.get("gpt_sovits", {}),
        "qwen3_tts": config.tts_config.get("qwen3_tts", {}),
        "kokoro": config.tts_config.get("kokoro", {}),
    }


class GptSovitsDirBody(BaseModel):
    dir: str = ""


class SttEnabledBody(BaseModel):
    enabled: bool = True


@router.post("/settings/stt/enabled")
async def save_stt_enabled(request: Request, body: SttEnabledBody):
    """持久化 ``stt.enabled`` 到 app.yaml 并热更新内存中的 config（设置页「服务端语音识别」开关）。"""
    config = request.app.state.config
    y, data = _load_yaml()
    if "stt" not in data or not isinstance(data.get("stt"), dict):
        data["stt"] = {}
    data["stt"]["enabled"] = bool(body.enabled)
    _save_yaml(y, data)
    if not isinstance(config.stt, dict):
        config.stt = {}
    config.stt["enabled"] = bool(body.enabled)
    return {"ok": True}


@router.post("/settings/tts/gpt-sovits-dir")
async def save_gpt_sovits_dir_only(request: Request, body: GptSovitsDirBody):
    """仅更新 ``tts.gpt_sovits.dir``（入门页 / 启动器保存安装路径，无需提交整份 TTS 表单）。"""
    config = request.app.state.config
    path = (body.dir or "").strip()
    y, data = _load_yaml()
    if "tts" not in data or not isinstance(data.get("tts"), dict):
        data["tts"] = {}
    if "gpt_sovits" not in data["tts"] or not isinstance(data["tts"].get("gpt_sovits"), dict):
        data["tts"]["gpt_sovits"] = {}
    data["tts"]["gpt_sovits"]["dir"] = path
    _save_yaml(y, data)
    if "gpt_sovits" not in config.tts_config or not isinstance(config.tts_config.get("gpt_sovits"), dict):
        config.tts_config["gpt_sovits"] = {}
    config.tts_config["gpt_sovits"]["dir"] = path
    return {"ok": True}


@router.post("/settings/tts/save")
async def save_tts_config(request: Request, body: TTSSaveBody):
    config = request.app.state.config
    rate_str = f"{'+' if body.rate_pct >= 0 else ''}{body.rate_pct}%"

    y, data = _load_yaml()
    if "tts" not in data:
        data["tts"] = {}

    # ── Edge TTS ──────────────────────────────────────────────────────────────
    if "edge_tts" not in data["tts"]:
        data["tts"]["edge_tts"] = {}
    data["tts"]["edge_tts"]["voice"] = body.voice
    data["tts"]["edge_tts"]["rate"] = rate_str

    # ── GPT-SoVITS ────────────────────────────────────────────────────────────
    if "gpt_sovits" not in data["tts"]:
        data["tts"]["gpt_sovits"] = {}
    gs = data["tts"]["gpt_sovits"]
    gs["host"] = body.gptsovits_host
    gs["port"] = body.gptsovits_port
    gs["dir"] = body.gptsovits_dir
    gs["text_lang"] = body.gptsovits_text_lang
    gs["prompt_lang"] = body.gptsovits_prompt_lang
    gs["half_precision"] = body.gptsovits_half
    gs["streaming_mode"] = body.gptsovits_stream
    gs["speed_factor"] = body.gptsovits_speed
    gs["temperature"] = body.gptsovits_temperature
    gs["top_p"] = body.gptsovits_top_p
    gs["top_k"] = body.gptsovits_top_k
    gs["repetition_penalty"] = body.gptsovits_repetition_penalty
    gs["ref_audio_path"] = body.gptsovits_ref_audio_path
    gs["prompt_text"] = body.gptsovits_prompt_text

    # ── Qwen3-TTS ─────────────────────────────────────────────────────────────
    if "qwen3_tts" not in data["tts"]:
        data["tts"]["qwen3_tts"] = {}
    q3 = data["tts"]["qwen3_tts"]
    q3["mode"] = getattr(body, "qwen3_mode", "custom_voice")
    q3["model_id"] = getattr(body, "qwen3_model_id", "")
    q3["device"] = getattr(body, "qwen3_device", "cuda:0")
    q3["dtype"] = getattr(body, "qwen3_dtype", "bfloat16")
    q3["language"] = getattr(body, "qwen3_language", "Chinese")
    q3["speaker"] = getattr(body, "qwen3_speaker", "Vivian")
    q3["instruct"] = getattr(body, "qwen3_instruct", "")
    q3["voice_description"] = getattr(body, "qwen3_voice_description", "")
    q3["ref_audio_path"] = getattr(body, "qwen3_ref_audio_path", "")
    q3["ref_text"] = getattr(body, "qwen3_ref_text", "")
    q3["temperature"] = getattr(body, "qwen3_temperature", 0.9)
    q3["top_p"] = getattr(body, "qwen3_top_p", 1.0)
    q3["top_k"] = getattr(body, "qwen3_top_k", 50)
    q3["repetition_penalty"] = getattr(body, "qwen3_repetition_penalty", 1.05)
    q3["attn_implementation"] = getattr(body, "qwen3_attn_implementation", "eager")
    q3["use_torch_compile"] = getattr(body, "qwen3_use_torch_compile", False)
    q3["use_sentence_chunking"] = getattr(body, "qwen3_use_sentence_chunking", False)
    q3["sentence_max_chars"] = int(getattr(body, "qwen3_sentence_max_chars", 0) or 0)

    # Hot-reload in memory
    if "edge_tts" not in config.tts_config:
        config.tts_config["edge_tts"] = {}
    config.tts_config["edge_tts"]["voice"] = body.voice
    config.tts_config["edge_tts"]["rate"] = rate_str

    config.tts_config["gpt_sovits"] = {
        "host": body.gptsovits_host,
        "port": body.gptsovits_port,
        "dir": body.gptsovits_dir,
        "text_lang": body.gptsovits_text_lang,
        "prompt_lang": body.gptsovits_prompt_lang,
        "half_precision": body.gptsovits_half,
        "streaming_mode": body.gptsovits_stream,
        "speed_factor": body.gptsovits_speed,
        "temperature": body.gptsovits_temperature,
        "top_p": body.gptsovits_top_p,
        "top_k": body.gptsovits_top_k,
        "repetition_penalty": body.gptsovits_repetition_penalty,
        "ref_audio_path": body.gptsovits_ref_audio_path,
        "prompt_text": body.gptsovits_prompt_text,
    }
    config.tts_config["qwen3_tts"] = dict(q3)

    # ── KokoroTTS ─────────────────────────────────────────────────────────────
    if "kokoro" not in data["tts"]:
        data["tts"]["kokoro"] = {}
    kok = data["tts"]["kokoro"]
    kok["voice"] = body.kokoro_voice
    kok["lang"] = body.kokoro_lang
    kok["speed"] = body.kokoro_speed
    kok["auto_detect_lang"] = body.kokoro_auto_detect_lang
    config.tts_config["kokoro"] = dict(kok)

    data["default_tts"] = body.engine
    _save_yaml(y, data)

    config.default_tts = body.engine

    return {"ok": True}


def _tts_test_cfg_from_saved(config: Any) -> Tuple[str, Dict[str, Any]]:
    """已写入 config 的引擎与参数 → get_tts_provider 用 dict。"""
    tts_type = config.default_tts or "edge_tts"
    tts_cfg: Dict[str, Any] = {"type": tts_type}
    if tts_type == "edge_tts":
        tts_cfg["voice"] = config.get_tts_voice()
        tts_cfg["rate"] = config.tts_config.get("edge_tts", {}).get("rate", "+0%")
    elif tts_type == "gpt_sovits":
        tts_cfg.update(config.tts_config.get("gpt_sovits", {}))
        tts_cfg["type"] = "gpt_sovits"
    elif tts_type == "kokoro":
        tts_cfg.update(config.tts_config.get("kokoro", {}))
        tts_cfg["type"] = "kokoro"
    elif tts_type == "qwen3_tts":
        tts_cfg.update(config.tts_config.get("qwen3_tts", {}))
        tts_cfg["type"] = "qwen3_tts"
    return tts_type, tts_cfg


def _tts_test_cfg_from_form(body: TTSSaveBody) -> Tuple[str, Dict[str, Any]]:
    """设置页当前表单（未保存也可）→ 与 save 逻辑一致的内存 dict。"""
    tts_type = (body.engine or "edge_tts").strip() or "edge_tts"
    rate_str = f"{'+' if body.rate_pct >= 0 else ''}{body.rate_pct}%"
    tts_cfg: Dict[str, Any] = {"type": tts_type}
    if tts_type == "edge_tts":
        tts_cfg["voice"] = body.voice
        tts_cfg["rate"] = rate_str
    elif tts_type == "gpt_sovits":
        tts_cfg.update(
            {
                "type": "gpt_sovits",
                "host": body.gptsovits_host,
                "port": body.gptsovits_port,
                "dir": body.gptsovits_dir,
                "text_lang": body.gptsovits_text_lang,
                "prompt_lang": body.gptsovits_prompt_lang,
                "speed_factor": body.gptsovits_speed,
                "temperature": body.gptsovits_temperature,
                "top_p": body.gptsovits_top_p,
                "top_k": body.gptsovits_top_k,
                "repetition_penalty": body.gptsovits_repetition_penalty,
                "ref_audio_path": body.gptsovits_ref_audio_path,
                "prompt_text": body.gptsovits_prompt_text,
            }
        )
    elif tts_type == "kokoro":
        tts_cfg.update(
            {
                "type": "kokoro",
                "voice": body.kokoro_voice or "",
                "lang": body.kokoro_lang or "zh",
                "speed": float(body.kokoro_speed or 1.0),
                "auto_detect_lang": bool(body.kokoro_auto_detect_lang),
            }
        )
    elif tts_type == "qwen3_tts":
        tts_cfg.update(
            {
                "type": "qwen3_tts",
                "mode": body.qwen3_mode or "custom_voice",
                "model_id": body.qwen3_model_id or "",
                "device": body.qwen3_device or "cuda:0",
                "dtype": body.qwen3_dtype or "bfloat16",
                "attn_implementation": body.qwen3_attn_implementation or "eager",
                "language": body.qwen3_language or "Chinese",
                "speaker": body.qwen3_speaker or "Vivian",
                "instruct": body.qwen3_instruct or "",
                "voice_description": body.qwen3_voice_description or "",
                "ref_audio_path": body.qwen3_ref_audio_path or "",
                "ref_text": body.qwen3_ref_text or "",
                "temperature": float(body.qwen3_temperature or 0.9),
                "top_p": float(body.qwen3_top_p or 1.0),
                "top_k": int(body.qwen3_top_k or 50),
                "repetition_penalty": float(body.qwen3_repetition_penalty or 1.05),
                "use_torch_compile": bool(body.qwen3_use_torch_compile),
                "use_sentence_chunking": bool(body.qwen3_use_sentence_chunking),
                "sentence_max_chars": int(body.qwen3_sentence_max_chars or 0),
            }
        )
    return tts_type, tts_cfg


@router.post("/settings/tts/test")
async def test_tts_config(request: Request):
    """合成试听音频。请求体可选：与 ``POST /settings/tts/save`` 相同 JSON，用于「未等自动保存就试听」。"""
    import base64

    form_body: Optional[TTSSaveBody] = None
    try:
        ct = (request.headers.get("content-type") or "").lower()
        if "application/json" in ct:
            raw = await request.body()
            if raw and raw.strip():
                form_body = TTSSaveBody.model_validate_json(raw)
    except Exception:
        form_body = None

    config = request.app.state.config
    if form_body is not None:
        tts_type, tts_cfg = _tts_test_cfg_from_form(form_body)
    else:
        tts_type, tts_cfg = _tts_test_cfg_from_saved(config)

    if not tts_type or tts_type == "none":
        return {"ok": False, "error": "TTS is disabled"}
    import httpx
    from src.tts.local_service import ensure_local, VoiceStartupError
    try:
        from src.tts.registry import get_tts_provider

        if tts_type not in ("edge_tts", "gpt_sovits", "kokoro", "qwen3_tts"):
            return {"ok": False, "error": f"Unknown TTS type: {tts_type}"}

        if tts_cfg.get("ref_audio_path"):
            from src.api.ws_tts import _resolve_ref_audio_path
            tts_cfg["ref_audio_path"] = _resolve_ref_audio_path(tts_cfg["ref_audio_path"])
        if tts_type == "gpt_sovits":
            await ensure_local(request, tts_cfg)
        provider = get_tts_provider(tts_cfg)

        # Pick test text that matches the voice language to avoid synthesis failure
        _lang = None
        if tts_type == "edge_tts":
            _voice = tts_cfg.get("voice", "")
            _lang = _voice.split("-")[0].lower() if _voice else "zh"
        elif tts_type == "kokoro":
            _lang = tts_cfg.get("lang", "zh")
        elif tts_type == "qwen3_tts":
            qwl = (tts_cfg.get("language") or "").strip().lower()
            if "japan" in qwl or qwl.startswith("ja"):
                _lang = "ja"
            elif "english" in qwl or qwl in ("en", "en-us", "en-gb"):
                _lang = "en"
            else:
                _lang = "zh"
        if _lang and _lang.startswith("ja"):
            test_text = "こんにちは、音声テストです。"
        elif _lang and not _lang.startswith("zh"):
            test_text = "Hello, this is a voice test."
        else:
            test_text = "你好，这是一条语音测试。"

        audio_bytes = await provider.synthesize(test_text)
        if not audio_bytes:
            if tts_type == "kokoro":
                raise RuntimeError(
                    "Kokoro 试听无音频：请确认模型在 models 目录且已选 Kokoro 引擎；"
                    "中文需 misaki[zh]（打包安装后建议重启）；仍失败请查看服务端日志 [KokoroTTS]。"
                )
            raise RuntimeError("empty audio returned from provider")
        audio_b64 = base64.b64encode(audio_bytes).decode()
        mime = "audio/mpeg" if tts_type == "edge_tts" else "audio/wav"
        return {"ok": True, "audio": audio_b64, "mime": mime}
    except VoiceStartupError as exc:
        return {"ok": False, "code": exc.code, "error": "Local speech startup failed"}
    except (httpx.ConnectError, httpx.ConnectTimeout):
        if tts_type == "gpt_sovits":
            return {"ok": False, "code": "voice_unreachable", "error": "GPT-SoVITS unreachable"}
        return {"ok": False, "error": "Speech service unreachable"}
    except Exception as e:
        logger.warning(f"[tts/test] {e}")
        return {"ok": False, "error": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
# Profiles
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/profiles")
async def list_profiles(request: Request):
    from src.config.profile_loader import ProfileLoader
    for card_path in Path(_PROFILES_DIR).glob("*.json"):
        _validate_profile_id(card_path.stem)
    loader = ProfileLoader()
    profiles = loader.list_profiles()
    sm = request.app.state.session_manager
    ordered_ids = sm._profile_order  # full order including unloaded profiles
    id_to_idx = {pid: i for i, pid in enumerate(ordered_ids)}
    profiles.sort(key=lambda p: (id_to_idx.get(p["profile_id"], 999), p.get("display_name", "")))
    return {"profiles": profiles}


def _normalize_profile_ids(raw: Any) -> List[str]:
    """从请求体中解析出非空字符串 id 列表，避免 null/类型不一致导致 422。"""
    if not raw or not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if x is not None and str(x).strip()]


@router.put("/profiles/order")
async def set_profile_order(request: Request):
    """Set the display order of profiles (settings list and main UI session list).
    必须定义在 PUT /profiles/{{profile_id}} 之前，否则 'order' 会被当作 profile_id 匹配到更新人格接口导致 422。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw = body.get("profile_ids") if isinstance(body, dict) else None
    ids = _normalize_profile_ids(raw)
    for profile_id in ids:
        _validate_profile_id(profile_id)
    sm = request.app.state.session_manager
    sm.set_profile_order(ids)
    return {"ok": True}


class ProfileUpdateBody(BaseModel):
    display_name: str
    base_prompt: str = ""
    style_constraint: str = ""
    chaos_enabled: bool = False
    avatar: str = ""
    # Per-profile GPT-SoVITS overrides (None = don't modify; "" = clear/use global default)
    tts_engine: Optional[Literal["", "edge_tts", "gpt_sovits", "qwen3_tts", "kokoro"]] = None
    gpt_sovits_ref_audio_path: Optional[str] = None
    gpt_sovits_ref_text: Optional[str] = None
    # Per-profile Qwen3-TTS overrides
    qwen3_tts_ref_audio_path: Optional[str] = None
    qwen3_tts_ref_text: Optional[str] = None
    qwen3_tts_instruct: Optional[str] = None
    qwen3_tts_voice_description: Optional[str] = None
    qwen3_tts_speaker: Optional[str] = None
    # Per-profile KokoroTTS overrides
    kokoro_voice: Optional[str] = None
    kokoro_lang: Optional[str] = None   # empty string = inherit global
    # Prompt overrides (None = don't touch; {} = clear override; non-empty = set)
    emotion_prompts: Optional[dict] = None         # → emotion_config.emotion_prompts
    emotion_zh_descriptions: Optional[dict] = None # → emotion_config.emotion_zh_descriptions
    energy_prompts: Optional[dict] = None          # → emotion_config.energy_prompts
    affinity_prompts: Optional[dict] = None        # → emotion_config.affinity_prompts
    # World book: file ref in lorebooks/ (None = don't touch; "" = clear ref)
    lorebook_ref: Optional[str] = None
    # Legacy inline (None = don't touch; [] = clear)
    lorebook: Optional[List[Any]] = None
    lorebook_settings: Optional[Dict[str, Any]] = None  # e.g. {"scan_turns": 10}
    # Per-profile protagonist (user) override
    user_persona: Optional[Dict[str, Any]] = None
    # De-assistant mode: prepend self-identity declaration to persona prompt
    anti_assistant_mode: Optional[bool] = None


@router.post("/profiles/create")
async def create_profile(request: Request, body: ProfileUpdateBody):
    import re
    import uuid
    slug = re.sub(r"[^a-z0-9_]", "_", body.display_name.lower())[:32].strip("_")
    # 若 slug 不含任何字母或数字（如纯中文名），退回到 UUID
    profile_id = slug if slug and not PureWindowsPath(slug).is_reserved() else f"profile_{uuid.uuid4().hex[:8]}"
    _validate_profile_id(profile_id)
    if any(os.path.lexists(os.path.join(_PROFILES_DIR, profile_id + suffix)) for suffix in ("", ".json")):
        profile_id = f"{profile_id}_{uuid.uuid4().hex[:6]}"
        _validate_profile_id(profile_id)

    card = {
        "profile_id": profile_id,
        "display_name": body.display_name,
        "base_prompt": body.base_prompt,
        "style_constraint": body.style_constraint,
        "chaos_config": {"enabled": body.chaos_enabled, "threshold_high": 0.82, "threshold_low": 0.9},
        "emotion_config": {},
        "memory_config": {"enabled": False},
        "load_into_chat": True,
    }
    from src.api.new_profile import create_card
    create_card(_PROFILES_DIR, profile_id, card)

    # Register as session (1:1 binding)
    sm = request.app.state.session_manager
    session = sm.add_session(profile_id, body.display_name)
    _ensure_bg_loops(request.app, session)
    from src.memory.v3.revisit import schedule_anchor
    schedule_anchor(request.app, session)

    return {"ok": True, "profile_id": profile_id}


@router.post("/profiles/{profile_id}/load")
async def load_existing_profile(profile_id: str, request: Request):
    """Hot-register an existing profile JSON as a live session without restarting.
    Used by the test driver to register dynamically created test profiles.
    """
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found on disk")
    sm = request.app.state.session_manager
    if profile_id in sm._sessions:
        return {"ok": True, "profile_id": profile_id, "already_loaded": True}
    with open(path, encoding="utf-8") as f:
        card = json.load(f)
    display_name = card.get("display_name", profile_id)
    session = sm.add_session(profile_id, display_name)
    _ensure_bg_loops(request.app, session)
    return {"ok": True, "profile_id": profile_id}


@router.put("/profiles/{profile_id}")
async def update_profile(profile_id: str, body: ProfileUpdateBody, request: Request = None):
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")

    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)

    first_body = not card.get("base_prompt") and bool(body.base_prompt)
    card["display_name"] = body.display_name
    card["base_prompt"] = body.base_prompt
    card["style_constraint"] = body.style_constraint
    if "chaos_enabled" in body.model_fields_set:
        card.setdefault("chaos_config", {})["enabled"] = body.chaos_enabled
    if "avatar" in body.model_fields_set and body.avatar is not None:
        card["avatar"] = body.avatar
    # Per-profile GPT-SoVITS overrides: None = don't touch; "" = clear; non-empty = set
    if body.tts_engine is not None:
        if body.tts_engine:
            card["tts_engine"] = body.tts_engine
        else:
            card.pop("tts_engine", None)
    if body.gpt_sovits_ref_audio_path is not None:
        if body.gpt_sovits_ref_audio_path:
            card["gpt_sovits_ref_audio_path"] = body.gpt_sovits_ref_audio_path
        else:
            card.pop("gpt_sovits_ref_audio_path", None)
    if body.gpt_sovits_ref_text is not None:
        if body.gpt_sovits_ref_text:
            card["gpt_sovits_ref_text"] = body.gpt_sovits_ref_text
        else:
            card.pop("gpt_sovits_ref_text", None)

    for key, attr in [
        ("qwen3_tts_ref_audio_path", "qwen3_tts_ref_audio_path"),
        ("qwen3_tts_ref_text", "qwen3_tts_ref_text"),
        ("qwen3_tts_instruct", "qwen3_tts_instruct"),
        ("qwen3_tts_voice_description", "qwen3_tts_voice_description"),
        ("qwen3_tts_speaker", "qwen3_tts_speaker"),
        ("kokoro_voice", "kokoro_voice"),
        ("kokoro_lang", "kokoro_lang"),
    ]:
        val = getattr(body, attr, None)
        if val is not None:
            if val:
                card[key] = val
            else:
                card.pop(key, None)

    # Prompt content overrides — all live inside emotion_config
    for attr, ec_key in [
        ("emotion_prompts",         "emotion_prompts"),
        ("emotion_zh_descriptions", "emotion_zh_descriptions"),
        ("energy_prompts",          "energy_prompts"),
        ("affinity_prompts",        "affinity_prompts"),
    ]:
        val = getattr(body, attr, None)
        if val is not None:
            card.setdefault("emotion_config", {})
            if val:
                card["emotion_config"][ec_key] = val
            else:
                card["emotion_config"].pop(ec_key, None)
    # Migrate legacy top-level affinity_prompts into emotion_config
    if "affinity_prompts" in card and body.affinity_prompts is not None:
        card.pop("affinity_prompts", None)

    if body.lorebook_ref is not None:
        ref = (body.lorebook_ref or "").strip()
        if ref:
            card["lorebook_ref"] = ref
        else:
            card.pop("lorebook_ref", None)

    if body.lorebook_settings is not None and isinstance(body.lorebook_settings, dict):
        card.setdefault("lorebook_settings", {})
        if "scan_turns" in body.lorebook_settings:
            try:
                n = int(body.lorebook_settings["scan_turns"])
                card["lorebook_settings"]["scan_turns"] = max(1, min(50, n))
            except (TypeError, ValueError):
                pass
        if "default_entry_mode" in body.lorebook_settings:
            de = body.lorebook_settings.get("default_entry_mode")
            if de in ("keyword", "constant"):
                card["lorebook_settings"]["default_entry_mode"] = de
    if card.get("lorebook_settings") and isinstance(card["lorebook_settings"], dict):
        st = card["lorebook_settings"]
        if st.get("default_entry_mode") not in ("keyword", "constant"):
            st["default_entry_mode"] = "keyword"

    if body.lorebook is not None:
        if body.lorebook:
            lb_defaults = card.get("lorebook_settings") if isinstance(card.get("lorebook_settings"), dict) else {}
            cleaned = []
            for item in body.lorebook:
                ne = normalize_lorebook_entry_for_storage(item, lb_defaults)
                if ne:
                    cleaned.append(ne)
            if cleaned:
                card["lorebook"] = cleaned
            else:
                card.pop("lorebook", None)
        else:
            card.pop("lorebook", None)

    if body.user_persona is not None:
        up = {k: (v or "").strip() for k, v in body.user_persona.items()
              if k in ("name", "introduction")}
        if any(up.values()):
            card["user_persona"] = up
        else:
            card.pop("user_persona", None)

    if body.anti_assistant_mode is not None:
        if body.anti_assistant_mode:
            card["anti_assistant_mode"] = True
        else:
            card.pop("anti_assistant_mode", None)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)
    if first_body and request:
        from src.memory.v3.revisit import schedule_anchor
        schedule_anchor(request.app, request.app.state.session_manager.get_by_id(profile_id))
    return {"ok": True}


class LoadIntoChatBody(BaseModel):
    load_into_chat: bool


@router.put("/profiles/{profile_id}/load_into_chat")
async def set_profile_load_into_chat(profile_id: str, body: LoadIntoChatBody, request: Request):
    """Set whether this profile is loaded in the sidebar (勾选「加载到聊天」). Takes effect immediately."""
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    card["load_into_chat"] = body.load_into_chat
    with open(path, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)

    sm = request.app.state.session_manager
    if body.load_into_chat:
        session = sm.load_session(profile_id)
        if session:
            _ensure_bg_loops(request.app, session)
    else:
        sm.unload_session(profile_id)

    return {"ok": True}


_PROJECT_ROOT = get_project_root()  # 与 Kokoro 等共用项目根（打包时依赖 SHIKIGAMI_APP_ROOT）

# ── Voice Design 参数提示词（拼接到声音描述后送给模型）────────────────────────
_SPEED_HINTS: dict = {"slow": "用较慢的语速说。", "fast": "用较快的语速说。", "normal": ""}
_PITCH_HINTS: dict = {"high": "音调偏高。", "low": "音调偏低。", "normal": ""}
_EMOTION_HINTS: dict = {
    "strong": "情绪表现强烈、饱满。",
    "medium": "情绪表达适中。",
    "subtle": "情绪含蓄、若有若无。",
    "normal": "",
}


class GenerateVoiceBody(BaseModel):
    voice_description: str = ""
    text: str = "你好，我是你的专属助手，很高兴认识你。"
    language: str = "Auto"
    speed: str = "normal"
    pitch: str = "normal"
    emotion_strength: str = "normal"


class SaveGeneratedVoiceBody(BaseModel):
    targets: List[str] = ["gpt_sovits", "qwen3_tts"]
    filename: str = ""
    # Optional reference text used to generate this voice; when provided,
    # it will be saved into the per-profile ref_text fields together with audio.
    ref_text: Optional[str] = None


def _generate_voice_design_sync(
    voice_description: str,
    text: str,
    language: str,
    speed: str,
    pitch: str,
    emotion_strength: str,
    model_id: str,
    device: str,
    dtype_name: str,
    attn: str,
) -> bytes:
    """独立调用 VoiceDesign 合成，不触碰主 TTS 单例，避免驱逐已预热的 CustomVoice 模型。"""
    instruct = (voice_description or "").strip() or "声音自然清晰，语气平和。"
    for hint in [_SPEED_HINTS.get(speed, ""), _PITCH_HINTS.get(pitch, ""),
                 _EMOTION_HINTS.get(emotion_strength, "")]:
        if hint:
            instruct = f"{instruct} {hint}".strip()

    try:
        import io
        import torch
        import soundfile as sf
        from qwen_tts import Qwen3TTSModel
        from src.tts.qwen3_tts_provider import _resolve_model_path, _safe_device

        device = _safe_device(device)
        dtype = torch.bfloat16
        if dtype_name and "float32" in dtype_name.lower():
            dtype = torch.float32
        elif dtype_name and "float16" in dtype_name.lower():
            dtype = torch.float16
        if device == "cpu" and dtype == torch.bfloat16:
            dtype = torch.float32

        attn_impl = "flash_attention_2" if attn == "flash_attention_2" else "eager"
        load_path = _resolve_model_path(model_id)
        # CPU: don't pass device_map to avoid requiring accelerate (transformers ≥4.38
        # raises ImportError for any device_map value when accelerate is absent).
        fp_kwargs: dict = {"dtype": dtype, "attn_implementation": attn_impl}
        if device != "cpu":
            fp_kwargs["device_map"] = {"": device}

        model = Qwen3TTSModel.from_pretrained(load_path, **fp_kwargs)
        wavs, sr = model.generate_voice_design(
            text=(text or "").strip() or "你好，我是你的专属助手，很高兴认识你。",
            language=language or "Auto",
            instruct=instruct,
        )
        buf = io.BytesIO()
        sf.write(buf, wavs[0], sr, format="WAV")
        return buf.getvalue()
    except ImportError as e:
        logger.warning("[generate-voice] 缺少依赖: %s", e)
        return b""
    except Exception as e:
        logger.exception("[generate-voice] 合成失败: %s", e)
        raise


@router.post("/profiles/{profile_id}/generate-voice")
async def generate_profile_voice(profile_id: str, body: GenerateVoiceBody, request: Request):
    """用 Qwen3-TTS VoiceDesign 按描述生成参考音色 WAV，自动保存预览并返回音频字节。"""
    from fastapi.responses import Response as _Resp
    cfg = request.app.state.config
    qcfg = cfg.tts_config.get("qwen3_tts") or {}
    voices_dir = os.path.join(_PROJECT_ROOT, "Voices")
    preview_path = _contained_path(voices_dir, f"{profile_id}_preview.wav")

    local_vd = os.path.join(_PROJECT_ROOT, "models", "Qwen-Qwen3-TTS-12Hz-1.7B-VoiceDesign")
    model_id = local_vd if os.path.isdir(local_vd) else "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
    device = qcfg.get("device", "cuda:0")
    dtype  = qcfg.get("dtype", "bfloat16")
    attn   = qcfg.get("attn_implementation", "eager")

    try:
        wav_bytes = await asyncio.to_thread(
            _generate_voice_design_sync,
            body.voice_description, body.text, body.language,
            body.speed, body.pitch, body.emotion_strength,
            model_id, device, dtype, attn,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    if not wav_bytes:
        raise HTTPException(status_code=500, detail="合成失败，请确认 Qwen3-TTS VoiceDesign 模型已安装")

    os.makedirs(voices_dir, exist_ok=True)
    with open(preview_path, "wb") as f:
        f.write(wav_bytes)

    return _Resp(content=wav_bytes, media_type="audio/wav")


@router.post("/profiles/{profile_id}/save-generated-voice")
async def save_generated_voice(profile_id: str, body: SaveGeneratedVoiceBody):
    """将预览 WAV 保存为永久参考音频，并更新 profile 的 ref_audio_path/ref_text 字段。"""
    final_name = (body.filename.strip() or f"{profile_id}_voice.wav")
    _validate_path_component(final_name)
    if not final_name.endswith(".wav"):
        final_name += ".wav"
    voices_dir = os.path.join(_PROJECT_ROOT, "Voices")
    preview_path = _contained_path(voices_dir, f"{profile_id}_preview.wav")
    final_path = _contained_path(voices_dir, final_name)
    if not os.path.isfile(preview_path):
        raise HTTPException(status_code=404, detail="未找到预览文件，请先生成音色")

    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    shutil.copy2(preview_path, final_path)
    rel_path = os.path.join("Voices", final_name)
    # Persist audio path for selected targets
    if "gpt_sovits" in body.targets:
        card["gpt_sovits_ref_audio_path"] = rel_path
    if "qwen3_tts" in body.targets:
        card["qwen3_tts_ref_audio_path"] = rel_path

    # Optionally persist the reference text alongside the audio so that
    # subsequent sessions and UIs can display/override it.
    ref_text = (body.ref_text or "").strip() if body.ref_text is not None else None
    if ref_text:
        if "gpt_sovits" in body.targets:
            card["gpt_sovits_ref_text"] = ref_text
        if "qwen3_tts" in body.targets:
            card["qwen3_tts_ref_text"] = ref_text
    with open(path, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)

    return {"ok": True, "saved_path": rel_path}


@router.post("/profiles/{profile_id}/avatar")
async def upload_avatar(profile_id: str, file: UploadFile = File(...)):
    """Save an uploaded image as this profile's avatar."""
    profile_path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(profile_path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")

    # Determine extension from upload filename (default to .png)
    ext = os.path.splitext(file.filename or "")[1].lower() or ".png"
    if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"):
        raise HTTPException(status_code=400, detail="Unsupported image format")

    os.makedirs(_STATIC_AVATARS_DIR, exist_ok=True)
    dest_filename = f"{profile_id}{ext}"
    dest_path = _contained_path(_STATIC_AVATARS_DIR, dest_filename)

    contents = await file.read()
    with open(dest_path, "wb") as f:
        f.write(contents)

    avatar_url = f"avatars/{dest_filename}"

    # Update the profile JSON
    with open(profile_path, "r", encoding="utf-8") as f:
        card = json.load(f)
    card["avatar"] = avatar_url
    with open(profile_path, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)

    return {"ok": True, "avatar": avatar_url}


@router.delete("/profiles/{profile_id}")
async def delete_profile(profile_id: str, request: Request):
    from src.core.session import expire_chat_context, retire_sessions
    from src.utils.debug_logger import withdraw_diagnostics

    _validate_profile_id(profile_id)
    path = Path(_PROFILES_DIR, f"{profile_id}.json")
    data_dir = Path(_PROFILES_DIR, profile_id)
    state = request.app.state
    if not hasattr(state, "deleting_profiles"):
        state.deleting_profiles = set()
    if profile_id in state.deleting_profiles:
        raise HTTPException(409, "Profile deletion in progress")
    if not path.is_file():
        raise HTTPException(404, f"Profile '{profile_id}' not found")
    card_stat = path.stat()

    sm = state.session_manager
    runtime = getattr(state, "agent_runtime", None)
    state.deleting_profiles.add(profile_id)
    try:
        # Fence even delayed generators and on-demand sessions before yielding.
        withdraw_diagnostics(profile_id)
        expire_chat_context(request.app, profile_id)
        groups = getattr(state, "group_manager", None)
        if groups is not None:
            groups.remove_profile(profile_id)
        original_sessions = retire_sessions(data_dir)
        if sm._current_id == profile_id:
            other = next((sid for sid in sm._sessions if sid != profile_id), None)
            if other:
                sm.switch(other)
            else:
                sm._current_id = None
                sm._save_meta()

        if runtime:
            await runtime.invalidate(profile_id)
        ase = getattr(state, "ase_engine", None)
        if ase and hasattr(ase, "stop_session"):
            await ase.stop_session(profile_id)

        # A card can be replaced outside this request while workers drain.
        _validate_profile_id(profile_id)
        if not path.is_file() or not os.path.samestat(card_stat, path.stat()):
            for session in original_sessions:
                session.shutdown()
            raise HTTPException(409, "Profile changed during deletion")

        # Close grants opened during the drain only after verifying the old card.
        # Never revoke by name in delayed cleanup after the name can be reused.
        withdraw_diagnostics(profile_id)
        if groups is not None:
            groups.remove_profile(profile_id)
        # Include any ephemeral handles acquired during the drain.
        for session in retire_sessions(data_dir):
            session.shutdown()
        sm.remove_session(profile_id)
        managers = getattr(state, "memory_managers", None)
        mgr = managers.pop(profile_id, None) if isinstance(managers, dict) else None
        if mgr and hasattr(mgr, "shutdown"):
            mgr.shutdown()
        if runtime:
            runtime.purge_profile(profile_id)

        if not data_dir.is_dir():
            path.unlink()
            return {"ok": True}
        try:
            shutil.rmtree(data_dir)
        except OSError:
            # Never let a replacement inherit old files. If Windows won't
            # detach the directory, keep the card reserved and fail closed.
            if any(data_dir.iterdir()):
                import uuid
                detached = data_dir.with_name(".retired-" + uuid.uuid4().hex)
                try:
                    data_dir.rename(detached)
                except OSError as exc:
                    raise HTTPException(409, "Profile files are busy. Retry deletion.") from exc
            else:
                detached = None
                empty_stat = data_dir.stat()
        else:
            path.unlink()
            return {"ok": True}
        path.unlink()
    finally:
        state.deleting_profiles.discard(profile_id)

    # Retries only recurse into the detached instance. An empty locked
    # directory may be reused; never recurse into its live name again.
    for delay in (0.5, 1, 2):
        await asyncio.sleep(delay)
        try:
            if detached is None:
                if path.exists() or not os.path.samestat(empty_stat, data_dir.stat()):
                    return {"ok": True}
                data_dir.rmdir()
            else:
                _contained_path(_PROFILES_DIR, detached.name)
                shutil.rmtree(detached)
            return {"ok": True}
        except FileNotFoundError:
            return {"ok": True}
        except OSError:
            continue
    logger.warning("[delete_profile] cleanup incomplete for %s", profile_id)
    return {"ok": True, "cleanup_failed": True, "remaining": [(detached or data_dir).name]}


# ── Profile Wizard (LLM-based profile generation) ────────────────────────────

_EXCLUDED_WIZARD_FIELDS = ("reflection_custom_prompt", "memory_extraction_prompt", "memory_day_summary_prompt", "code_expression_constraint")


class ProfileWizardBody(BaseModel):
    description: str
    preset_name: str = ""
    disable_emotion:    bool = False
    disable_affinity:   bool = False
    disable_reflection: bool = True


def _prepare_llm_json(response: str):
    """Turn a raw LLM reply into text that json.loads can parse.

    Returns a str to continue with json.loads, or a dict that is already an error
    response for the caller to return as-is.

    Empty replies and LLM-layer errors are reported explicitly; otherwise they surface
    as "Expecting value: line 1 column 1", which reads like a JSON format problem when
    the model actually produced nothing.
    """
    raw = (response or "").strip()
    if not raw:
        return {
            "ok": False,
            "error": "模型返回了空响应（可能被安全策略拦截、超时，或触发了内容过滤）。"
                     "可在设置里换一个用于生成的模型预设后重试。",
            "raw": "",
        }
    if raw.startswith("[LLM Error:"):
        return {"ok": False, "error": f"LLM 调用失败：{raw[:300]}", "raw": raw[:1200]}

    return _extract_json_text(raw)


def _extract_json_text(raw: str) -> str:
    """Pick the JSON object out of a reply that may wrap it in a code fence or prose.

    Candidates, in order: the whole reply as one fenced block; a fenced block with prose
    around it (matched up to the last closing fence, so fences inside JSON strings survive);
    the reply itself. Each candidate is tried whole, then from its first "{" with whatever
    follows the object ignored (trailing prose, a second fenced block). Raw newlines inside
    strings are accepted, so callers parse the result with strict=False. If nothing parses,
    the first candidate is returned so the caller reports the JSON error.
    """
    decoder = json.JSONDecoder(strict=False)
    candidates = []
    whole = re.match(r"^```(?:json)?[ \t]*\r?\n?([\s\S]*?)\r?\n?```$", raw)
    if whole:
        candidates.append(whole.group(1).strip())
    embedded = re.search(r"```(?:json)?[ \t]*\r?\n([\s\S]*)\r?\n[ \t]*```", raw)
    if embedded:
        candidates.append(embedded.group(1).strip())
    candidates.append(raw)
    for candidate in candidates:
        try:
            decoder.decode(candidate)
            return candidate
        except ValueError:
            pass
        start = candidate.find("{")
        if start < 0:
            continue
        try:
            _, end = decoder.raw_decode(candidate, start)
            return candidate[start:end]
        except ValueError:
            continue
    return candidates[0]


@router.post("/profiles/wizard")
async def wizard_generate_profile(body: ProfileWizardBody, request: Request):
    """Use the active LLM to generate a persona profile from a text description."""
    import re
    from src.llm.registry import get_provider, get_provider_for_role
    from src.config.prompt_loader import get_locale

    config = request.app.state.config
    if body.preset_name:
        preset = config.get_llm_preset(body.preset_name)
    else:
        preset = config.get_analysis_preset() or config.get_active_llm_preset()

    if not preset:
        raise HTTPException(status_code=503, detail="No LLM preset configured")

    provider = get_provider(preset)
    locale = get_locale()
    emotion_keys = emotion_keys_csv_for_wizard()

    _extra_zh = "描述角色自己的兴趣、思考和主动性。关系和称呼遵循用户提供的背景；背景未说明时从初识开始，不虚构共同经历。"
    _extra_en = "Give the character independent interests and initiative. Respect the stated relationship. Otherwise begin as strangers without invented shared experiences. "
    if locale == "zh":
        system_prompt = (
            f"你是一个 AI 伴侣应用的角色设计助手。\n"
            f"根据用户的描述，生成完整的人格档案，格式为 JSON 对象，包含以下所有字段。\n"
            f"只输出原始 JSON——不加 markdown 代码块，不加注释，不加额外字段。\n\n"
            f"字段说明：\n"
            f"  display_name（字符串）：简短的角色名\n"
            f"  base_prompt（字符串）：800-2000 字。丰富的身份描述，涵盖：核心身份/背景，表面行为（3-5 个特征），深层性格（亲密后才展现），"
            f"{_extra_zh}核心人格特质、记忆与互动风格、说话口吻、称呼和措辞偏好\n"
            f"  style_constraint（兼容字段）：返回空字符串，表达风格已写在 base_prompt 中。\n"
            f"  core_anchor（字符串）：3～6 条分号分隔的特质陈述（每条不超过 20 字）。"
            f"这些是角色**无论经历什么都不会改变**的本质特征，以简短口语化的行为倾向描述（如「遇强则强，绝不低头」），而非单个形容词。"
            f"缺点和矛盾性特质同样有资格。另起一段保留用户明确指定的长期回复规则及适用条件，例如字数、格式、避免重复。不要把语气偏好变成硬性规定。\n"
        )
    else:
        system_prompt = (
            f"You are a creative character design assistant for an AI companion app.\n"
            f"Based on the user's description, generate a COMPLETE persona profile as a JSON object with EXACTLY these fields.\n"
            f"Output ONLY the raw JSON object — no markdown fences, no explanation, no extra keys.\n\n"
            f"Fields:\n"
            f"  display_name (string): short character name\n"
            f"  base_prompt (string): 800-2000 chars. Rich identity block covering: core identity/background, "
            f"surface demeanor (3-5 behavioral traits), deep nature (what emerges with intimacy), "
            f"{_extra_en}core personality traits, tone, forms of address, phrasing, "
            f"memory & interaction style\n"
            f"  style_constraint (legacy): return an empty string. Include voice in base_prompt.\n"
            f"  core_anchor (string): 3-6 semicolon-separated trait statements (max ~20 chars each). "
            f"These are the character's IMMUTABLE traits that never change regardless of experience. "
            f"Use concrete behavioral statements (e.g. 'stands firm against pressure, never backs down'), not single adjectives. "
            f"Flaws and contradictions are welcome. In a separate paragraph preserve explicit standing limits on replies, including length, formatting and repetition, with their scope and exceptions. Do not harden preferences into rules.\n"
        )
    # emotion / energy section (already locale-aware)
    if not body.disable_emotion:
        if locale == "zh":
            system_prompt += (
                f"  emotion_prompts（对象）：键为情绪名，值为 3-4 条【行为指令】数组，"
                "告诉 AI 在该情绪下如何说话——涵盖：语气/语域、句子长短、用词倾向、节奏、多说/少说什么。"
                "禁止写场景描述或第三人称旁白。每条必须是可执行规则，例如：'语气变短促，多用反问句，减少解释性语句'。"
                f"必须包含以下所有键：{emotion_keys}\n"
                "  emotion_zh_descriptions（对象）：与 emotion_prompts 相同的键，"
                "值为 4-8 个汉字的角色视角情绪短语\n"
                "  energy_prompts（对象）：键固定为 '0','10','30','60','80'，每个值为 60-150 字的【行为指令】，"
                "规定该能量等级下的回复风格——回复长短、主动性（是否主动开启话题）、措辞的活力感、节奏。"
                "从枯竭(0)到满血(80)递进。禁止写场景描述。"
                "示例 '0'：'回复极短（1-2句），只被动回应，语速感迟缓，多用省略号。'\n"
            )
        else:
            system_prompt += (
                f"  emotion_prompts (object): keys are emotion names, values are arrays of 3-4 BEHAVIORAL DIRECTIVES "
                "telling the AI HOW to write/speak in this emotional state — covering: tone/register, sentence length, vocabulary, "
                "pacing, what to say more/less of. NO scene descriptions or third-person observations. "
                "Each bullet is an actionable rule, e.g. 'keep replies clipped, use rhetorical questions, drop explanations'. "
                f"Use ALL of these keys: {emotion_keys}\n"
                "  emotion_zh_descriptions (object): same keys as emotion_prompts, "
                "values are 4-8 Chinese characters describing the emotion in the character's voice\n"
                "  energy_prompts (object): keys '0','10','30','60','80', values are strings 60-150 chars each. "
                "Each value is a DIRECTIVE for reply style at that energy level — specify: reply length, "
                "initiative (start topics or only respond?), vocabulary energy, pacing. "
                "Scale from exhausted(0) to peak(80). NO scene descriptions. "
                "Example '0': 'keep replies to 1-2 sentences, only respond when spoken to, use ellipses to convey sluggishness.'\n"
            )

    if not body.disable_affinity:
        if locale == "zh":
            system_prompt += (
                "  affinity_prompts（对象）：键为 '-100','0','200','400','600','800','1000','1200'，"
                "值为 80-160 字的【行为指令】，精确规定角色在该关系阶段的行为方式。"
                "每条使用祈使句，明确说明：情感距离、是否允许身体接触/亲密、使用的词汇/语气、该阶段禁止的行为。"
                "示例（'0' 陌生人）：'保持礼貌的社交距离。回应简短客气，不主动透露私人信息。禁止身体接触（蹭、依偎）和亲密称呼。观察对方但不表现出明显依恋。' "
                "从敌意/冷漠（-100）→ 克制/有礼（0）→ 友好（200-400）→ 温暖/信任（600-800）→ 深度亲密（1000-1200）。"
                "这些指令被 AI 作为强制约束读取，因此要具体、规定性，而非描述性。\n"
            )
        else:
            system_prompt += (
                "  affinity_prompts (object): keys '-100','0','200','400','600','800','1000','1200', "
                "values are BEHAVIORAL DIRECTIVES (80-160 chars each) that PRESCRIBE exactly how the character must act at each relationship tier. "
                "Each entry should be written in imperative style, explicitly stating: what emotional distance to keep, whether physical contact/intimacy is allowed, "
                "what vocabulary/tone to use, and what behaviors are FORBIDDEN at this stage. "
                "Example for '0' (stranger): '保持礼貌的社交距离。回应简短客气，不主动透露私人信息。禁止身体接触（蹭、依偎）和亲密称呼。观察对方但不表现出明显依恋。' "
                "Progress from hostile/cold (-100) → reserved/polite (0) → friendly (200-400) → warm/trusting (600-800) → deeply intimate (1000-1200). "
                "These are read by the AI as hard behavioral constraints, so be specific and prescriptive, not descriptive.\n"
            )

    if not body.disable_reflection:
        from src.config.reflection_prompt import authoring
        system_prompt += authoring(getattr(request.app.state.config, "reflection", {}), locale)

    system_prompt += (
        "只写人格和表达方式。不要授予工具或屏幕权限、指定调用协议、预写已完成的行动、长期委托或用户记忆。\n"
        if locale == "zh" else
        "Write personality and voice only. Do not grant permissions, define tool protocols or invent completed actions, commitments or memories.\n"
    )
    user_msg = f"请为以下描述生成人格：{body.description}" if locale == "zh" else f"Create a persona for: {body.description}"
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_msg},
    ]

    from src.utils.debug_logger import log_secondary_llm_call, log_secondary_llm_response
    preset_name = preset.get("name", preset.get("model", "unknown"))
    model_name = preset.get("model", "unknown")
    log_secondary_llm_call(role="wizard", messages=messages, model=model_name, gen_kwargs={})

    import time
    t0 = time.perf_counter()
    try:
        response = ""
        async for token in provider.stream_chat(messages):
            response += token

        duration_ms = int((time.perf_counter() - t0) * 1000)
        log_secondary_llm_response(role="wizard", response=response, model=model_name,
                                   duration_ms=duration_ms)

        raw = _prepare_llm_json(response)
        if isinstance(raw, dict):
            return raw

        profile_data = json.loads(raw, strict=False)
        if isinstance(profile_data, dict):
            for key in _EXCLUDED_WIZARD_FIELDS:
                profile_data.pop(key, None)
            if body.disable_reflection or not isinstance(profile_data.get("reflection_system_prompt"), str):
                profile_data.pop("reflection_system_prompt", None)
            profile_data["reflection_language"] = locale
        return {"ok": True, "profile": profile_data, "preset_used": preset_name}
    except json.JSONDecodeError as e:
        return {"ok": False, "error": f"LLM output was not valid JSON: {e}", "raw": response[:500]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Prompt autofill (enrich incomplete persona prompts, same channel as wizard) ─

_SCOPE_TO_TOP_KEYS = {
    "emotion": ("emotion_prompts",),
    "emotion_zh": ("emotion_zh_descriptions",),
    "energy": ("energy_prompts",),
    "affinity": ("affinity_prompts",),
    "reflection": ("reflection_system_prompt",),
    "style": ("style_constraint",),
    "anchor": ("core_anchor",),
}


def _autofill_allowed_top_keys(scopes: Optional[List[str]]) -> set:
    if not scopes:
        return {k for scope, keys in _SCOPE_TO_TOP_KEYS.items() if scope != "reflection" for k in keys}
    out = set()
    for s in scopes:
        for k in _SCOPE_TO_TOP_KEYS.get(str(s).strip().lower(), ()):
            out.add(k)
    return out


def _is_empty_emotion_snapshot(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, list):
        text = " ".join(str(x) for x in val).strip()
        return len(text) < 12
    text = str(val).strip()
    if len(text) < 12:
        return True
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return len(lines) == 0


def _is_empty_short_string(val: Any, min_len: int = 18) -> bool:
    return not (val and len(str(val).strip()) >= min_len)


def _coerce_emotion_prompts_dict(obj: Any) -> Dict[str, List[str]]:
    if not isinstance(obj, dict):
        return {}
    out: Dict[str, List[str]] = {}
    for k, v in obj.items():
        key = str(k).strip()
        if not key:
            continue
        if isinstance(v, list):
            lines = [str(x).strip() for x in v if str(x).strip()]
        else:
            s = str(v or "").strip()
            lines = [ln.strip() for ln in s.splitlines() if ln.strip()] if s else []
        if lines:
            out[key] = lines
    return out


def _coerce_string_map(obj: Any) -> Dict[str, str]:
    if not isinstance(obj, dict):
        return {}
    out: Dict[str, str] = {}
    for k, v in obj.items():
        key = str(k).strip()
        if not key:
            continue
        s = str(v or "").strip()
        if s:
            out[key] = s
    return out


def _filter_autofill_patch(
    patch: Dict[str, Any],
    snapshot: Dict[str, Any],
    fill_empty_only: bool,
    allowed_keys: set,
) -> Tuple[Dict[str, Any], List[str]]:
    """Drop patch keys disallowed or non-empty snapshot fields when fill_empty_only."""
    snap_ep = snapshot.get("emotion_prompts") if isinstance(snapshot.get("emotion_prompts"), dict) else {}
    snap_zh = snapshot.get("emotion_zh_descriptions") if isinstance(snapshot.get("emotion_zh_descriptions"), dict) else {}
    snap_en = snapshot.get("energy_prompts") if isinstance(snapshot.get("energy_prompts"), dict) else {}
    snap_af = snapshot.get("affinity_prompts") if isinstance(snapshot.get("affinity_prompts"), dict) else {}

    out: Dict[str, Any] = {}
    filled: List[str] = []

    if "emotion_prompts" in allowed_keys and "emotion_prompts" in patch:
        ep = _coerce_emotion_prompts_dict(patch.get("emotion_prompts"))
        merged: Dict[str, List[str]] = {}
        for k, lines in ep.items():
            if fill_empty_only and not _is_empty_emotion_snapshot(snap_ep.get(k)):
                continue
            merged[k] = lines
        if merged:
            out["emotion_prompts"] = merged
            filled.append("emotion_prompts")

    if "emotion_zh_descriptions" in allowed_keys and "emotion_zh_descriptions" in patch:
        zh = _coerce_string_map(patch.get("emotion_zh_descriptions"))
        merged_zh: Dict[str, str] = {}
        for k, s in zh.items():
            if fill_empty_only and not _is_empty_short_string(snap_zh.get(k), 2):
                continue
            merged_zh[k] = s
        if merged_zh:
            out["emotion_zh_descriptions"] = merged_zh
            filled.append("emotion_zh_descriptions")

    if "energy_prompts" in allowed_keys and "energy_prompts" in patch:
        en = _coerce_string_map(patch.get("energy_prompts"))
        merged_en: Dict[str, str] = {}
        for k, s in en.items():
            if fill_empty_only and not _is_empty_short_string(snap_en.get(k), 12):
                continue
            merged_en[k] = s
        if merged_en:
            out["energy_prompts"] = merged_en
            filled.append("energy_prompts")

    if "affinity_prompts" in allowed_keys and "affinity_prompts" in patch:
        af = _coerce_string_map(patch.get("affinity_prompts"))
        merged_af: Dict[str, str] = {}
        for k, s in af.items():
            if fill_empty_only and not _is_empty_short_string(snap_af.get(k), 12):
                continue
            merged_af[k] = s
        if merged_af:
            out["affinity_prompts"] = merged_af
            filled.append("affinity_prompts")

    if "reflection_system_prompt" in allowed_keys and patch.get("reflection_system_prompt") is not None:
        value = patch["reflection_system_prompt"]
        s = value.strip() if isinstance(value, str) else ""
        if s:
            if not fill_empty_only or not str(snapshot.get("reflection_system_prompt") or "").strip():
                out["reflection_system_prompt"] = s
                filled.append("reflection_system_prompt")

    if "style_constraint" in allowed_keys and patch.get("style_constraint") is not None:
        s = str(patch.get("style_constraint") or "").strip()
        if s:
            if not fill_empty_only or _is_empty_short_string(snapshot.get("style_constraint"), 20):
                out["style_constraint"] = s
                filled.append("style_constraint")

    if "core_anchor" in allowed_keys and patch.get("core_anchor") is not None:
        s = str(patch.get("core_anchor") or "").strip()
        if s:
            if not fill_empty_only or _is_empty_short_string(snapshot.get("core_anchor"), 10):
                out["core_anchor"] = s
                filled.append("core_anchor")

    return out, filled


class PromptAutofillBody(BaseModel):
    """Current form snapshot from UI; LLM returns only missing prompt fields."""
    preset_name: str = ""
    fill_empty_only: bool = True
    scopes: List[str] = Field(default_factory=list)
    snapshot: Dict[str, Any]


@router.post("/profiles/prompt_autofill")
async def prompt_autofill_profile(body: PromptAutofillBody, request: Request):
    """Fill empty emotion, energy, affinity, reflection, and style prompts from base_prompt."""
    import re
    from src.llm.registry import get_provider

    snap = {key: value for key, value in body.snapshot.items() if key not in _EXCLUDED_WIZARD_FIELDS}
    base = (snap.get("base_prompt") or "").strip()
    if len(base) < 15:
        raise HTTPException(status_code=400, detail="base_prompt too short (need at least ~15 chars for context)")

    config = request.app.state.config
    if body.preset_name:
        preset = config.get_llm_preset(body.preset_name)
    else:
        preset = config.get_analysis_preset() or config.get_active_llm_preset()

    if not preset:
        raise HTTPException(status_code=503, detail="No LLM preset configured")

    provider = get_provider(preset)
    from src.config.prompt_loader import get_locale
    locale = get_locale()
    emotion_keys = emotion_keys_csv_for_wizard()

    allowed = _autofill_allowed_top_keys(body.scopes or None)
    if not allowed:
        raise HTTPException(status_code=400, detail="no valid scopes; use emotion, emotion_zh, energy, affinity, reflection, style, anchor or leave empty for all")

    mode_note = (
        "The user chose FILL EMPTY FIELDS ONLY: output new content only for keys that are empty or clearly placeholder-short in the snapshot. "
        "If a field already has substantial user text, omit that key entirely from your output."
        if body.fill_empty_only
        else "The user allows OVERWRITE: you may replace weak or short fields with stronger content aligned to base_prompt."
    )

    keys_hint = ", ".join(sorted(allowed))

    system_prompt = (
        "You are a character prompt assistant for an AI companion app.\n"
        "You receive a JSON snapshot of an EXISTING persona (base_prompt, style_constraint, emotion/energy/affinity maps, etc.).\n"
        f"{mode_note}\n"
        "Infer personality from base_prompt and generate ONLY the prompt fields that still need content.\n"
        "Output a single JSON object with ONLY the keys you are providing. Allowed top-level keys in this request: "
        f"{keys_hint}.\n"
        "Nested objects:\n"
        + (
        f"  emotion_prompts：键必须来自 [{emotion_keys}]，值为 3-4 条【行为指令】数组，"
        "告诉 AI 在该情绪下如何说话——涵盖：语气/语域、句子长短、用词倾向、节奏、多说/少说什么。"
        "禁止写场景描述或第三人称旁白。每条必须是可执行规则，例如：'语气变短促，多用反问句，减少解释性语句'。\n"
        "  emotion_zh_descriptions：与 emotion_prompts 相同的键，值为 4-8 个汉字的角色视角情绪短语。\n"
        "  energy_prompts：键固定为 '0','10','30','60','80'，每个值为 60-150 字的【行为指令】，"
        "规定该能量等级下的回复风格：回复长短、主动性（是否主动开启话题）、措辞活力感、节奏。"
        "从枯竭(0)→满血(80)递进。禁止写场景描述。示例 '0'：'回复极短（1-2句），只被动回应，多用省略号。'\n"
        if locale == "zh" else
        f"  emotion_prompts: keys must be from [{emotion_keys}]. Values = JSON arrays of 3-4 BEHAVIORAL DIRECTIVES "
        "telling the AI HOW to speak/write in this state (tone, sentence length, vocabulary, pacing, what to emphasize or avoid). "
        "NO scene descriptions or third-person observations. Each bullet is an actionable rule, "
        "e.g. 'keep replies clipped, use rhetorical questions, drop explanations'.\n"
        "  emotion_zh_descriptions: same keys as emotion_prompts; values = 4-8 Chinese characters, in-character.\n"
        "  energy_prompts: keys exactly '0','10','30','60','80'; values = strings 60-150 chars. "
        "DIRECTIVES for reply style at that energy: length, initiative (start topics or only respond?), vocabulary energy, pacing. "
        "Scale exhausted(0)→peak(80). NO scene descriptions. Example '0': 'keep replies to 1-2 sentences, only respond when spoken to, use ellipses to convey sluggishness.'\n"
        )
        + "  affinity_prompts: keys exactly '-100','0','200','400','600','800','1000','1200'; "
        "values are BEHAVIORAL DIRECTIVES (80-160 chars each) written in imperative style — explicitly state what emotional distance to keep, "
        "whether physical contact/intimacy is allowed, what tone to use, and what behaviors are FORBIDDEN at this stage. "
        "Example for '0' (stranger): '保持礼貌的社交距离。回应简短客气，不主动透露私人信息。禁止身体接触（蹭、依偎）和亲密称呼。' "
        "Be prescriptive, not descriptive. These are hard behavioral constraints read directly by the AI.\n"
        "String keys:\n"
        "  style_constraint: 150-400 chars. Chat tone, phrasing and address only. Do not impose memory or reflection lengths here.\n"
        "  core_anchor: 3-6 semicolon-separated trait statements (max ~20 chars each). These are the character's IMMUTABLE traits — never-changing regardless of experience. Use concrete behavioral statements, not single adjectives. Include flaws/contradictions. In a separate paragraph preserve explicit standing limits on replies, including length, formatting and repetition, with their scope and exceptions. Do not harden preferences into rules.\n"
        "Rules: Output ONLY raw JSON — no markdown fences, no commentary. Use the same language as base_prompt when possible (Chinese if base_prompt is Chinese).\n"
        "If nothing needs filling, output exactly: {}\n"
    )

    if "reflection_system_prompt" in allowed:
        from src.config.reflection_prompt import authoring
        system_prompt += authoring(getattr(config, "reflection", {}), locale)
    try:
        snap_json = json.dumps(snap, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="snapshot is not JSON-serializable")

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Snapshot:\n{snap_json}"},
    ]

    from src.utils.debug_logger import log_secondary_llm_call, log_secondary_llm_response
    preset_name = preset.get("name", preset.get("model", "unknown"))
    model_name = preset.get("model", "unknown")
    log_secondary_llm_call(role="prompt_autofill", messages=messages, model=model_name, gen_kwargs={})

    import time
    t0 = time.perf_counter()
    response = ""
    try:
        async for token in provider.stream_chat(messages):
            response += token

        duration_ms = int((time.perf_counter() - t0) * 1000)
        log_secondary_llm_response(
            role="prompt_autofill", response=response, model=model_name, duration_ms=duration_ms
        )

        raw = _prepare_llm_json(response)
        if isinstance(raw, dict):
            return raw

        patch_raw = json.loads(raw, strict=False)
        if not isinstance(patch_raw, dict):
            return {"ok": False, "error": "LLM output was not a JSON object", "raw": response[:1200]}

        patch, filled_keys = _filter_autofill_patch(patch_raw, snap, body.fill_empty_only, allowed)
        return {
            "reflection_language": locale,
            "ok": True,
            "patch": patch,
            "filled_keys": filled_keys,
            "preset_used": preset_name,
        }
    except json.JSONDecodeError as e:
        log_secondary_llm_response(
            role="prompt_autofill", response=response, model=model_name, duration_ms=int((time.perf_counter() - t0) * 1000)
        )
        return {"ok": False, "error": f"LLM output was not valid JSON: {e}", "raw": response[:1200]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Segment config ────────────────────────────────────────────────────────────

@router.get("/profiles/{profile_id}/segments")
async def get_segment_config(profile_id: str, request: Request):
    """Return the merged segment config: registered segments + per-profile overrides + custom segments."""
    # Pipeline import triggers full segment auto-discovery (chat + ASE + reflection).
    from src.prompt.pipeline import build_messages  # noqa: F401 — triggers segment discovery
    from src.prompt.registry import get_registered
    from src.prompt.segment_config import effective_segment_enabled, load_segment_config
    from src.prompt.dependencies import unavailable_reason
    from src.config.profile_loader import load_profile_card

    seg_cfg = load_segment_config(profile_id)
    profile_card = load_profile_card(profile_id)
    result = []
    from src.prompt.dependencies import english_reason
    from src.prompt.segment_text import english_metadata
    for seg_cls in get_registered():
        meta = seg_cfg.get_meta(seg_cls.segment_id)
        content_val = ""
        default_content_val = ""
        if hasattr(seg_cls, 'DEFAULT_CONTENT'):
            default_content_val = seg_cls.DEFAULT_CONTENT
            content_val = (meta.content or "").strip() if meta else ""
            if not content_val:
                content_val = default_content_val
        requires = tuple(getattr(seg_cls, "requires", ()) or ())
        disabled_reason = (unavailable_reason(requires, request.app, profile_id, profile_card)
                           if requires and not seg_cls.is_core else None)
        result.append({
            "requires":        list(requires),
            "disabled_reason": disabled_reason,
            "disabled_reason_en": english_reason(disabled_reason),
            **english_metadata(seg_cls),
            "segment_id":     seg_cls.segment_id,
            "label":          seg_cls.label,
            "description":    seg_cls.description,
            "is_core":        seg_cls.is_core,
            "inject_into":    seg_cls.inject_into,
            "is_readonly":    seg_cls.is_readonly,
            "content":        content_val,
            "default_content": default_content_val,
            # effective values (meta overrides class defaults)
            "priority":          meta.priority          if meta and meta.priority          is not None else seg_cls.priority,
            "enabled":           effective_segment_enabled(meta, seg_cls),
            "default_enabled":   getattr(seg_cls, "default_enabled", True),
            "trigger_mode":      meta.trigger_mode      if meta and meta.trigger_mode      is not None else seg_cls.default_trigger_mode,
            "trigger_param":     meta.trigger_param     if meta and meta.trigger_param     is not None else seg_cls.default_trigger_param,
            "trigger_keywords":  meta.trigger_keywords  if meta else None,
        })
    return {
        "segments":        result,
        "custom_segments": [c.to_dict() for c in seg_cfg.custom_segments],
    }


class SegmentMetaBody(BaseModel):
    segment_id:       str
    enabled:          bool = True
    priority:         Optional[int]   = None
    trigger_mode:     Optional[str]   = None
    trigger_param:    Optional[float] = None
    content:          Optional[str]   = None   # for ASE segments with user-editable content
    trigger_keywords: Optional[str]   = None   # comma-separated keywords for "keyword" trigger mode


class CustomSegmentBody(BaseModel):
    segment_id:       str
    label:            str
    content:          str
    priority:         int   = 50
    enabled:          bool  = True
    trigger_mode:     str   = "always"
    trigger_param:    float = 1.0
    inject_into:      str   = "chat"
    trigger_keywords: Optional[str] = None     # comma-separated keywords for "keyword" trigger mode


class SaveSegmentConfigBody(BaseModel):
    segments:        List[SegmentMetaBody]   = []
    custom_segments: List[CustomSegmentBody] = []


@router.put("/profiles/{profile_id}/segments")
async def save_segment_config_endpoint(profile_id: str, body: SaveSegmentConfigBody, request: Request):
    """Persist segment configuration overrides + custom segments for a profile."""
    from src.prompt.segment_config import (
        CustomSegmentDef,
        SegmentMeta,
        load_segment_config,
        save_segment_config,
    )
    from src.prompt.base import targets_reflection, targets_ase

    # Load existing config to preserve ASE/reflection overrides written by the
    # reflection_config endpoint — overwriting with a fresh object would wipe them.
    cfg = load_segment_config(profile_id)

    # Defense in depth: a segment whose engine/tool dependency is unmet cannot
    # be persisted as enabled, even if a client sends enabled=true.
    from src.prompt.pipeline import build_messages  # noqa: F401 — triggers segment discovery
    from src.prompt.registry import get_segment_class
    from src.prompt.dependencies import unavailable_reason
    from src.config.profile_loader import load_profile_card
    profile_card = load_profile_card(profile_id)

    for s in body.segments:
        enabled = s.enabled
        if enabled or s.segment_id == "reflection_state":
            seg_cls = get_segment_class(s.segment_id)
            requires = tuple(getattr(seg_cls, "requires", ()) or ()) if seg_cls else ()
            if requires and not seg_cls.is_core and unavailable_reason(
                    requires, request.app, profile_id, profile_card):
                # Older clients send an unchecked value for a locked row.
                if s.segment_id == "reflection_state":
                    continue
                enabled = False
        cfg.set_meta(SegmentMeta(
            segment_id=s.segment_id,
            enabled=enabled,
            priority=s.priority,
            trigger_mode=s.trigger_mode,
            trigger_param=s.trigger_param,
            content=s.content,
            trigger_keywords=s.trigger_keywords,
        ))

    # Replace only chat-scoped custom segments; keep reflection/ASE custom segments intact.
    chat_customs = [
        CustomSegmentDef(
            segment_id=c.segment_id,
            label=c.label,
            content=c.content,
            priority=c.priority,
            enabled=c.enabled,
            trigger_mode=c.trigger_mode,
            trigger_param=c.trigger_param,
            inject_into=c.inject_into,
            trigger_keywords=c.trigger_keywords,
        )
        for c in body.custom_segments
    ]
    preserved = [
        c for c in cfg.custom_segments
        if targets_reflection(c.inject_into) or targets_ase(c.inject_into)
    ]
    cfg.custom_segments = chat_customs + preserved

    save_segment_config(profile_id, cfg)
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────────
# System config
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# Engine & Secondary Model Config (P4)
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/settings/engines")
async def get_engines_config(request: Request):
    """Return current engine + analysis model config."""
    config = request.app.state.config
    engines = config.engines
    sec = config.secondary_models.get("analysis", {})
    em_cfg = engines.get("emotion", {})
    return {
        "emotion_enabled":       em_cfg.get("enabled", True),
        "affinity_enabled":      engines.get("affinity", {}).get("enabled", True),
        "energy_enabled":        engines.get("energy", {}).get("enabled", True),
        "emotion_freq":          em_cfg.get("classification_frequency", 5),
        "emotion_decay_enabled":         em_cfg.get("decay_enabled", True),
        "emotion_decay_full_secs":       em_cfg.get("decay_full_secs", 14400),
        "emotion_decay_skip_if_active":  em_cfg.get("decay_skip_if_active_secs", 300),
        "emotion_neutral":               em_cfg.get("neutral_emotion", "calm"),
        "affinity_freq":         engines.get("affinity", {}).get("llm_adjust_frequency", 5),
        "affinity_delta_clamp":  engines.get("affinity", {}).get("delta_clamp", 15.0),
        "energy_interval":       engines.get("energy",   {}).get("refresh_interval", 300),
        "analysis_enabled":           sec.get("enabled", False),
        "analysis_preset":            sec.get("preset", ""),
        "analysis_temperature":       sec.get("temperature"),
        "analysis_top_p":             sec.get("top_p"),
        "analysis_presence_penalty":  sec.get("presence_penalty"),
        "analysis_frequency_penalty": sec.get("frequency_penalty"),
        "analysis_max_tokens":        sec.get("max_tokens"),
    }


class EnginesConfigBody(BaseModel):
    emotion_enabled:              Optional[bool] = None
    affinity_enabled:             Optional[bool] = None
    energy_enabled:               Optional[bool] = None
    emotion_freq:                 Optional[int] = None
    emotion_decay_enabled:        Optional[bool] = None
    emotion_decay_full_secs:      Optional[int]  = None
    emotion_decay_skip_if_active: Optional[int]  = None
    emotion_neutral:              Optional[str]  = None
    affinity_freq:        Optional[int]   = None
    affinity_delta_clamp: Optional[float] = None
    energy_interval:      Optional[int]   = None


def _refresh_engine_schedule(request: Request):
    manager = getattr(request.app.state, "session_manager", None)
    if manager is not None:
        manager.engine_schedule_changed.set()


@router.post("/settings/engines")
async def save_engines_config(request: Request, body: EnginesConfigBody):
    """Persist engine params to app.yaml and hot-reload."""
    config = request.app.state.config

    y, data = _load_yaml()
    if "engines" not in data:
        data["engines"] = {}

    em = data["engines"].setdefault("emotion",  {})
    af = data["engines"].setdefault("affinity", {})
    en = data["engines"].setdefault("energy",   {})

    for engine, enabled in ((em, body.emotion_enabled), (af, body.affinity_enabled), (en, body.energy_enabled)):
        if enabled is not None:
            engine["enabled"] = enabled
    if body.emotion_freq is not None:
        em["classification_frequency"] = body.emotion_freq
    if body.emotion_decay_enabled is not None:
        em["decay_enabled"] = bool(body.emotion_decay_enabled)
    if body.emotion_decay_full_secs is not None:
        em["decay_full_secs"] = max(0, int(body.emotion_decay_full_secs))
    if body.emotion_decay_skip_if_active is not None:
        em["decay_skip_if_active_secs"] = max(0, int(body.emotion_decay_skip_if_active))
    if body.emotion_neutral:
        em["neutral_emotion"] = str(body.emotion_neutral)
    if body.affinity_freq is not None:
        af["llm_adjust_frequency"] = body.affinity_freq
    if body.affinity_delta_clamp is not None:
        af["delta_clamp"] = body.affinity_delta_clamp
    if body.energy_interval is not None:
        en["refresh_interval"] = body.energy_interval

    _save_yaml(y, data)

    # Hot-reload
    config.engines = {
        "emotion":  dict(em),
        "affinity": dict(af),
        "energy":   dict(en),
    }
    _refresh_engine_schedule(request)
    return {"ok": True}


def _migrate_global_user_persona_in_memory(raw: dict) -> dict:
    """读端兼容：若全局 user_persona 仍是老 schema (description/personality)，临时合成 introduction。
    仅用于读，不写回磁盘——save 端使用新 schema 后会自然替换。"""
    if raw.get("introduction"):
        return raw
    desc = (raw.get("description") or "").strip()
    pers = (raw.get("personality") or "").strip()
    if not desc and not pers:
        return raw
    parts = [s for s in [desc, pers] if s]
    return {**raw, "introduction": "\n\n".join(parts)}


@router.get("/settings/user_persona")
async def get_user_persona(request: Request):
    """Return global user persona config (new schema: name + introduction)."""
    config = request.app.state.config
    p = _migrate_global_user_persona_in_memory(config.user_persona or {})
    return {
        "name":         p.get("name", ""),
        "introduction": p.get("introduction", ""),
    }


class UserPersonaBody(BaseModel):
    name:         str = ""
    introduction: str = ""


@router.post("/settings/user_persona")
async def save_user_persona(request: Request, body: UserPersonaBody):
    """Persist global user persona to app.yaml and hot-reload (new schema)."""
    config = request.app.state.config
    y, data = _load_yaml()
    data["user_persona"] = {
        "name":         body.name.strip(),
        "introduction": body.introduction.strip(),
    }
    _save_yaml(y, data)
    config.user_persona = dict(data["user_persona"])
    return {"ok": True}


class SecondaryModelBody(BaseModel):
    analysis_enabled:           bool           = False
    analysis_preset:            str            = ""
    analysis_temperature:       Optional[float] = None
    analysis_top_p:             Optional[float] = None
    analysis_presence_penalty:  Optional[float] = None
    analysis_frequency_penalty: Optional[float] = None
    analysis_max_tokens:        Optional[int]   = Field(default=None, gt=0)


@router.post("/settings/secondary_models")
async def save_secondary_models(request: Request, body: SecondaryModelBody):
    """Persist secondary_models.analysis and re-register provider if enabled."""
    config = request.app.state.config

    y, data = _load_yaml()
    if "secondary_models" not in data:
        data["secondary_models"] = {}
    sec = data["secondary_models"].setdefault("analysis", {})
    sec["enabled"] = body.analysis_enabled
    sec["preset"]  = body.analysis_preset
    # Gen params: store directly in sec (ensure_analysis_provider reads from same level)
    for _k, _v in (
        ("temperature",       body.analysis_temperature),
        ("top_p",             body.analysis_top_p),
        ("presence_penalty",  body.analysis_presence_penalty),
        ("frequency_penalty", body.analysis_frequency_penalty),
        ("max_tokens",        body.analysis_max_tokens),
    ):
        if _k == "max_tokens" and "analysis_max_tokens" not in body.model_fields_set:
            continue
        if _v is not None:
            sec[_k] = _v
        else:
            sec.pop(_k, None)
    _save_yaml(y, data)

    # Hot-reload
    if "secondary_models" not in config.__dict__:
        config.secondary_models = {}
    config.secondary_models["analysis"] = dict(sec)

    _refresh_analysis_provider(config)

    return {"ok": True}


@router.get("/settings/system")
async def get_system_config(request: Request):
    config = request.app.state.config
    return {
        "log_level":      config.log_level,
        "server_address": f"{config.host}:{config.port}",
    }


class SystemSaveBody(BaseModel):
    log_level: str = "info"


@router.post("/settings/system")
async def save_system_config(request: Request, body: SystemSaveBody):
    config = request.app.state.config

    valid_levels = {"debug", "info", "warning", "error"}
    if body.log_level not in valid_levels:
        raise HTTPException(status_code=400, detail=f"Invalid log_level: {body.log_level}")

    # Hot-reload
    config.log_level = body.log_level
    logging.getLogger().setLevel(getattr(logging, body.log_level.upper(), logging.INFO))

    # Persist
    y, data = _load_yaml()
    data["log_level"] = body.log_level
    _save_yaml(y, data)

    return {"ok": True}


def _saved_proxies() -> dict[str, str]:
    from dotenv import dotenv_values
    env = dotenv_values(_ENV_FILE, interpolate=False)
    return {name: (env.get(name) or "").strip() for name in ("HTTP_PROXY", "HTTPS_PROXY")}


def _proxy_parts(value: str):
    return urlsplit(value if "://" in value else "http://" + value)


def _display_proxy(value: str) -> str:
    if not value:
        return ""
    try:
        parts = _proxy_parts(value)
        address = parts.netloc.rsplit("@", 1)[-1]
        if (not parts.hostname or parts.port == 0 or _has_control(value)
                or any(c.isspace() or c in "\\%\"'" for c in address)):
            return "***"
        # Only the scheme and address are useful to the UI. Query and path
        # components in legacy values may also contain credentials.
        userinfo = "***@" if "@" in parts.netloc else ""
        return f"{parts.scheme}://{userinfo}{address}"
    except ValueError:
        return "***"


def _proxy_response(proxies: dict[str, str]) -> dict:
    http_proxy = _display_proxy(proxies["HTTP_PROXY"])
    https_proxy = _display_proxy(proxies["HTTPS_PROXY"])
    legacy = http_proxy or https_proxy
    if legacy.startswith(("http://", "https://")):
        legacy = legacy.split("://", 1)[1]
    return {
        "proxy_enabled": bool(legacy),
        "proxy_url": legacy,
        "http_proxy": http_proxy,
        "https_proxy": https_proxy,
    }


@router.get("/settings/system/env")
async def get_system_env():
    """返回 .env 中的代理配置，供设置页「系统」展示。"""
    try:
        return _proxy_response(_saved_proxies())
    except (OSError, UnicodeError):
        return _proxy_response({"HTTP_PROXY": "", "HTTPS_PROXY": ""})


class SystemEnvSaveBody(BaseModel):
    proxy_enabled: Optional[bool] = None
    proxy_url: Optional[str] = None
    http_proxy: Optional[str] = None
    https_proxy: Optional[str] = None


def _parse_proxy_input(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    try:
        parts = _proxy_parts(value)
        if (parts.scheme not in ("http", "https", "socks4", "socks4a", "socks5", "socks5h")
                or not parts.hostname or parts.port == 0 or parts.path not in ("", "/")
                or "%" in parts.hostname or parts.query or parts.fragment
                or any(c.isspace() or c in "\\'\"" for c in value)
                or (parts.username == "***" and parts.password is None)):
            raise ValueError("Invalid proxy URL")
    except ValueError:
        raise HTTPException(400, detail="Invalid proxy URL") from None
    return value if "://" in value else "http://" + value


@router.post("/settings/system/env")
async def save_system_env(body: SystemEnvSaveBody):
    """将代理配置写入 .env；重启后生效。"""
    for value in (body.proxy_url, body.http_proxy, body.https_proxy):
        if value is not None:
            _validate_env_value(value)

    saved = _saved_proxies()
    updates = {}
    if body.proxy_enabled is False:
        updates = dict.fromkeys(saved, "")
    elif body.http_proxy is not None or body.https_proxy is not None:
        for name, value in (("HTTP_PROXY", body.http_proxy), ("HTTPS_PROXY", body.https_proxy)):
            if value is not None and value.strip() != _display_proxy(saved[name]):
                updates[name] = _parse_proxy_input(value)
    elif body.proxy_url is not None:
        display = _proxy_response(saved)
        if body.proxy_url.strip() not in (display["proxy_url"], display["http_proxy"] or display["https_proxy"]):
            updates = dict.fromkeys(saved, _parse_proxy_input(body.proxy_url))
    _update_env(updates)
    return {"ok": True, **_proxy_response({**saved, **updates})}


@router.get("/profiles/{profile_id}/engine_config")
async def get_profile_engine_config(profile_id: str, request: Request):
    """返回该人格的引擎覆盖项；无覆盖时返回空对象，前端可显示为「继承全局」。
    同时附带 global_defaults 字段供前端显示「全局默认：xxx」。
    """
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    overrides = card.get("engine_overrides") or {}
    # 展平为前端字段
    em = overrides.get("emotion", {})
    af = overrides.get("affinity", {})
    en = overrides.get("energy", {})
    rf = overrides.get("reflection", {})
    ase = overrides.get("ase", {})
    td = overrides.get("topic_discovery", {})

    # 全局默认值（来自 app.yaml），供前端「继承」模式显示实际生效值
    cfg = getattr(getattr(request.app, "state", None), "config", None)
    global_defaults = None
    if cfg:
        g_em  = cfg.engines.get("emotion",  {})
        g_af  = cfg.engines.get("affinity", {})
        g_en  = cfg.engines.get("energy",   {})
        g_rf  = cfg.get_reflection_config()
        g_ase = cfg.ase         # Dict[str, Any]
        global_defaults = {
            "emotion_enabled":      g_em.get("enabled", True),
            "emotion_freq":         g_em.get("classification_frequency", 5),
            "affinity_enabled":     g_af.get("enabled", True),
            "affinity_freq":        g_af.get("llm_adjust_frequency", 5),
            "affinity_delta_clamp": g_af.get("delta_clamp", 15),
            "energy_enabled":       g_en.get("enabled", True),
            "energy_interval":      g_en.get("refresh_interval", 300),
            "reflection_enabled":   g_rf.get("enabled", False),
            "ase_enabled":          g_ase.get("enabled", True),
            "topic_discovery_enabled": cfg.get_topic_discovery_config().get("enabled", True),
        }

    return {
        "emotion_enabled":       em.get("enabled"),          # None = 继承全局
        "emotion_freq":          em.get("classification_frequency"),
        "affinity_enabled":      af.get("enabled"),
        "affinity_freq":         af.get("llm_adjust_frequency"),
        "affinity_delta_clamp":  af.get("delta_clamp"),
        "energy_enabled":        en.get("enabled"),
        "energy_interval":       en.get("refresh_interval"),
        "reflection_enabled":    rf.get("enabled"),
        "ase_enabled":           ase.get("enabled"),
        "topic_discovery_enabled": td.get("enabled"),
        "global_defaults":       global_defaults,
    }


class ProfileEngineConfigBody(BaseModel):
    emotion_enabled:      Optional[bool]  = None   # None = 继承全局
    emotion_freq:         Optional[int]   = None
    affinity_enabled:     Optional[bool]  = None
    affinity_freq:        Optional[int]   = None
    affinity_delta_clamp: Optional[float] = None
    energy_enabled:       Optional[bool]  = None
    energy_interval:      Optional[int]   = None
    reflection_enabled:   Optional[bool]  = None
    ase_enabled:          Optional[bool]  = None
    topic_discovery_enabled: Optional[bool] = None


@router.put("/profiles/{profile_id}/engine_config")
async def save_profile_engine_config(profile_id: str, body: ProfileEngineConfigBody, request: Request):
    """更新该人格的引擎覆盖项（仅写入非 None 字段；enabled=None 表示删除覆盖、恢复全局继承）。"""
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    if "engine_overrides" not in card:
        card["engine_overrides"] = {}
    ov = card["engine_overrides"]

    # Helper: set or remove a key inside an engine sub-dict
    def _set(engine: str, key: str, val):
        if val is None:
            # remove override → inherit global
            if engine in ov and key in ov[engine]:
                del ov[engine][key]
                if not ov[engine]:
                    del ov[engine]
        else:
            ov.setdefault(engine, {})[key] = val

    _set("emotion",     "enabled",                  body.emotion_enabled)
    _set("affinity",    "enabled",                  body.affinity_enabled)
    _set("energy",      "enabled",                  body.energy_enabled)
    _set("reflection",  "enabled",                  body.reflection_enabled)
    _set("ase",         "enabled",                  body.ase_enabled)
    _set("topic_discovery", "enabled",              body.topic_discovery_enabled)
    if body.emotion_freq is not None:
        ov.setdefault("emotion", {})["classification_frequency"] = max(1, min(100, body.emotion_freq))
    if body.affinity_freq is not None:
        ov.setdefault("affinity", {})["llm_adjust_frequency"] = max(1, min(100, body.affinity_freq))
    if body.affinity_delta_clamp is not None:
        ov.setdefault("affinity", {})["delta_clamp"] = max(0.5, min(100, float(body.affinity_delta_clamp)))
    if "energy_interval" in body.model_fields_set:
        seconds = body.energy_interval
        _set("energy", "refresh_interval", None if seconds is None else max(60, min(3600, seconds)))

    with open(path, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)
    _refresh_engine_schedule(request)
    return {"ok": True}


class ReflectionPromptEdit(BaseModel):
    profile_id: str = ""
    language: Literal["zh", "en"]
    text: str
    revision: str


def _reflection_prompts(request, pid, edit=None):
    from hashlib import sha256
    from src.config.reflection_prompt import resolve, system_text, overrides
    config = request.app.state.config
    card = {}
    if pid:
        _validate_profile_id(pid)
        path = Path(_PROFILES_DIR) / (pid + ".json")
        if not path.is_file():
            raise HTTPException(404, "Profile not found")
        card = json.loads(path.read_bytes())
    shared = getattr(config, "reflection", {})
    local = card.get("reflection_config") or {}
    rows = {lang: resolve(shared, card, lang) for lang in ("zh", "en")}
    revision = sha256(json.dumps([pid, rows], sort_keys=True).encode()).hexdigest()
    if edit:
        if edit.revision != revision:
            raise HTTPException(409, "Reflection prompt changed")
        values = overrides(local if pid else shared)
        if edit.text.strip():
            values[edit.language] = edit.text.strip()
        else:
            values.pop(edit.language, None)
        if pid:
            from src.api.memory_v3_settings import _write_card
            card["reflection_config"] = dict(local, system_prompts=values)
            _write_card(path, card)
        else:
            y, data = _load_yaml()
            ref = data.setdefault("reflection", {})
            if overrides(ref) != overrides(shared):
                raise HTTPException(409, "Global prompt changed")
            ref["system_prompts"] = values
            _save_yaml(y, data)
            config.reflection = dict(shared, system_prompts=values)
        return _reflection_prompts(request, pid)
    name = card.get("display_name") or "AI"
    for lang, row in rows.items():
        row["preview"] = system_text(name, lang, row["effective"])
    shared_rows = {lang: resolve(shared, {}, lang) for lang in ("zh", "en")}
    global_revision = sha256(json.dumps(["", shared_rows], sort_keys=True).encode()).hexdigest()
    return dict(profile_id=pid, revision=revision, global_revision=global_revision, languages=rows,
                previous=local.get("custom_prompt") or "")


@router.get("/settings/reflection/prompts")
async def reflection_prompts(request: Request, profile_id: str = ""):
    return _reflection_prompts(request, profile_id)


@router.patch("/settings/reflection/prompts")
async def edit_reflection_prompt(request: Request, body: ReflectionPromptEdit):
    return _reflection_prompts(request, body.profile_id, body)


@router.get("/profiles/{profile_id}/reflection_config")
async def get_profile_reflection_config(profile_id: str, request: Request):
    """返回该人格的自省配置：系统提示词与所有 reflection/ASE 段落（来自统一 segments_config）。"""
    from src.prompt.pipeline import build_messages  # noqa: F401 — triggers segment discovery
    from src.prompt.registry import get_registered
    from src.prompt.base import targets_reflection, targets_ase
    from src.prompt.segment_config import effective_segment_enabled, load_segment_config
    from src.prompt.dependencies import unavailable_reason

    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    ref = card.get("reflection_config") or {}
    from src.config.prompt_loader import get_locale
    from src.config.reflection_prompt import resolve, system_text
    shared = getattr(request.app.state.config, "reflection", {})
    name = card.get("display_name") or "AI"
    texts = {lang: resolve(shared, card, lang) for lang in ("zh", "en")}
    rules = {lang: system_text(name, lang, row["effective"]) for lang, row in texts.items()}
    chat_inject_topic_anchor = ref.get("chat_inject_topic_anchor", ref.get("chat_inject_topic_hint", True))
    long_absence_hours = ref.get("long_absence_hours", 48)

    seg_cfg = load_segment_config(profile_id)
    from src.prompt.dependencies import english_reason
    from src.prompt.segment_text import english_metadata, hint_override
    segments = []
    for seg_cls in get_registered():
        if not (targets_reflection(seg_cls.inject_into) or targets_ase(seg_cls.inject_into)):
            continue
        meta = seg_cfg.get_meta(seg_cls.segment_id)
        default_content = getattr(seg_cls, 'DEFAULT_CONTENT', '')
        override = hint_override(seg_cls, meta)
        content_val = override or default_content
        requires = tuple(getattr(seg_cls, "requires", ()) or ())
        disabled_reason = (unavailable_reason(requires, request.app, profile_id, card)
                           if requires and not seg_cls.is_core else None)
        segments.append({
            "segment_id":     seg_cls.segment_id,
            "requires":        list(requires),
            "disabled_reason": disabled_reason,
            "disabled_reason_en": english_reason(disabled_reason),
            **english_metadata(seg_cls),
            "label":          seg_cls.label,
            "description":    seg_cls.description,
            "is_core":        seg_cls.is_core,
            "inject_into":    seg_cls.inject_into,
            "is_readonly":    seg_cls.is_readonly,
            "is_builtin":     True,
            "content":        content_val,
            "default_content": default_content,
            "has_custom_content": bool(override),
            "priority":       meta.priority      if meta and meta.priority      is not None else seg_cls.priority,
            "enabled":        effective_segment_enabled(meta, seg_cls),
            "default_enabled": getattr(seg_cls, "default_enabled", True),
            "trigger_mode":   meta.trigger_mode  if meta and meta.trigger_mode  is not None else seg_cls.default_trigger_mode,
            "trigger_param":  meta.trigger_param if meta and meta.trigger_param is not None else seg_cls.default_trigger_param,
        })
    # Custom segments with inject_into targeting reflection or ase
    for c in seg_cfg.custom_segments:
        if targets_reflection(c.inject_into) or targets_ase(c.inject_into):
            segments.append({
                "segment_id":   c.segment_id,
                "label":        c.label,
                "description":  "",
                "is_core":      False,
                "inject_into":  c.inject_into,
                "is_readonly":  False,
                "is_builtin":   False,
                "content":      c.content,
                "default_content": "",
                "priority":     c.priority,
                "enabled":      c.enabled,
                "trigger_mode": c.trigger_mode,
                "trigger_param": c.trigger_param,
            })
    segments.sort(key=lambda s: (s["inject_into"], s["priority"]))
    return {
        "system_prompts": {k:v["personal"] for k,v in texts.items() if v["personal"]},
        "source": texts.get(get_locale(), texts["zh"])["source"],
        "default_rules": system_text(name, get_locale(), texts.get(get_locale(), texts["zh"])["default"]),
        "rules_by_locale": rules,
        "chat_inject_topic_anchor": chat_inject_topic_anchor,
        "long_absence_hours": long_absence_hours,
        "segments": segments,
    }


class ProfileReflectionConfigBody(BaseModel):
    system_prompts: Optional[Dict[Literal["zh", "en"], str]] = None
    chat_inject_topic_anchor: Optional[bool] = None
    long_absence_hours: Optional[int] = None
    segments: Optional[List[Dict[str, Any]]] = None  # unified reflection+ASE segments
    # Keep for backward compat but no longer write to profile.json:
    segment_overrides: Optional[Dict[str, Dict[str, Any]]] = None  # DEPRECATED
    custom_segments: Optional[List[Dict[str, Any]]] = None  # DEPRECATED


def _normalize_trigger_param(mode: str, param) -> float:
    """校验并归一化 trigger_param。"""
    try:
        v = float(param)
    except (TypeError, ValueError):
        v = float("nan")
    if mode == "time_window":
        # start*100+end，0<=start,end<=23；允许 start>end（跨午夜，与 PromptSegment.is_triggered 一致）
        if not (v == v):  # NaN
            return 510.0
        raw = int(round(v))
        start = raw // 100
        end = raw % 100
        if 0 <= start <= 23 and 0 <= end <= 23:
            return float(start * 100 + end)
        logger.warning(
            "[reflection_config] time_window trigger_param 非法 %r → 回退 510 (5–10 点)",
            param,
        )
        return 510.0
    if not (v == v):  # NaN（非 time_window）
        return 1.0
    if mode == "cooldown":
        return max(1, min(10080, v))
    if mode == "probability":
        return max(0, min(1, v))
    if mode == "first_after_silence":
        return max(1, min(10080, v))
    if mode == "every_n_turns":
        return max(1, min(200, v))
    return v


@router.put("/profiles/{profile_id}/reflection_config")
async def save_profile_reflection_config(profile_id: str, body: ProfileReflectionConfigBody, request: Request):
    """更新该人格的自省配置。segments 写入 segments_config.json；其余写入 profile.json。"""
    from src.prompt.base import targets_reflection, targets_ase

    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    if "reflection_config" not in card:
        card["reflection_config"] = {}
    ref = card["reflection_config"]
    if body.system_prompts is not None:
        from src.config.reflection_prompt import overrides
        ref["system_prompts"] = overrides({"system_prompts": {**overrides(ref), **body.system_prompts}})
    if body.chat_inject_topic_anchor is not None:
        ref["chat_inject_topic_anchor"] = bool(body.chat_inject_topic_anchor)
    if body.long_absence_hours is not None:
        ref["long_absence_hours"] = max(1, min(720, int(body.long_absence_hours)))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)

    # Handle segment changes → write to segments_config.json
    if body.segments is not None:
        from src.prompt.segment_config import load_segment_config, save_segment_config, SegmentMeta, CustomSegmentDef
        from src.prompt.pipeline import build_messages  # noqa: F401 — triggers segment discovery
        from src.prompt.registry import get_registered
        builtin_ids = {cls.segment_id for cls in get_registered()}
        seg_cfg = load_segment_config(profile_id)

        # Remove existing reflection/ASE custom segments (will be replaced)
        seg_cfg.custom_segments = [
            c for c in seg_cfg.custom_segments
            if not (targets_reflection(c.inject_into) or targets_ase(c.inject_into))
        ]

        from src.prompt.dependencies import unavailable_reason
        from src.prompt.registry import get_segment_class
        for s in body.segments:
            seg_id = (s.get("segment_id") or "").strip()
            if not seg_id:
                continue
            if seg_id in builtin_ids:
                # Built-in: update override in segments_config.  A segment whose
                # engine/tool dependency is unmet cannot be persisted enabled.
                enabled = s.get("enabled", True)
                if enabled:
                    seg_cls = get_segment_class(seg_id)
                    requires = tuple(getattr(seg_cls, "requires", ()) or ()) if seg_cls else ()
                    if requires and not seg_cls.is_core and unavailable_reason(
                            requires, request.app, profile_id, card):
                        enabled = False
                seg_cfg.set_meta(SegmentMeta(
                    segment_id=seg_id,
                    enabled=enabled,
                    priority=s.get("priority"),
                    trigger_mode=s.get("trigger_mode") or None,
                    trigger_param=_normalize_trigger_param(s.get("trigger_mode", "always"), s.get("trigger_param", 1.0)),
                    content=(s.get("content") or "").strip() or None,
                ))
            else:
                # Custom: add to custom_segments with inject_into
                inject = (s.get("inject_into") or "reflection_ase").strip().lower()
                valid_injects = ("chat", "reflection", "ase", "reflection_ase")
                if inject not in valid_injects:
                    inject = "reflection_ase"
                seg_cfg.custom_segments.append(CustomSegmentDef(
                    segment_id=seg_id,
                    label=(s.get("label") or seg_id).strip(),
                    content=(s.get("content") or "").strip(),
                    inject_into=inject,
                    priority=int(s.get("priority", 50)),
                    enabled=s.get("enabled", True),
                    trigger_mode=(s.get("trigger_mode") or "always").strip(),
                    trigger_param=_normalize_trigger_param(s.get("trigger_mode", "always"), s.get("trigger_param", 1.0)),
                ))
        save_segment_config(profile_id, seg_cfg)

    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────────
# Memory config (P6)
# ─────────────────────────────────────────────────────────────────────────────

for _settings_path in ("/settings/memory/v3", "/profiles/{profile_id}/memory_config/v3"):
    router.get(_settings_path)(v3_settings.read_settings)
    router.patch(_settings_path)(v3_settings.patch_settings)


@router.get("/settings/memory")
async def get_memory_config(request: Request):
    """返回全局记忆配置。"""
    config = request.app.state.config
    memory = config.get_memory_config()
    return JSONResponse({**memory, "embedding": _public_embedding_fields(memory.get("embedding", {}))},
                        headers={"X-Memory-Settings": v3_settings.shared_revision(config.memory),
                                 "Cache-Control": "no-store"})


class MemoryPromptsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    extraction_prompt: Optional[str] = None
    day_summary_prompt: Optional[str] = None
    review_prompt: Optional[str] = Field(default=None, max_length=12000)


@router.get("/settings/memory/prompts")
async def get_memory_prompts(request: Request):
    return memory_prompt_settings(request.app.state.config.memory)


@router.patch("/settings/memory/prompts")
async def save_memory_prompts(request: Request, body: MemoryPromptsPatch):
    config = request.app.state.config
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        return memory_prompt_settings(config.memory)

    yaml, data = _load_yaml()
    data = data or {}
    memory = data.setdefault("memory", {})
    prompts = memory_prompt_settings(memory)["overrides"]
    prompts.update(updates)
    overrides = {key: value for key, value in prompts.items() if value and value.strip()}
    if overrides:
        memory["task_prompts"] = overrides
    else:
        memory.pop("task_prompts", None)
    _save_yaml(yaml, data)

    # Managers read task prompts from the live global config at request time.
    config.memory = {**config.memory, "task_prompts": overrides}
    return memory_prompt_settings(config.memory)


class MemoryConfigBody(BaseModel):
    enabled: bool = False
    vector_enabled: bool = False
    extraction_frequency: int = 5
    extraction_weight_threshold: float = 0.5  # 自动抽取：weight 大于此值才采纳
    max_facts_in_prompt: int = 8
    max_history_turns: int = 20
    reflection_history_enabled: bool = False
    day_summary_enabled: bool = False
    day_summary_max_messages: int = 100      # 日摘要单批最多消息数
    day_summary_max_conv_chars: int = 12000  # 对话内容最大字符数
    rolling_summary_enabled: bool = False        # 会话内滚动摘要
    rolling_summary_interval_turns: int = 60     # 每积压多少用户轮次触发一次压缩
    rolling_summary_keep_turns: int = 60         # 最近多少轮保持原文
    rolling_summary_max_chars: int = 800         # 摘要目标字符数
    # 检索槽位配额
    recent_fact_quota: int = 3
    memory_v2_enabled: bool = False
    recall_feedback: bool = True
    recall_budget: int = Field(default=384, ge=96, le=4096, strict=True)
    semantic_fact_quota: int = 2
    recent_days: int = 3
    semantic_distance: float = 0.45
    vector_dedup_distance_threshold: float = 0.1  # 写入向量时：距离<此值视为「几乎相同」删旧写新
    daily_run_at_hour: int = 0
    daily_run_at_minute: int = 5
    daily_forgetting_enabled: bool = False
    daily_curation_enabled: Optional[bool] = None
    curation_interval_days: Optional[int] = Field(default=None, ge=1, le=30, strict=True)
    curation_run_at_hour: Optional[int] = Field(default=None, ge=0, le=23, strict=True)
    curation_run_at_minute: Optional[int] = Field(default=None, ge=0, le=59, strict=True)
    curation_active_limit: int = Field(default=DEFAULT_CURATION_ACTIVE_LIMIT, ge=1, le=1_000_000, strict=True)
    curation_batch_size: int = Field(default=DEFAULT_CURATION_BATCH_SIZE, ge=1, le=MAX_CURATION_BATCH_SIZE, strict=True)
    daily_decay_factor: float = 0.998
    daily_decay_min_weight: float = 0.1
    daily_reinforcement_enabled: bool = False
    daily_consolidation_enabled: bool = False
    daily_consolidation_after_days: int = 30
    daily_consolidation_weight_below: float = 0.3
    daily_consolidation_batch_max: int = 15


@router.post("/settings/memory")
async def save_memory_config(request: Request, body: MemoryConfigBody):
    """持久化全局记忆配置到 app.yaml 并热重载。"""
    config = request.app.state.config
    revision = request.headers.getlist("X-Memory-Settings")
    if revision and revision != [v3_settings.shared_revision(config.memory)]:
        raise HTTPException(409, "Refresh memory settings")

    y, data = _load_yaml()
    if not isinstance(data.get("memory"), dict):
        data["memory"] = {}
    m = data["memory"]
    bounds = {
        "extraction_weight_threshold": (0.0, 1.0),
        "max_history_turns": (1, 200),
        "day_summary_max_messages": (10, 500),
        "day_summary_max_conv_chars": (2_000, 100_000),
        "rolling_summary_interval_turns": (5, 200),
        "rolling_summary_keep_turns": (10, 200),
        "rolling_summary_max_chars": (200, 4000),
        "vector_dedup_distance_threshold": (0.01, 0.5),
        "daily_run_at_hour": (0, 23),
        "daily_run_at_minute": (0, 59),
        "daily_decay_factor": (0.9, 1.0),
        "daily_decay_min_weight": (0.0, 1.0),
        "daily_consolidation_after_days": (7, 365),
        "daily_consolidation_weight_below": (0.0, 1.0),
        "daily_consolidation_batch_max": (5, 30),
    }
    for key, value in body.model_dump(exclude_unset=True).items():
        if value is None:
            if key in {"curation_interval_days", "curation_run_at_hour", "curation_run_at_minute"}:
                m.pop(key, None)
            continue
        if key in bounds:
            low, high = bounds[key]
            value = max(low, min(high, value))
        m[key] = value
    v3_settings.save_global(request, y, data)
    return JSONResponse({"ok": True}, headers={"X-Memory-Settings": v3_settings.shared_revision(m)})


# ─────────────────────────────────────────────────────────────────────────────
# Embedding Model Settings (standalone tab)
# ─────────────────────────────────────────────────────────────────────────────

def _public_embedding_fields(embedding: dict) -> dict:
    hidden = {"api_key", "gemini_api_key", EMBEDDING_KEY_MANAGED, "_legacy_key_endpoint", "_key_resolved"}
    return {key: value for key, value in embedding.items() if key not in hidden}


@router.get("/settings/embedding")
async def get_embedding_config(request: Request):
    """返回 embedding 配置。"""
    config = request.app.state.config
    mem = config.get_memory_config()
    emb = mem.get("embedding", {})
    return {
        "provider":    emb.get("provider", "gemini"),
        "model":       emb.get("model") or emb.get("gemini_model", "gemini-embedding-001"),
        "base_url":    emb.get("base_url") or (
            emb.get("gemini_base_url", "") if emb.get("provider", "gemini") == "gemini" else ""
        ),
        "has_key":     bool(resolve_embedding_api_key(emb)),
        "local_model": emb.get("local_model", "all-MiniLM-L6-v2"),
        "device":      emb.get("device", "auto"),
        "offline":     emb.get("offline", False),
    }


class EmbeddingConfigBody(BaseModel):
    provider:    str  = "gemini"
    model:       str  = "gemini-embedding-001"
    base_url:    str  = ""
    api_key:     str  = ""
    local_model: str  = "all-MiniLM-L6-v2"
    device:      str  = "auto"
    offline:     bool = False


def _embedding_form_credentials(saved: dict, provider: str, base_url: str, raw_key: str) -> tuple[dict, str]:
    if provider not in ("gemini", "openai_compat", "local"):
        raise HTTPException(400, detail={"code": "invalid_embedding_provider"})
    _validate_env_value(raw_key)
    if _has_control(base_url):
        raise HTTPException(400, detail={"code": "invalid_embedding_endpoint"})
    base_url = base_url.strip()
    target = {"provider": provider, "base_url": base_url if provider != "local" else ""}
    if provider == "local":
        return target, ""

    endpoint = embedding_endpoint(target)
    try:
        url = urlsplit(endpoint[1])
        if (url.scheme not in ("http", "https") or not url.hostname
                or url.username is not None or url.query or url.fragment or url.port == 0
                or any(c.isspace() or c == "\\" for c in endpoint[1])):
            raise ValueError("Invalid embedding URL")
    except ValueError:
        raise HTTPException(400, detail={"code": "invalid_embedding_endpoint"}) from None

    key = raw_key.strip()
    if key:
        return target, key
    same_endpoint = endpoint == embedding_endpoint(saved)
    if not same_endpoint and (
        provider == "gemini" or (
            not raw_key and (
                resolve_embedding_api_key(saved) or embedding_credential_values(saved).get(EMBEDDING_KEY_ENV)
            )
        )
    ):
        raise HTTPException(400, detail={"code": "embedding_key_required",
                                        "message": "Enter an API key for the new embedding endpoint."})
    if same_endpoint and not raw_key:
        return target, resolve_embedding_api_key(saved)
    return target, resolve_embedding_api_key(target, use_saved=False)


@router.post("/settings/embedding")
async def save_embedding_config(request: Request, body: EmbeddingConfigBody):
    """持久化 embedding 配置到 app.yaml，API key 写 .env。"""
    config = request.app.state.config
    previous = config.get_memory_config()["embedding"]
    target, _ = _embedding_form_credentials(previous, body.provider, body.base_url, body.api_key)
    y, data = _load_yaml()
    if "memory" not in data:
        data["memory"] = {}
    if "embedding" not in data["memory"]:
        data["memory"]["embedding"] = {}
    emb = data["memory"]["embedding"]
    emb.pop("gemini_base_url", None)
    emb.pop("gemini_api_key", None)
    emb["provider"]    = body.provider
    emb["model"]       = body.model
    emb["gemini_model"] = body.model   # backward compat
    emb["base_url"]    = target["base_url"]
    emb["api_key"]     = ""            # never store in yaml
    emb[EMBEDDING_KEY_MANAGED] = True
    emb["local_model"] = body.local_model
    emb["device"]      = body.device
    emb["offline"]     = body.offline
    updates = {}
    supplied_key = body.api_key.strip()
    if supplied_key and body.provider != "local":
        updates = {EMBEDDING_KEY_ENV: supplied_key, EMBEDDING_ENDPOINT_ENV: embedding_key_binding(target, supplied_key)}
    elif body.api_key and not supplied_key:
        # Preserve the legacy "one space clears the dedicated key" behavior.
        updates = {EMBEDDING_KEY_ENV: "", EMBEDDING_ENDPOINT_ENV: ""}
    elif previous.get(EMBEDDING_KEY_MANAGED) is not True:
        # Migrate inline keys and bind old unscoped .env keys to the endpoint
        # they already served, including when switching to local.
        if key := resolve_dedicated_embedding_key(previous):
            updates = {EMBEDDING_KEY_ENV: key, EMBEDDING_ENDPOINT_ENV: embedding_key_binding(previous, key)}
    _save_yaml_with_credentials(y, data, updates)

    # Hot-reload
    config.memory["embedding"] = dict(emb)
    bind_legacy_embedding_config(config.memory["embedding"])
    # Invalidate MemoryManagers
    managers = getattr(request.app.state, "memory_managers", None)
    if managers:
        managers.clear()
    logger.info("[settings] embedding 配置已保存 provider=%s model=%s", body.provider, body.model)
    return {"ok": True}


class TestEmbeddingBody(BaseModel):
    """请求体：当前表单的 embedding 配置，用于测试不落库。"""
    provider: str = "gemini"
    model: str = "gemini-embedding-001"
    gemini_model: str = "gemini-embedding-001"  # backward compat
    base_url: str = ""
    api_key: str = ""
    local_model: str = "all-MiniLM-L6-v2"
    offline: bool = False
    device: Optional[str] = None


def _embedding_test_error_hint(exc: Exception) -> str:
    """打包版常见问题：torch 缺失 / 损坏，或移动安装目录后 user_packages 内 transformers 残缺。"""
    msg = str(exc)
    low = msg.lower()
    if "pretrainedmodel" not in low and "could not import module" not in low:
        return msg

    # Check whether torch is the missing piece — most common cause.
    try:
        import torch  # type: ignore[import]  # noqa: F401
        torch_ok = True
    except Exception:
        torch_ok = False

    if not torch_ok:
        return (
            "本地 embedding 无法初始化：torch 不可用。\n\n"
            "sentence-transformers 需要 PyTorch 才能加载 transformer 模型。\n"
            "请在「启动器」或「设置 → 入门 → Qwen3-TTS」中安装 PyTorch（CPU 或 GPU 版均可），"
            "重启应用后再重新测试 embedding。"
        )

    if not getattr(sys, "frozen", False):
        return msg
    root = get_project_root()
    return (
        f"{msg}\n\n"
        "[打包版提示] transformers / sentence_transformers 加载异常。"
        "若最近移动/复制过安装目录或升级过 PyTorch，请关闭应用后删除 user_packages 下的 "
        "transformers、sentence_transformers 相关目录（及对应 *.dist-info），"
        "再在入门向导中重新安装「向量记忆」依赖。\n"
        f"app root: {root!r}"
    )


def _run_embedding_test(config: dict) -> tuple:
    """同步执行：创建 EmbeddingProvider 并 embed 一句测试文本。返回 (ok, latency_ms, error)。"""
    from src.memory.embedding import EmbeddingProvider, _ensure_pretrained_model_on_transformers, _torch_importable

    # Local embedding requires torch. Fail fast with an actionable message instead of
    # the cryptic "Could not import module 'PreTrainedModel'" that comes from
    # sentence_transformers when torch is absent or broken in user_packages.
    if config.get("provider") == "local" and not _torch_importable():
        return (
            False, 0.0,
            "本地 embedding 需要 PyTorch。"
            "当前 torch 不可用（未安装或安装失败）。"
            "请先在「启动器」或「设置 → 入门 → Qwen3-TTS」中安装 PyTorch（CPU 或 GPU 版均可），"
            "再重新测试 embedding。",
        )

    _ensure_pretrained_model_on_transformers()
    try:
        provider = EmbeddingProvider(config)
        if not provider.is_available():
            return False, 0.0, "无可用 embedding 后端"
        t0 = time.perf_counter()
        vecs = provider.embed(["test"])
        latency_ms = (time.perf_counter() - t0) * 1000
        if vecs is None:
            return False, 0.0, "embed 返回空"
        return True, latency_ms, None
    except Exception as e:
        logger.warning("[settings] embedding 测试失败: %s", e, exc_info=True)
        return False, 0.0, _embedding_test_error_hint(e)


# embedding 测试最长等待时间（秒），超时后返回错误，避免永远「正在测试」
_EMBED_TEST_TIMEOUT = 30.0


@router.post("/settings/embedding/test")
@router.post("/settings/memory/test-embedding")  # backward compat
async def test_embedding(request: Request, body: TestEmbeddingBody):
    """用当前表单的 embedding 配置测试是否可用并返回耗时（不写入配置）。"""
    mem = request.app.state.config.get_memory_config()
    emb_default = mem.get("embedding", {})
    target, api_key = _embedding_form_credentials(emb_default, body.provider, body.base_url, body.api_key)
    model = body.model if "model" in body.model_fields_set else body.gemini_model
    config = {
        **target,
        "model":       model or body.gemini_model,
        "api_key":     api_key,
        "_key_resolved": True,
        "local_model": body.local_model,
        "offline":     body.offline,
        "device":      body.device or emb_default.get("device", "auto"),
    }
    try:
        ok, latency_ms, err = await asyncio.wait_for(
            asyncio.to_thread(_run_embedding_test, config),
            timeout=_EMBED_TEST_TIMEOUT,
        )
    except asyncio.TimeoutError:
        return JSONResponse(status_code=504, content={"ok": False, "error": f"请求超时（{int(_EMBED_TEST_TIMEOUT)} 秒），请检查网络或 API"})
    if ok:
        return {"ok": True, "latency_ms": round(latency_ms, 1)}
    return JSONResponse(status_code=503, content={"ok": False, "error": err or "未知错误"})


class ProfileMemoryConfigBody(BaseModel):
    enabled: Optional[bool] = None
    vector_enabled: Optional[bool] = None
    extraction_frequency: Optional[int] = None
    extraction_weight_threshold: Optional[float] = None
    max_facts_in_prompt: Optional[int] = None
    max_history_turns: Optional[int] = None
    reflection_history_enabled: Optional[bool] = None
    day_summary_enabled: Optional[bool] = None
    rolling_summary_enabled: Optional[bool] = None
    extraction_llm_preset: Optional[str] = None
    # 检索槽位配额（人格级可覆盖全局）
    recent_fact_quota: Optional[int] = None
    memory_v2_enabled: Optional[bool] = None
    recall_feedback: Optional[bool] = None
    recall_budget: Optional[int] = Field(default=None, ge=96, le=4096, strict=True)
    semantic_fact_quota: Optional[int] = None
    recent_days: Optional[int] = None
    semantic_distance: Optional[float] = None
    vector_dedup_distance_threshold: Optional[float] = None
    # 群聊近期合并进单聊 history
    group_chat_self_recap_max_utterances_per_group: Optional[int] = None
    group_chat_self_recap_max_groups: Optional[int] = None
    group_chat_merge_into_history: Optional[bool] = None
    merged_history_max_messages: Optional[int] = None
    # 每日遗忘（只跑已加载且昨日有对话）
    daily_forgetting_enabled: Optional[bool] = None
    daily_curation_enabled: Optional[bool] = None
    curation_interval_days: Optional[int] = Field(default=None, ge=1, le=30, strict=True)
    curation_run_at_hour: Optional[int] = Field(default=None, ge=0, le=23, strict=True)
    curation_run_at_minute: Optional[int] = Field(default=None, ge=0, le=59, strict=True)
    curation_active_limit: Optional[int] = Field(default=None, ge=1, le=1_000_000, strict=True)
    curation_batch_size: Optional[int] = Field(default=None, ge=1, le=MAX_CURATION_BATCH_SIZE, strict=True)
    daily_decay_factor: Optional[float] = None
    daily_decay_min_weight: Optional[float] = None
    daily_reinforcement_enabled: Optional[bool] = None
    daily_consolidation_enabled: Optional[bool] = None
    daily_consolidation_after_days: Optional[int] = None
    daily_consolidation_weight_below: Optional[float] = None
    daily_consolidation_batch_max: Optional[int] = None


# ─────────────────────────────────────────────────────────────────────────────
# Reflection / ASE / VLM config
# ─────────────────────────────────────────────────────────────────────────────

_ASE_MODE_DEFAULTS = {
    "low":    {"check_interval": 600, "min_silent_seconds": 900,  "urgency_threshold": 0.55, "min_interval": 1800, "max_per_24h": 5,  "max_consecutive_without_response": 3},
    "medium": {"check_interval": 300, "min_silent_seconds": 300,  "urgency_threshold": 0.35, "min_interval": 600,  "max_per_24h": 15, "max_consecutive_without_response": 5},
    "high":   {"check_interval": 120, "min_silent_seconds": 180,  "urgency_threshold": 0.25, "min_interval": 240,  "max_per_24h": 30, "max_consecutive_without_response": 10},
    "game":   {"check_interval": 60,  "min_silent_seconds": 90,   "urgency_threshold": 0.40, "min_interval": 120,  "max_per_24h": 40, "max_consecutive_without_response": 0},
    "focus":  {"check_interval": 600, "min_silent_seconds": 1200, "urgency_threshold": 0.70, "min_interval": 1800, "max_per_24h": 3,  "max_consecutive_without_response": 2},
}


@router.get("/settings/reflection")
async def get_reflection_config(request: Request):
    """Return current reflection, ASE and VLM settings."""
    config = request.app.state.config
    ref  = config.get_reflection_config()
    ase  = config.get_ase_config()
    vlm  = config.get_vlm_config()
    td   = config.get_topic_discovery_config()
    sec_ref = config.secondary_models.get("reflection", {})

    # Build per-mode params merging YAML values over defaults
    yaml_modes = ase.get("modes", {})
    ase_modes = {}
    for mode_name, defaults in _ASE_MODE_DEFAULTS.items():
        yaml_m = yaml_modes.get(mode_name, {})
        m = dict(defaults)
        for key in ("check_interval", "min_silent_seconds", "urgency_threshold",
                    "min_interval", "max_per_24h"):
            if key in yaml_m:
                m[key] = yaml_m[key]
        # max_consecutive: absent/null in YAML → 0 (unlimited) in UI
        raw_mc = yaml_m.get("max_consecutive_without_response")
        if raw_mc is None:
            m["max_consecutive_without_response"] = defaults.get("max_consecutive_without_response", 0)
        else:
            m["max_consecutive_without_response"] = int(raw_mc)
        # extra_behavior: user override (empty = use locale default from ase.yaml)
        msg_cfg = yaml_m.get("message_config") or {}
        m["extra_behavior"] = (msg_cfg.get("extra_behavior") or "").strip()
        ase_modes[mode_name] = m

    return {
        # Reflection engine
        "reflection_enabled":         ref.get("enabled", True),
        "reflection_interval":        ref.get("interval_seconds", 180),
        "reflection_interval_min":    ref.get("interval_min_seconds", 20),
        "reflection_interval_max":    ref.get("interval_max_seconds", 1800),
        "reflection_retry":           ref.get("retry_seconds", 60),
        "reflection_recent_turns":             ref.get("recent_turns", 10),
        "reflection_recent_dialogue_max_turns": ref.get("recent_dialogue_max_turns", 8),
        "reflection_ttl":                    ref.get("state_ttl_seconds", 600),
        "reflection_idle_throttle_after":    ref.get("idle_throttle_after_seconds", 900),
        "reflection_idle_interval":          ref.get("idle_interval_seconds", 600),
        "reflection_model_enabled":          sec_ref.get("enabled", True),
        "reflection_primary_preset":  sec_ref.get("primary_preset", ""),
        "reflection_fallback_preset": sec_ref.get("fallback_preset", ""),
        "reflection_temperature":         sec_ref.get("gen_params", {}).get("temperature"),
        "reflection_top_p":               sec_ref.get("gen_params", {}).get("top_p"),
        "reflection_presence_penalty":    sec_ref.get("gen_params", {}).get("presence_penalty"),
        "reflection_frequency_penalty":   sec_ref.get("gen_params", {}).get("frequency_penalty"),
        "reflection_max_tokens":          sec_ref.get("gen_params", {}).get("max_tokens"),
        # ASE
        "ase_enabled":  ase.get("enabled", True),
        "ase_mode":     ase.get("mode", "medium"),
        "ase_vlm_mode": ase.get("vlm_mode", "random"),
        "ase_modes":    ase_modes,
        # VLM
        "vlm_enabled":          vlm.get("enabled", False),
        "vlm_model_preset":     vlm.get("model_preset", ""),
        "vlm_for_reflection": vlm.get("for_reflection", False),
        "screen_cooldown_minutes": vlm.get("screen_cooldown_minutes", 5),
        "screen_ttl_minutes": vlm.get("screen_ttl_minutes", 20),
        "screen_hourly_limit": vlm.get("screen_hourly_limit", 8),
        "screen_exclusions": vlm.get("screen_exclusions", ""),
        "vlm_ase_wait_seconds": vlm.get("ase_wait_seconds", 3),
        # Topic discovery（主动话题发现）
        "topic_discovery": {
            "enabled":            td.get("enabled", True),
            "candidate_cap":      td.get("candidate_cap", 8),
            "recent_used_window": td.get("recent_used_window", 10),
            "chosen_topic_ttl":   td.get("chosen_topic_ttl", 1800),
            "sources":            td.get("sources", {}),
        },
    }


class ReflectionConfigBody(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def legacy_screenshot_policy(cls, data):
        # Accept an old client disabling screenshots without advertising the old field.
        if isinstance(data, dict) and data.get("vlm_for_ase") is False:
            return {**data, "ase_vlm_mode": "never"}
        return data

    # Reflection engine
    reflection_enabled:         bool  = True
    reflection_interval:        int   = 180
    reflection_interval_min:    int   = 20
    reflection_interval_max:    int   = 1800
    reflection_retry:           int   = 60
    reflection_recent_turns:              int   = 10
    reflection_recent_dialogue_max_turns: int   = 8
    reflection_ttl:                       int   = 600
    reflection_idle_throttle_after: int   = 900
    reflection_idle_interval:       int   = 600
    reflection_model_enabled:       bool  = True
    reflection_primary_preset:  str   = ""
    reflection_fallback_preset: str   = ""
    reflection_temperature:         Optional[float] = None
    reflection_top_p:               Optional[float] = None
    reflection_presence_penalty:    Optional[float] = None
    reflection_frequency_penalty:   Optional[float] = None
    reflection_max_tokens:          Optional[int]   = Field(default=None, gt=0)
    # ASE
    ase_enabled:  bool = True
    ase_mode:     str  = "medium"
    ase_vlm_mode: Optional[Literal["never", "random", "always"]] = None
    ase_modes:    Optional[Dict[str, Any]] = None   # per-mode param overrides
    # VLM
    vlm_enabled:          bool = False
    vlm_model_preset:     str  = ""
    vlm_ase_wait_seconds: int  = 3
    vlm_for_reflection: Optional[bool] = Field(default=None, strict=True)
    screen_cooldown_minutes: Optional[int] = Field(default=None, ge=1, le=60)
    screen_ttl_minutes: Optional[int] = Field(default=None, ge=1, le=180)
    screen_hourly_limit: Optional[int] = Field(default=None, ge=1, le=60)
    screen_exclusions: Optional[str] = Field(default=None, max_length=2000)
    # Topic discovery（主动话题发现）—— 整块可选，前端不传则不改动
    topic_discovery:      Optional[Dict[str, Any]] = None


class CaptureMode(BaseModel):
    mode: Literal["off", "smart", "random", "always"]


@router.patch("/settings/reflection/screen")
async def set_capture_mode(request: Request, body: CaptureMode):
    """Change only the global capture mode, never stale copies of other settings."""
    from src.api.agent import same_origin
    from src.core.screen_observation import screen_mode
    same_origin(request)
    config = request.app.state.config
    y, data = _load_yaml()
    vlm = data.setdefault("vlm", {})
    ase = data.setdefault("ase", {})
    previous = screen_mode(request.app)
    if previous == "legacy":
        previous = config.get_ase_config()["vlm_mode"]
    if body.mode != "off" and (not vlm.get("enabled") or previous != "off"):
        raise HTTPException(409, "Check the current screen settings")
    vlm["for_reflection"] = body.mode == "smart"
    ase["vlm_mode"] = body.mode if body.mode in ("always", "random") else "never"
    vlm.pop("for_ase", None)
    _save_yaml(y, data)
    config.vlm, config.ase = dict(vlm), dict(ase)
    service = getattr(request.app.state, "screen_observer", None)
    if service:
        service.reset()
    return {"mode": screen_mode(request.app), "previous": previous}


@router.post("/settings/reflection")
async def save_reflection_config(request: Request, body: ReflectionConfigBody):
    """Persist reflection/ASE/VLM config to app.yaml and hot-reload."""
    config = request.app.state.config
    source_updates = (body.topic_discovery or {}).get("sources")
    if isinstance(source_updates, dict):
        web = source_updates.get("web_research")
        if isinstance(web, dict) and "enabled" in web and type(web["enabled"]) is not bool:
            raise HTTPException(status_code=422, detail="Web research enabled must be a boolean")

    y, data = _load_yaml()

    # ── reflection section ─────────────────────────────────────────────────
    ref = data.setdefault("reflection", {})
    ref["enabled"]                     = body.reflection_enabled
    ref["interval_seconds"]            = body.reflection_interval
    ref["interval_min_seconds"]        = body.reflection_interval_min
    ref["interval_max_seconds"]        = body.reflection_interval_max
    ref["retry_seconds"]               = body.reflection_retry
    ref["recent_turns"]                   = body.reflection_recent_turns
    ref["recent_dialogue_max_turns"]      = body.reflection_recent_dialogue_max_turns
    ref["state_ttl_seconds"]              = body.reflection_ttl
    ref["idle_throttle_after_seconds"] = body.reflection_idle_throttle_after
    ref["idle_interval_seconds"]       = body.reflection_idle_interval

    # secondary_models.reflection
    sec = data.setdefault("secondary_models", {})
    sec_ref = sec.setdefault("reflection", {})
    sec_ref["enabled"]         = body.reflection_model_enabled
    sec_ref["primary_preset"]  = body.reflection_primary_preset
    sec_ref["fallback_preset"] = body.reflection_fallback_preset
    gp = sec_ref.setdefault("gen_params", {})
    for key in ("temperature", "top_p", "presence_penalty", "frequency_penalty", "max_tokens"):
        field = f"reflection_{key}"
        if field not in body.model_fields_set:
            continue
        value = getattr(body, field)
        if value is None:
            gp.pop(key, None)
        else:
            gp[key] = value

    # ── ase section ────────────────────────────────────────────────────────
    ase = data.setdefault("ase", {})
    ase["enabled"]  = body.ase_enabled
    ase["mode"]     = body.ase_mode

    # Per-mode params (only update the 6 tunable keys; preserve message_config etc.)
    if body.ase_modes:
        existing_modes = ase.setdefault("modes", {})
        _tunable = ("check_interval", "min_silent_seconds", "urgency_threshold",
                    "min_interval", "max_per_24h")
        for mode_name, mp in body.ase_modes.items():
            m = existing_modes.setdefault(mode_name, {})
            for key in _tunable:
                if key in mp:
                    m[key] = mp[key]
            # max_consecutive: 0 in UI → remove key (unlimited); >0 → set it
            mc = mp.get("max_consecutive_without_response")
            if mc is not None:
                if int(mc) == 0:
                    m.pop("max_consecutive_without_response", None)
                else:
                    m["max_consecutive_without_response"] = int(mc)
            # extra_behavior: save into message_config; empty string = use locale default
            if "extra_behavior" in mp:
                msg_cfg = m.setdefault("message_config", {})
                msg_cfg["extra_behavior"] = (mp["extra_behavior"] or "").strip()

    # ── vlm section ────────────────────────────────────────────────────────
    vlm = data.setdefault("vlm", {})
    vlm["enabled"]           = body.vlm_enabled
    vlm["model_preset"]      = body.vlm_model_preset
    if body.ase_vlm_mode is not None and not (
            body.vlm_for_reflection if body.vlm_for_reflection is not None else vlm.get("for_reflection")):
        ase["vlm_mode"] = body.ase_vlm_mode
        vlm.pop("for_ase", None)
    vlm["ase_wait_seconds"]  = body.vlm_ase_wait_seconds
    if body.vlm_for_reflection is not None:
        vlm["for_reflection"] = body.vlm_for_reflection
    for key in ("screen_cooldown_minutes", "screen_ttl_minutes", "screen_hourly_limit", "screen_exclusions"):
        if getattr(body, key) is not None:
            vlm[key] = getattr(body, key)

    # ── topic_discovery section（主动话题发现）─────────────────────────────
    td = data.setdefault("topic_discovery", {})
    if body.topic_discovery is not None:
        bt = body.topic_discovery
        for key, caster in (("enabled", bool), ("candidate_cap", int),
                            ("recent_used_window", int), ("chosen_topic_ttl", int)):
            if key in bt and bt[key] is not None:
                td[key] = caster(bt[key])
        if isinstance(source_updates, dict):
            td_sources = td.setdefault("sources", {})
            for sid, fields in config.get_topic_discovery_config()["sources"].items():
                sval = source_updates.get(sid)
                if isinstance(sval, dict):
                    td_sources.setdefault(sid, {}).update({key: sval[key] for key in fields if key in sval})

    _save_yaml(y, data)

    # ── Hot-reload ─────────────────────────────────────────────────────────
    config.reflection = dict(ref)
    observation = getattr(request.app.state, "screen_observer", None)
    if observation and (dict(vlm) != config.vlm or ase.get("vlm_mode") != config.ase.get("vlm_mode")):
        observation.reset()
    config.ase        = dict(ase)
    config.vlm        = dict(vlm)
    config.topic_discovery = dict(td)
    config.secondary_models["reflection"] = dict(sec_ref)

    # ── 引擎启停：UI 开关改变时，无需重启服务器即可生效 ────────────────────
    # ReflectionEngine：task 不存在或已结束时才 start，避免重复创建
    refl_engine = getattr(request.app.state, "reflection_engine", None)
    if refl_engine is not None:
        task_alive = refl_engine._task and not refl_engine._task.done()
        if body.reflection_enabled and not task_alive:
            asyncio.create_task(refl_engine.start())
            logger.info("[settings] ReflectionEngine started via UI toggle")

    # AseEngine：start() 内部会为各 session 创建 loop，已有的不重复创建
    ase_engine = getattr(request.app.state, "ase_engine", None)
    if ase_engine is not None:
        any_task_alive = any(
            not t.done() for t in ase_engine._tasks.values()
        )
        if body.ase_enabled and not any_task_alive:
            asyncio.create_task(ase_engine.start())
            logger.info("[settings] AseEngine started via UI toggle")

    logger.info("[settings] reflection/ASE/VLM config saved")
    return {"ok": True}


@router.get("/profiles/{profile_id}/memory_config")
async def get_profile_memory_config(profile_id: str, request: Request):
    """返回 profile 级别的记忆配置覆盖项。"""
    with v3_settings.profile_guard(request, profile_id) as (version, card, _):
        memory = profile_memory_settings(card.get("memory_config"))
        return JSONResponse({"memory_config": memory}, headers={
            "Cache-Control": "no-store", "X-Memory-Engine": version.engine,
            **({v3_settings.HEADER: v3_settings.version_key(version)} if version.profile_instance else {}),
        })


@router.put("/profiles/{profile_id}/memory_config")
async def save_profile_memory_config(profile_id: str, body: ProfileMemoryConfigBody,
                                     request: Request):
    """更新 profile 级别记忆配置，触发 MemoryManager 热重建。"""
    with v3_settings.profile_guard(request, profile_id, write=True) as (version, card, _):
        if version.engine == "v3" and body.model_fields_set.intersection(
                {*v3_settings.DEFAULTS, "memory_v2_enabled"}):
            raise HTTPException(409, "Use versioned memory settings")
        if not version.profile_instance:
            card["memory_config"] = profile_memory_settings(card.get("memory_config"))
        _save_profile_memory_fields(profile_id, card, body, request)
        return JSONResponse({"ok": True}, headers={v3_settings.HEADER: v3_settings.version_key(version)})


def _save_profile_memory_fields(profile_id, card, body, request):
    path = Path(_PROFILES_DIR) / f"{profile_id}.json"
    mc = card.setdefault("memory_config", {})
    merged_before = mc.get("group_chat_merge_into_history") is not False
    updates = body.model_dump(exclude_unset=True)
    for key, value in updates.items():
        if value is None:
            mc.pop(key, None)
        else:
            mc[key] = value
    if mc.get("max_history_turns") is not None:
        mc["max_history_turns"] = max(1, min(200, int(mc["max_history_turns"])))
    if mc.get("extraction_weight_threshold") is not None:
        mc["extraction_weight_threshold"] = max(0.0, min(1.0, float(mc["extraction_weight_threshold"])))
    if mc.get("vector_dedup_distance_threshold") is not None:
        mc["vector_dedup_distance_threshold"] = max(0.01, min(0.5, float(mc["vector_dedup_distance_threshold"])))
    if mc.get("group_chat_self_recap_max_utterances_per_group") is not None:
        mc["group_chat_self_recap_max_utterances_per_group"] = max(1, min(100, int(mc["group_chat_self_recap_max_utterances_per_group"])))
    if mc.get("group_chat_self_recap_max_groups") is not None:
        mc["group_chat_self_recap_max_groups"] = max(1, min(20, int(mc["group_chat_self_recap_max_groups"])))
    if mc.get("merged_history_max_messages") is not None:
        mc["merged_history_max_messages"] = max(2, min(500, int(mc["merged_history_max_messages"])))

    if merged_before != (mc.get("group_chat_merge_into_history") is not False):
        from src.memory.source_policy import SourcePolicy
        SourcePolicy(os.path.join(_PROFILES_DIR, profile_id)).merge_changed()

    v3_settings._write_card(path, card)

    # 热重建：销毁旧 MemoryManager，下次 /chat 会懒创建新的
    managers = getattr(request.app.state, "memory_managers", {})
    if profile_id in managers:
        del managers[profile_id]
        logger.info("[settings_ext] MemoryManager 热重建 profile=%s", profile_id)

    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────────
# Special dates (重要日期) — per-profile
# ─────────────────────────────────────────────────────────────────────────────

class SpecialDateEntry(BaseModel):
    date: str   # "MM-DD"
    label: str  # e.g. "生日"

    @field_validator("date")
    @classmethod
    def normalize_date(cls, value):
        return annual_date(value)

class SpecialDatesBody(BaseModel):
    dates: List[SpecialDateEntry]


@router.get("/profiles/{profile_id}/special_dates")
async def get_special_dates(profile_id: str):
    """返回 profile 的重要日期列表。"""
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    dates = card.get("special_dates", [])
    for entry in dates:
        try:
            entry["date"] = annual_date(entry.get("date") or "")
        except ValueError:
            entry["invalid"] = True
    return {"dates": dates}


@router.put("/profiles/{profile_id}/special_dates")
async def set_special_dates(profile_id: str, body: SpecialDatesBody):
    """覆盖保存 profile 的重要日期列表（原子写入）。"""
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")

    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)

    card["special_dates"] = [e.model_dump() for e in body.dates]

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

    logger.info("[settings_ext] special_dates saved profile=%s count=%d",
                profile_id, len(body.dates))
    return {"ok": True}


# ── Persona Evolution ─────────────────────────────────────────────────────────

@router.get("/profiles/{profile_id}/persona_evolution")
async def get_persona_evolution(profile_id: str):
    """返回当前人格演化状态：原件、演化版、core_anchor、距下次演化轮数。"""
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    storage_root = os.path.join(_PROFILES_DIR, profile_id)
    from src.core.persona_evolution import get_changelog

    # 距下次演化：统计自上次演化（evolved_at）以来的 AI 回复数（与 chat.py 触发口径一致）
    evolved = card.get("persona_evolved") or {}
    interval = int(evolved.get("min_interval_turns", 200))
    last_ts = float(evolved.get("evolved_at") or 0)
    turns_since = 0
    try:
        from src.memory.conversation_store import ConversationStore
        turns_since = ConversationStore(storage_root, max_turns=0).count_user_messages_since(last_ts)
    except Exception:
        pass
    turns_until_next = max(0, interval - turns_since) if interval > 0 else 0

    return {
        "base_prompt_original": card.get("base_prompt", ""),
        "style_constraint_original": card.get("style_constraint", ""),
        "persona_evolved": evolved,
        "changelog": get_changelog(storage_root),
        "turn_counter": turns_since,
        "turns_until_next": turns_until_next,
    }


class PersonaEvolutionAnchorBody(BaseModel):
    preset_name: str = ""


@router.post("/profiles/{profile_id}/persona_evolution/extract_anchor")
async def extract_persona_anchor(profile_id: str, _body: PersonaEvolutionAnchorBody, request: Request):
    """（重新）提炼 core_anchor 并写入 profile.persona_evolved.core_anchor。"""
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)

    base = (card.get("base_prompt") or "").strip()
    style = (card.get("style_constraint") or "").strip()
    if len(base) < 15:
        raise HTTPException(status_code=400, detail="base_prompt too short")

    persona_name = card.get("display_name") or card.get("name") or profile_id
    app = request.app
    from src.config.profile_loader import load_profile_card, save_profile_card
    from src.core.persona_evolution import extract_anchor
    anchor = await extract_anchor(persona_name, base, style, app, profile_id=profile_id)
    if not anchor:
        raise HTTPException(status_code=500, detail="anchor extraction failed")

    # Reload before writing: a portrait refresh or an evolution may have saved the card during the call
    latest = load_profile_card(profile_id)
    if not latest:
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    evolved = latest.get("persona_evolved") or {}
    evolved["core_anchor"] = anchor
    latest["persona_evolved"] = evolved
    save_profile_card(profile_id, latest)

    return {"ok": True, "core_anchor": anchor}


class PersonaEvolutionSaveBody(BaseModel):
    """前端手动编辑后保存演化版本和/或 anchor。"""
    core_anchor: Optional[str] = None
    base_prompt: Optional[str] = None
    style_constraint: Optional[str] = None
    enabled: Optional[bool] = None
    min_interval_turns: Optional[int] = None
    max_evolution_facts: Optional[int] = None
    max_evolution_conv_turns: Optional[int] = None
    baseline_review_interval: Optional[int] = None


@router.put("/profiles/{profile_id}/persona_evolution")
async def save_persona_evolution(profile_id: str, body: PersonaEvolutionSaveBody):
    """保存用户手动编辑的 persona_evolved 字段（anchor / 演化版 base_prompt / style / 开关）。"""
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)

    card.setdefault("persona_evolved", {})
    if body.core_anchor is not None:
        card["persona_evolved"]["core_anchor"] = body.core_anchor.strip()
    if body.base_prompt is not None:
        card["persona_evolved"]["base_prompt"] = body.base_prompt.strip()
    if body.style_constraint is not None:
        card["persona_evolved"]["style_constraint"] = body.style_constraint.strip()
    if body.enabled is not None:
        card["persona_evolved"]["enabled"] = body.enabled
    if body.min_interval_turns is not None:
        card["persona_evolved"]["min_interval_turns"] = max(10, body.min_interval_turns)
    if body.max_evolution_facts is not None:
        card["persona_evolved"]["max_evolution_facts"] = max(5, body.max_evolution_facts)
    if body.max_evolution_conv_turns is not None:
        card["persona_evolved"]["max_evolution_conv_turns"] = max(0, body.max_evolution_conv_turns)
    if body.baseline_review_interval is not None:
        card["persona_evolved"]["baseline_review_interval"] = max(0, min(50, body.baseline_review_interval))

    with open(path, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)
    return {"ok": True}


class PersonaRollbackBody(BaseModel):
    version: int


@router.post("/profiles/{profile_id}/persona_evolution/rollback")
async def rollback_persona_evolution(profile_id: str, body: PersonaRollbackBody):
    """回滚 persona_evolved 到指定版本（base_prompt + style_constraint）。"""
    storage_root = os.path.join(_PROFILES_DIR, profile_id)
    from src.core.persona_evolution import rollback
    ok = rollback(profile_id, storage_root, body.version)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Version {body.version} not found in changelog")
    return {"ok": True}


@router.post("/profiles/{profile_id}/persona_evolution/trigger")
async def trigger_persona_evolution_manual(profile_id: str, request: Request):
    """手动触发一次人格演化。"""
    storage_root = os.path.join(_PROFILES_DIR, profile_id)
    path = os.path.join(_PROFILES_DIR, f"{profile_id}.json")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    from src.core.persona_evolution import trigger_evolution
    entry = await trigger_evolution(profile_id, storage_root, request.app)
    if entry is None:
        return {"ok": False, "reason": "evolution skipped (no facts, anchor init, or disabled)"}
    return {"ok": True, "entry": entry}


# ── User Portrait (AI-maintained user image) ─────────────────────────────────


def _portrait_paths(profile_id: str) -> tuple[str, str]:
    """Return (profile_json_path, storage_root)."""
    return (
        os.path.join(_PROFILES_DIR, f"{profile_id}.json"),
        os.path.join(_PROFILES_DIR, profile_id),
    )


@router.get("/profiles/{profile_id}/user_portrait")
async def get_user_portrait(profile_id: str):
    """读取画像当前状态 + 配置 + 元数据。"""
    path, storage_root = _portrait_paths(profile_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    portrait = card.get("user_portrait") or {}
    from src.config.profile_loader import DEFAULT_USER_PORTRAIT_CONFIG
    cfg = {**DEFAULT_USER_PORTRAIT_CONFIG, **(card.get("user_portrait_config") or {})}
    from src.core.user_portrait import (
        get_changelog,
        list_contextual_details,
        recent_context_status,
        recent_context_ttl_hours,
    )
    changelog_count = len(get_changelog(storage_root))
    address_block = portrait.get("address_forms") or {}
    return {
        "content": portrait.get("content", ""),
        "updated_at": int(portrait.get("updated_at") or 0),
        "refresh_count": int(portrait.get("refresh_count") or 0),
        "config": cfg,
        "changelog_count": changelog_count,
        "address_forms": [f for f in (address_block.get("forms") or [])
                          if isinstance(f, dict) and f.get("form")],
        # The layers sent to the chat model besides the stable portrait: recent context
        # (with its expiry, as the prompt applies it) and keyword-triggered details.
        "recent_context": recent_context_status(portrait, recent_context_ttl_hours(cfg), time.time()),
        "contextual_details": list_contextual_details(portrait),
    }


class UserPortraitAddressDeleteBody(BaseModel):
    form: str = ""
    direction: Literal["user_to_character", "character_to_user"] = "user_to_character"


@router.post("/profiles/{profile_id}/user_portrait/address_forms/delete")
async def delete_user_portrait_address_form(profile_id: str, body: UserPortraitAddressDeleteBody):
    """Stop one directional form in a legacy profile under legacy_access."""
    path, _ = _portrait_paths(profile_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    from src.core.user_portrait import delete_address_form
    return {"ok": delete_address_form(profile_id, body.form, body.direction)}


@router.post("/profiles/{profile_id}/user_portrait/recent_context/clear")
async def clear_user_portrait_recent_context(profile_id: str):
    """Clear the portrait's recent-context layer so it is no longer sent to the model."""
    path, _ = _portrait_paths(profile_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    from src.core.user_portrait import clear_recent_context
    return {"ok": clear_recent_context(profile_id)}


class UserPortraitDetailDeleteBody(BaseModel):
    summary: str = ""


@router.post("/profiles/{profile_id}/user_portrait/contextual_details/delete")
async def delete_user_portrait_contextual_detail(profile_id: str, body: UserPortraitDetailDeleteBody):
    """Delete one contextual detail, identified by its summary."""
    path, _ = _portrait_paths(profile_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    from src.core.user_portrait import delete_contextual_detail
    return {"ok": delete_contextual_detail(profile_id, body.summary)}


class UserPortraitEditBody(BaseModel):
    content: str = ""


@router.post("/profiles/{profile_id}/user_portrait/edit")
async def edit_user_portrait(profile_id: str, body: UserPortraitEditBody):
    """用户手动编辑画像（不走 LLM）。"""
    path, _ = _portrait_paths(profile_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    from src.core.user_portrait import manual_edit
    ok = manual_edit(profile_id, body.content)
    if not ok:
        raise HTTPException(status_code=500, detail="Edit failed")
    return {"ok": True}


@router.post("/profiles/{profile_id}/user_portrait/reset")
async def reset_user_portrait(profile_id: str):
    """清空 content（下次刷新从 introduction 重新长出）。"""
    path, _ = _portrait_paths(profile_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    from src.core.user_portrait import reset_portrait
    ok = reset_portrait(profile_id)
    if not ok:
        raise HTTPException(status_code=500, detail="Reset failed")
    return {"ok": True}


@router.post("/profiles/{profile_id}/user_portrait/refresh")
async def refresh_user_portrait_manual(profile_id: str, request: Request):
    """立即触发一次 LLM 画像刷新（force=True，跳过冷却与 signature 短路）。"""
    path, storage_root = _portrait_paths(profile_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    from src.core.user_portrait import trigger_portrait_refresh
    entry = await trigger_portrait_refresh(
        profile_id, storage_root, request.app, force=True, triggered_by="manual",
    )
    if entry is None:
        return {"ok": False, "reason": "refresh skipped (disabled / no input / LLM error)"}
    return {"ok": True, "entry": entry}


@router.get("/profiles/{profile_id}/user_portrait/changelog")
async def get_user_portrait_changelog(profile_id: str):
    """读取画像变更历史。"""
    _, storage_root = _portrait_paths(profile_id)
    from src.core.user_portrait import get_changelog
    return {"entries": get_changelog(storage_root)}


class UserPortraitRollbackBody(BaseModel):
    version: int


@router.post("/profiles/{profile_id}/user_portrait/rollback")
async def rollback_user_portrait(profile_id: str, body: UserPortraitRollbackBody):
    """回滚画像到指定 version 的 content_before。"""
    _, storage_root = _portrait_paths(profile_id)
    from src.core.user_portrait import rollback as portrait_rollback
    ok = portrait_rollback(profile_id, storage_root, body.version)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Version {body.version} not found in changelog")
    return {"ok": True}


class UserPortraitConfigBody(BaseModel):
    enabled: Optional[bool] = None
    auto_refresh_in_daily_job: Optional[bool] = None
    min_turns_for_burst_refresh: Optional[int] = None
    min_hours_between_refresh: Optional[int] = None
    use_day_summary_as_input: Optional[bool] = None
    use_facts_as_input: Optional[bool] = None
    max_input_conv_turns: Optional[int] = None
    address_forms_enabled: Optional[bool] = None


@router.post("/profiles/{profile_id}/user_portrait/config")
async def update_user_portrait_config(profile_id: str, body: UserPortraitConfigBody):
    """更新 user_portrait_config（partial update）。"""
    path, _ = _portrait_paths(profile_id)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Profile '{profile_id}' not found")
    with open(path, "r", encoding="utf-8") as f:
        card = json.load(f)
    cfg = card.setdefault("user_portrait_config", {})
    updates = body.model_dump(exclude_none=True)
    # 数值字段的下限保护
    if "min_turns_for_burst_refresh" in updates:
        updates["min_turns_for_burst_refresh"] = max(0, int(updates["min_turns_for_burst_refresh"]))
    if "min_hours_between_refresh" in updates:
        updates["min_hours_between_refresh"] = max(0, int(updates["min_hours_between_refresh"]))
    if "max_input_conv_turns" in updates:
        updates["max_input_conv_turns"] = max(10, int(updates["max_input_conv_turns"]))
    cfg.update(updates)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)
    return {"ok": True, "config": cfg}
