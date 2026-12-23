"""
UI preferences — lightweight key/value store persisted to config/ui_prefs.json.
Used for settings that must survive across browser sessions / different clients
(e.g. display language).  Not profile-specific.
"""
import json
import os
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from src.utils.paths import get_resource_path

router = APIRouter()

_PREFS_FILE = get_resource_path("config/ui_prefs.json")

_ALLOWED_KEYS = {"locale", "show_startup_launcher", "theme"}   # whitelist — add keys here as needed


def _read() -> dict:
    try:
        with open(_PREFS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write(data: dict) -> None:
    os.makedirs(os.path.dirname(_PREFS_FILE), exist_ok=True)
    tmp = _PREFS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _PREFS_FILE)


@router.get("/api/preferences")
async def get_preferences():
    return JSONResponse(_read(), headers={"Cache-Control": "no-store"})


@router.post("/api/preferences")
async def set_preferences(request: Request):
    body = await request.json()
    if not isinstance(body, dict) or ("locale" in body and body["locale"] not in ("zh", "en")):
        return JSONResponse({"error": "invalid_preferences"}, status_code=422)
    prefs = _read()
    for k, v in body.items():
        if k not in _ALLOWED_KEYS:
            continue
        if k == "theme" and not isinstance(v, str):
            continue
        prefs[k] = v
    _write(prefs)
    return JSONResponse(prefs)
