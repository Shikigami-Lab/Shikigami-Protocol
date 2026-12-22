"""Scope background prompts to the current generation, including time spent awaiting the model."""
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
import sqlite3
import time

from src.memory.engine import StaleEngine
from src.memory.source_guard import epoch
from src.memory.source_policy import SourcePolicy
from .host import current_manager, is_v3


_background_guard = ContextVar("v3_background_guard", default=None)


def bind_expiry(manager, deadline, guard=None):
    """Carry a request's earliest dependency deadline through model delivery."""
    if guard is None:
        guard = _background_guard.get()
    if guard is not None and guard.manager is manager:
        guard.deadline = min(guard.deadline, deadline)


def _stat(path):
    try:
        st = path.stat()
        return st.st_ino, st.st_mtime_ns, st.st_size
    except FileNotFoundError:
        return None


class ReadGuard:
    def __init__(self, app, session, manager):
        self.app, self.session, self.manager = app, session, manager
        self.version = manager.engine_version
        self.root = manager.engine_registry.root
        self.source = SourcePolicy(self.root, self.version.profile_instance, profile_id=session.profile_id)
        self.snapshot = self.source.snapshot("single")
        self.marker = epoch(self.root)
        self._stamp = None
        self.activities = []
        self.deadline = float("inf")

    def current(self, *, chunk=False):
        if (time.time() >= self.deadline or self.manager is not current_manager(self.app,self.session)
                or self.marker is None or getattr(self.session,"retired",False)):
            return False
        try:
            registry = self.manager.engine_registry
            if self.activities:
                from .activity import check
                root = getattr(getattr(self.app.state, "agent_runtime", None), "data_root", None)
                changes = tuple(_stat(Path(root)/name) for name in
                                ("growth.sqlite3", "links.sqlite3", "links.sqlite3-wal")) if root else ()
                if not chunk or changes != getattr(self, "_activity_stamp", None):
                    if not check(self.manager, self.session, self.app, self.activities):
                        return False
                    self._activity_stamp = changes
            if chunk:
                stamp = (self.source.stream_stamp(), _stat(registry.path), _stat(registry.fence),
                         _stat(registry.marker), _stat(self.root / ".memory-generation"))
                if stamp == self._stamp:
                    return True
            valid = (self.snapshot.current() and epoch(self.root) == self.marker
                     and registry.inspect() == self.version)
            if chunk and valid:
                self._stamp = stamp
            return valid
        except (StaleEngine, OSError, ValueError, sqlite3.Error):
            return False


def background_read(fn):
    @wraps(fn)
    async def scoped(self, session, *args, **kwargs):
        m = current_manager(self._app, session)
        root = getattr(session, "storage_root", None)
        if m is None and root and (Path(root) / ".memory-instance").is_file():
            from src.api.memory import get_or_create_manager_for_session
            m = get_or_create_manager_for_session(self._app,session)
            if m is None:
                return
        if not is_v3(m):
            return await fn(self, session, *args, **kwargs)
        guard = ReadGuard(self._app, session, m)
        token = _background_guard.set(guard)
        try:
            with guard.snapshot.capture():
                return await fn(self, session, *args, memory_valid=guard.current, **kwargs)
        finally:
            _background_guard.reset(token)
    return scoped
