"""Profile editors are bound to the engine and the exact draft the user saw."""
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from src.api.agent import same_origin
from src.api.memory import _memory_registry, get_or_create_manager
from src.memory.engine import StaleEngine
from src.memory.v3 import cognition, evolve, host
from src.memory.v3.api_guard import HEADER, admit_request, require_current, inspect_version, version_key

router = APIRouter(prefix="/memory/{profile_id}/v3/cognition", tags=["memory"])
Kind = Literal["portrait", "evolution"]


async def legacy_access(request: Request, response: Response):
    """Prevent a late legacy form or background refresh crossing a trial switch."""
    route = request.scope["route"].path
    if not route.startswith(("/profiles/{profile_id}/user_portrait",
                             "/profiles/{profile_id}/persona_evolution")):
        yield
        return
    pid = request.path_params["profile_id"]
    try:
        with admit_request(request.app, pid):
            version = inspect_version(_memory_registry(request,pid))
            key = version_key(version)
            supplied = request.headers.getlist(HEADER)
            if version.engine == "v3" or (supplied or (version.profile_instance and request.method != "GET")) and supplied != [key]:
                raise StaleEngine()
            response.headers[HEADER] = key
            response.headers["Cache-Control"] = "no-store"
            yield
    except StaleEngine:
        raise HTTPException(409, "Refresh memory settings") from None


@contextmanager
def _scope(pid, request, response):
    same_origin(request)
    keys = request.headers.getlist(HEADER)
    if len(keys) != 1:
        raise HTTPException(409,"Refresh memory")
    try:
        with admit_request(request.app,pid):
            registry = _memory_registry(request,pid)
            version = require_current(registry,keys[0])
            if version.engine != "v3":
                raise StaleEngine()
            m = get_or_create_manager(request,pid)
            if not m or m.engine_version != version:
                raise StaleEngine()
            session = request.app.state.session_manager.get_by_id(pid)
            if not session or session.profile_id != pid:
                raise StaleEngine()
            yield m, host._profile(session)
            require_current(registry,keys[0])
            response.headers[HEADER] = keys[0]
            response.headers["Cache-Control"] = "no-store"
    except StaleEngine:
        raise HTTPException(409,"Refresh memory") from None
    except ValueError:
        raise HTTPException(422,"Invalid edit") from None


@router.get("/{kind}")
def read(profile_id: str, kind: Kind, request: Request, response: Response, preview: bool = False,
         current_only: bool = False):
    with _scope(profile_id,request,response) as (m,card):
        if preview and kind == "evolution":
            from src.prompt.macros import build_macro_table, expand_macros
            from src.utils.persona_context import persona_prompt_parts, resolve_user_name
            from src.memory.source_guard import current_self
            active = cognition.effective(m, card)
            session = request.app.state.session_manager.get_by_id(profile_id)
            local = active.get("user_persona") or {}
            config = getattr(request.app.state, "config", None)
            global_user = getattr(config, "user_persona", None) or {}
            macros = build_macro_table(session.display_name, resolve_user_name(active, request.app),
                                       local.get("introduction") or global_user.get("introduction") or "")
            return {"prompt": expand_macros("\n\n".join(persona_prompt_parts(active)), macros),
                    "self_active": bool(current_self(active))}
        return cognition.history(m,card,kind,current_only=current_only)


@router.post("/{kind}")
def save(profile_id: str, kind: Kind, request: Request, response: Response, body: dict):
    with _scope(profile_id,request,response) as (m,card):
        revision = body.get("expected_revision")
        if not isinstance(revision,str):
            raise StaleEngine()
        if set(body) == {"expected_revision","changes"}:
            result = cognition.manual_edit(m,card,kind,body["changes"],expected_revision=revision)
        elif set(body) == {"expected_revision","version"}:
            result = cognition.rollback(m,card,kind,body["version"],expected_revision=revision)
        else:
            raise ValueError()
        if result["status"] != "applied":
            raise StaleEngine()
        return result


@router.get("/evolution/self")
def read_self(profile_id: str, request: Request, response: Response, current_only: bool = False):
    with _scope(profile_id, request, response) as (m, card):
        return evolve.state(request.app, m, card, current_only=current_only)


@router.post("/evolution/self")
def save_self(profile_id: str, request: Request, response: Response, body: dict):
    with _scope(profile_id, request, response) as (m, card):
        revision = body.pop("expected_revision", None)
        if not isinstance(revision, str):
            raise StaleEngine()
        if set(body) == {"changes"}:
            result = evolve.edit(m, card, body["changes"], expected_revision=revision)
        elif set(body) == {"version"}:
            result = evolve.rollback(m, card, body["version"], expected_revision=revision)
        elif body in ({"reset": True}, {"keep": True}):
            action = evolve.reset if "reset" in body else evolve.keep
            result = action(m, card, expected_revision=revision)
        else:
            raise ValueError()
        if result["status"] != "applied":
            raise StaleEngine()
        return result


@router.post("/evolution/self/review")
async def review_self(profile_id: str, request: Request, response: Response, body: dict):
    with _scope(profile_id, request, response) as (m, card):
        session = request.app.state.session_manager.get_by_id(profile_id)
        if body.get("expected_revision") != evolve.state(request.app, m, card)["revision"]:
            raise StaleEngine()
        if not evolve.start_review(request.app, session, "manual"):
            raise HTTPException(409, "Review unavailable")
        return {"status":"running"}


@router.post("/{kind}/review")
async def review(profile_id: str, kind: Kind, request: Request, response: Response, body: dict, anchor_only: bool = False):
    from src.memory.v3 import revisit
    if set(body) != {"expected_revision"} or not isinstance(body["expected_revision"], str):
        raise HTTPException(422, "Missing draft revision")
    with _scope(profile_id, request, response) as (m, _):
        session = request.app.state.session_manager.get_by_id(profile_id)
        if anchor_only and kind != "evolution":
            raise ValueError()
        return await revisit.review(request.app, session, m, kind, body["expected_revision"], anchor_only=anchor_only)
