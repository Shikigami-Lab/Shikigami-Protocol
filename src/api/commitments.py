"""Owner controls for V3 commitments. The model outbox has no HTTP route."""
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response

from src.agent.workspace import WorkspaceChangedError
from src.api.agent import same_origin
from src.api.memory import _memory_registry
from src.api.workspace import _mutation
from src.memory.engine import StaleEngine
from src.memory.v3.api_guard import HEADER, admit_request, require_current


router = APIRouter(prefix="/memory/{profile_id}/v3/commitments", tags=["memory"])


@contextmanager
def _owner(request, response, profile_id):
    same_origin(request)
    if len(request.headers.getlist("origin")) > 1 or request.headers.get("sec-fetch-site") in (
            "cross-site", "same-site"):
        raise HTTPException(403, "Open commitments from this application")
    keys = request.headers.getlist(HEADER)
    if len(keys) != 1:
        raise HTTPException(409, "Refresh memory")
    app = request.app
    service = getattr(app.state, "memory_commitments", None)
    if service is None:
        raise HTTPException(503, "Commitments unavailable")
    try:
        with admit_request(app, profile_id):
            registry = _memory_registry(request, profile_id)
            version = require_current(registry, keys[0])
            manager = getattr(app.state, "memory_managers", {}).get(profile_id)
            if (version.engine != "v3" or not version.profile_instance
                    or manager and manager.engine_version != version):
                raise StaleEngine("Inactive manager")
            # Synchronous routes only. Keep the engine stable through grant changes.
            with registry.transaction(version):
                yield service, version.profile_instance
            require_current(registry, keys[0])
            response.headers[HEADER] = keys[0]
            response.headers["Cache-Control"] = "no-store"
    except (StaleEngine, WorkspaceChangedError) as exc:
        raise HTTPException(409, "Refresh memory and the managed file") from exc
    except PermissionError as exc:
        raise HTTPException(403, "Commitment unavailable") from exc
    except ValueError as exc:
        raise HTTPException(422, "Invalid commitment request") from exc


@router.get("")
def list_tasks(profile_id: str, request: Request, response: Response):
    with _owner(request, response, profile_id) as (service, instance):
        return {"tasks": service.list_tasks(profile_id, instance)}


@router.post("")
def create(profile_id: str, body: dict, request: Request, response: Response):
    with _owner(request, response, profile_id) as (service, instance):
        return service.create(profile_id, instance, body)


@router.post("/import/{stage}")
def import_log(profile_id: str, stage: Literal["preview", "confirm"], body: dict,
               request: Request, response: Response):
    runtime = getattr(request.app.state, "agent_runtime", None)
    if runtime is None:
        raise HTTPException(503, "Workspace unavailable")
    with _mutation(runtime, profile_id), _owner(request, response, profile_id) as (service, instance):
        if runtime.workspaces is not service.store:
            raise HTTPException(409, "Workspace changed")
        action = service.confirm_import if stage == "confirm" else service.preview_import
        try:
            return action(profile_id, instance, body, engine_key=request.headers[HEADER])
        except PermissionError:
            raise
        except OSError as exc:
            raise HTTPException(409, "Refresh workspace files") from exc


@router.get("/{task_id}/original")
def original(profile_id: str, task_id: str, request: Request, response: Response):
    with _owner(request, response, profile_id) as (service, instance):
        fmt, data = service.original(profile_id, instance, task_id, with_format=True)
    response.headers["Content-Disposition"] = f'attachment; filename="original.{fmt}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    return Response(data, media_type="application/octet-stream", headers=dict(response.headers))


@router.post("/{task_id}/{action}")
def transition(profile_id: str, task_id: str, action: Literal["approve", "pause", "resume", "revoke"],
               body: dict, request: Request, response: Response):
    with _owner(request, response, profile_id) as (service, instance):
        if body.keys() != {"version"}:
            raise HTTPException(422, "Expected task version")
        return service.transition(profile_id, instance, task_id, action, body["version"])


@router.get("/{task_id}/{view}")
def preview(profile_id: str, task_id: str, view: Literal["preview", "export"],
            request: Request, response: Response):
    with _owner(request, response, profile_id) as (service, instance):
        if view == "export":
            response.headers["Content-Disposition"] = 'attachment; filename="commitment.json"'
            response.headers["X-Content-Type-Options"] = "nosniff"
        return service.preview(profile_id, instance, task_id)
