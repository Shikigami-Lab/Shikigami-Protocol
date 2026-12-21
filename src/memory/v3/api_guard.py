"""Version fences for the memory HTTP API. No pointer creation or activation."""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import sqlite3
from threading import Lock

from src.memory.engine import EngineRegistry, EngineVersion, StaleEngine


HEADER = "X-Memory-Version"
_admission_lock = Lock()


def version_key(version: EngineVersion) -> str:
    """Opaque equality key, never an authorization credential."""
    data = json.dumps(version.token(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def inspect_version(registry: EngineRegistry) -> EngineVersion:
    try:
        version = registry.inspect()
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        raise StaleEngine("Unreadable memory control") from exc
    if type(version.epoch) is not int or version.epoch < 0 or not isinstance(version.profile_instance, str):
        raise StaleEngine("Invalid engine pointer")
    return version


def require_current(registry: EngineRegistry, key: str) -> EngineVersion:
    """Recheck a captured response/event key at delivery. Never restamp a late event."""
    current = inspect_version(registry)
    if key != version_key(current):
        raise StaleEngine("Memory version changed")
    return current


@contextmanager
def fact_write(manager):
    """Short synchronous commit only. Legacy index work cannot cross the fence."""
    version = manager.engine_version
    if not version.profile_instance:
        require_current(manager.engine_registry, version_key(version))
        yield
        return
    if manager.fact_index is not None:
        raise StaleEngine("Legacy index writes require a versioned adapter")
    with ExitStack() as stack:
        try:
            stack.enter_context(manager.engine_registry.transaction(version))
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            raise StaleEngine("Cannot verify memory version") from exc
        yield


@contextmanager
def _admission(app, profile_id, *, pause):
    # Initialization has no control DB to lock yet. A host freeze may run in a thread.
    with _admission_lock:
        if not hasattr(app.state, "memory_api_active"):
            app.state.memory_api_active = {}
        active = app.state.memory_api_active
        count = active.get(profile_id, 0)
        if count < 0 or (pause and count):
            raise StaleEngine("Memory API busy")
        active[profile_id] = -1 if pause else count + 1
    try:
        yield
    finally:
        with _admission_lock:
            if active[profile_id] <= 1:
                del active[profile_id]
            else:
                active[profile_id] -= 1


def pause_memory_api(app, profile_id):
    """Host must also drain workers and other processes before initializing or switching."""
    return _admission(app, profile_id, pause=True)


def admit_request(app, profile_id):
    return _admission(app, profile_id, pause=False)
