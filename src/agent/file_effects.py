"""Collect file-dependent changes until the worker copy has been published."""
import hashlib

from src.agent.workspace import _parts


def defer(run, path, key, operation):
    mount = run.worker_mount
    if not path or mount is None:
        return False
    parts = _parts(path)
    mount.verify()
    data, _ = mount.store._migration_bytes(mount.path.joinpath(*parts))
    previous = mount.before.get(path)
    if previous and hashlib.sha256(data).digest() == previous[1]:
        return False
    if key in run.file_effects and run.file_effects[key] != (path, operation):
        raise ValueError("Conflicting file action")
    if len(run.file_effects) >= 64 and key not in run.file_effects:
        raise ValueError("Too many pending file actions")
    run.file_effects[key] = (path, operation)
    return True


def apply(runtime, run, changed):
    from src.agent.todo_tools import execute_todo
    published = {row["path"] for row in changed}
    with runtime._state_lock:
        runtime._check_workspace(run)
        for path, operation in run.file_effects.values():
            if path not in published:
                raise ValueError("Linked file was not published")
        for _, (name, args, request_id) in run.file_effects.values():
            if name == "workspace_describe":
                runtime.catalog.describe(run.profile_id, **args)
            else:
                execute_todo(runtime, run, name, args, request_id, published=True)
