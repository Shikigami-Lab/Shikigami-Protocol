"""Same-origin host workspace controls. The parent app includes this router."""
from contextlib import asynccontextmanager, contextmanager
from urllib.parse import quote
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from src.agent import workspace
from src.agent.capabilities import profile_instance
from src.api.agent import _runtime, same_origin
from src.agent.workspace_catalog import FileDescription

router = APIRouter(prefix="/api/agent/workspace", dependencies=[Depends(same_origin)])


@contextmanager
def _errors():
    try:
        yield
    except workspace.WorkspaceLimitError as error:
        raise HTTPException(413, str(error)) from None
    except workspace.WorkspaceChangedError as error:
        raise HTTPException(409, str(error)) from None
    except FileNotFoundError:
        raise HTTPException(404, "Workspace file or version not found") from None
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    except OSError:
        raise HTTPException(409, "Workspace file is unavailable or changed; retry when the task stops") from None


def _resolve_profile(request, profile_id):
    workspace.validate_profile_id(profile_id)
    session = request.app.state.session_manager.get_by_id(profile_id)
    if (session is None or session.profile_id != profile_id
            or getattr(session, "id", profile_id) != profile_id):
        raise HTTPException(404, "Character not found")
    if (getattr(session, "retired", False) or profile_instance(request.app.state, profile_id) is None
            or profile_id in getattr(request.app.state, "deleting_profiles", ())):
        raise HTTPException(409, "Workspace profile is no longer active")
    runtime = _runtime(request)
    if getattr(runtime, "workspaces", None) is None:
        raise HTTPException(503, "Workspace storage is not initialized")
    return runtime, session


def _profile(request, profile_id):
    return _resolve_profile(request, profile_id)[0]


@contextmanager
def _mutation(runtime, profile_id):
    # Same lock as runtime.prepare(). No await while held: admission cannot
    # race the busy check/write. A terminal event may precede worker teardown.
    with runtime._state_lock:
        cleanup_pending = getattr(runtime, "cleanup_pending", None)
        if cleanup_pending and cleanup_pending(profile_id):
            raise HTTPException(409, "Workspace task cleanup is pending; retry after it stops")
        if any(run.profile_id == profile_id and
               (not run.terminal or (getattr(run, "task", None) is not None and not run.task.done())
                or (getattr(run, "process", None) is not None and run.process.returncode is None))
               for run in tuple(runtime._runs.values())):
            raise HTTPException(409, "Stop this character's workspace task before changing files")
        yield


@router.get("/files")
async def files(request: Request, profile_id: str):
    with _errors():
        runtime = _profile(request, profile_id)
        inventory = runtime.catalog.inventory(profile_id)
        total = sum(row["size"] for row in inventory["files"])
        return {**inventory, "total_bytes": total,
                "total_bytes_is_lower_bound": inventory["truncated"],
                "over_byte_limit": True if total > workspace.MAX_WORKSPACE_BYTES else
                    None if inventory["truncated"] else False}


class Metadata(FileDescription):
    profile_id: str = Field(min_length=1, max_length=256)


@router.patch('/metadata')
async def metadata(request: Request, body: Metadata):
    with _errors():
        runtime = _profile(request, body.profile_id)
        with _mutation(runtime, body.profile_id):
            file = runtime.catalog.describe(body.profile_id, **body.model_dump(exclude={'profile_id'}, exclude_unset=True))
        return {'ok': True, 'file': file}


@router.get("/snapshot")
async def snapshot_manifest(request: Request, profile_id: str, snapshot_id: str):
    with _errors():
        return _profile(request, profile_id).workspaces.snapshot_manifest(profile_id, snapshot_id)


def _preview_type(path, data):
    # Only explicit inert raster formats get image Content-Type; never SVG.
    suffix = path.rsplit(".", 1)[-1].lower()
    if suffix == "png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if suffix in ("jpg", "jpeg") and data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if suffix == "gif" and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if suffix == "webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    try:
        data.decode("utf-8")
        if b"\x00" not in data:
            return "text/plain"
    except UnicodeDecodeError:
        pass
    return "application/octet-stream"


@router.get("/file")
async def file(request: Request, profile_id: str, path: str, download: bool = False):
    with _errors():
        data = _profile(request, profile_id).workspaces.read_bytes(profile_id, path)
        media_type = "application/octet-stream" if download else _preview_type(path, data)
        disposition = "attachment" if download or media_type == "application/octet-stream" else "inline"
        return Response(data, media_type=media_type, headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(path.rsplit('/', 1)[-1], safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox; frame-ancestors 'self'",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Cache-Control": "no-store",
        })


@asynccontextmanager
async def _upload_form(request):
    # FastAPI File/Form parameters parse and spool the entire request before
    # entering the route. Bound the incoming stream as well as the final file.
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, "Upload requires multipart/form-data")
    exceeded = False

    async def bounded_stream():
        nonlocal exceeded
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > workspace.MAX_FILE_BYTES + 64 * 1024:
                exceeded = True
                raise MultiPartException("Upload exceeds the workspace request limit")
            yield chunk

    parser = MultiPartParser(request.headers, bounded_stream(), max_files=1, max_fields=2)
    try:
        form = await parser.parse()
        fields = list(form.multi_items())
        if (len(fields) != len(form) or set(form) - {"profile_id", "path", "file"}
                or not isinstance(form.get("file"), UploadFile)
                or not isinstance(form.get("profile_id"), str)
                or ("path" in form and not isinstance(form["path"], str))):
            raise HTTPException(422, "Upload requires profile_id, file, and optionally path")
        yield form
    except MultiPartException as error:
        raise HTTPException(413 if exceeded else 400, error.message) from None
    finally:
        # Also cover malformed/disconnected streams before parse() returns a
        # FormData owner. Starlette only cleans these itself on MultiPartException.
        for handle in parser._files_to_close_on_error:
            handle.close()


def _file_operation(request, profile_id):
    # Resolve on the event loop. Keep this session even if the same profile
    # name is reused while reading the upload or waiting for a worker.
    runtime, session = _resolve_profile(request, profile_id)
    state = request.app.state
    instance = profile_instance(state, profile_id)

    def perform(action=None):
        # Both lock acquisition and release belong to the same worker thread.
        with _mutation(runtime, profile_id):
            if (getattr(session, "retired", False) or profile_id in getattr(state, "deleting_profiles", ())
                    or profile_instance(state, profile_id) != instance):
                raise HTTPException(409, "Workspace profile is no longer active")
            if action is not None:
                return action(runtime.workspaces)

    return perform


def _versioned_write(store, profile_id, path, data, operation, *, snapshot_before):
    """Caller holds the runtime mutation lock through both snapshots and write."""
    operation_id = operation + '-' + uuid.uuid4().hex
    before_id = store.snapshot(profile_id, operation_id + '-before') if snapshot_before else None
    before = store.snapshot_manifest(profile_id, before_id) if before_id else None
    result = store.write_file(profile_id, path, data)
    after_id = store.snapshot(profile_id, operation_id + '-after')
    after = store.snapshot_manifest(profile_id, after_id)
    partial = not after['complete'] or (before is not None and not before['complete'])
    return {**result, 'before_snapshot_id': before_id, 'snapshot_id': after_id,
            'snapshot_complete': after['complete'],
            'before_snapshot_complete': before['complete'] if before else None,
            'workspace_warning': 'Some files were not included in the saved versions; inspect the snapshot details.' if partial else ''}


@router.post("/upload")
async def upload(request: Request):
    with _errors():
        async with _upload_form(request) as form:
            profile_id, file = form["profile_id"], form["file"]
            perform = _file_operation(request, profile_id)
            target = form.get("path", file.filename)
            workspace._parts(target)
            # Reject busy before reading, and check again after the await.
            await run_in_threadpool(perform)
            data = await file.read(workspace.MAX_FILE_BYTES + 1)
            if len(data) > workspace.MAX_FILE_BYTES:
                raise workspace.WorkspaceLimitError("File exceeds 10 MB workspace limit")

            def write(store):
                try:
                    store.read_file(profile_id, target)
                    exists = True
                except FileNotFoundError:
                    exists = False
                except workspace.WorkspaceLimitError:
                    exists = True  # Oversized current files remain repairable.
                return _versioned_write(store, profile_id, target, data,
                                        'upload', snapshot_before=exists)

            return await run_in_threadpool(perform, write)


@router.get("/versions")
async def versions(request: Request, profile_id: str, path: str):
    with _errors():
        return {"versions": _profile(request, profile_id).workspaces.versions(profile_id, path)}


class Restore(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str = Field(min_length=1, max_length=256)
    path: str = Field(min_length=1, max_length=1024)
    version_id: str = Field(min_length=1, max_length=64)


@router.post("/restore")
async def restore(request: Request, body: Restore):
    with _errors():
        perform = _file_operation(request, body.profile_id)

        def write(store):
            # Pin the bytes before the before-snapshot prunes old versions.
            data = store.read_version(body.profile_id, body.path, body.version_id)
            return _versioned_write(store, body.profile_id, body.path, data,
                                    'restore', snapshot_before=True)

        return await run_in_threadpool(perform, write)


class GrowthControl(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    profile_id: str = Field(min_length=1, max_length=256)
    kind: str = Field(pattern="^(skill|project)$")
    item: str = Field(pattern="^[0-9a-f]{32}$")
    version: int = Field(ge=1)
    op: str = Field(max_length=20)
    values: dict = Field(default_factory=dict)


@router.get("/growth")
async def growth(request: Request, profile_id: str):
    with _errors():
        rt, session = _resolve_profile(request, profile_id)
        from src.tools.todo.store import TodoStore
        owner = profile_instance(request.app.state, profile_id)
        projects = [row for row in rt.projects.list(profile_id)
                    if not row.get("profile_instance") or row["profile_instance"] == owner]
        if projects:
            todos = {t.id: t for t in TodoStore(session.storage_root).get_all() if t.owner == "ai"}
            for project in projects:
                step = todos.get(project["todo_id"])
                project["step"] = step.content if step else ""
                project["stale"] = project["revision"] != rt.store.revision(profile_id)
        skills = [row for row in rt.skills.list(profile_id)
                  if not row.get("profile_instance") or row["profile_instance"] == owner]
        return {"skills": skills, "projects": projects,
                "skills_enabled": bool(rt.skills.enabled(profile_id)),
                "projects_enabled": bool(rt.projects.enabled(profile_id))}


@router.post("/growth")
async def update_growth(request: Request, body: GrowthControl):
    pid = body.profile_id
    with _errors():
        rt, session = _resolve_profile(request, pid)
        if body.kind == "skill":
            if body.op == "restore" and (type(body.values.get("version")) is not int
                                         or not 1 <= body.values["version"] < body.version):
                raise ValueError("Invalid prior version")
            return rt.skills.control(pid, body.item, body.version, body.op, body.values)
        with rt._state_lock:
            row = rt.projects.db.get(pid, body.item)
            if row.get("profile_instance") and row["profile_instance"] != profile_instance(request.app.state, pid):
                raise HTTPException(409, "Project owner changed")
            if body.op in ("resume", "unmute") and not rt.projects.enabled(pid):
                raise HTTPException(403, "Project access is disabled")
            if body.op == "unmute" and not rt.projects._current(pid, row):
                raise HTTPException(409, "Project source changed")
            result = rt.projects.control(session, body.item, body.version, body.op)
        if body.op in ("pause", "abandon", "finish"):
            for run in list(rt._runs.values()):
                if run.profile_id == pid and run.project and run.project[0] == body.item and not run.terminal:
                    await rt.cancel(run.id, pid)
        return result
