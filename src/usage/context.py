"""One logical operation may produce multiple model attempts."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from uuid import uuid4

current = ContextVar("usage_context", default=("unknown", "other", ""))
_excluded = ContextVar("diagnostic_exclusion", default=None)


def diagnostics_excluded():
    return _excluded.get() is True


def exclude_diagnostics():
    """Mark this operation before flattening private sources into provider text."""
    if _excluded.get() is not None:
        _excluded.set(True)


def has_group_source(rows):
    return any(isinstance(row, dict) and (
        row.get("foreign_speaker") or row.get("group_id") or row.get("source") == "group"
        or str(row.get("source", "")).startswith("group:")) for row in rows)


@contextmanager
def diagnostic_scope(exclude=False):
    """Nested calls inherit exclusions. Never mutate a parent or sibling task."""
    token = _excluded.set(diagnostics_excluded() or bool(exclude))
    try:
        yield
    finally:
        _excluded.reset(token)


@contextmanager
def scope(profile, feature, operation=None, *, exclude=False):
    token = current.set((profile or "unknown", feature, operation or uuid4().hex))
    try:
        with diagnostic_scope(exclude or feature == "group"):
            yield
    finally:
        current.reset(token)


def attributed(feature, owner):
    def decorate(fn):
        @wraps(fn)
        async def call(*args, **kwargs):
            with scope(owner(*args, **kwargs), feature):
                return await fn(*args, **kwargs)
        return call
    return decorate


async def attributed_stream(stream, profile, feature, operation=None):
    from contextlib import aclosing
    operation = operation or uuid4().hex
    excluded = diagnostics_excluded()
    async with aclosing(stream):
        while True:
            with scope(profile, feature, operation, exclude=excluded):
                try:
                    item = await anext(stream)
                except StopAsyncIteration:
                    return
                # Keep the marker across SSE yields without exposing it to consumers.
                excluded = diagnostics_excluded()
            yield item
