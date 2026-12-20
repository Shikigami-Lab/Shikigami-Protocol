"""One logical operation may produce multiple model attempts."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from uuid import uuid4

current = ContextVar("usage_context", default=("unknown", "other", ""))


@contextmanager
def scope(profile, feature, operation=None):
    token = current.set((profile or "unknown", feature, operation or uuid4().hex))
    try:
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
    async with aclosing(stream):
        while True:
            with scope(profile, feature, operation):
                try:
                    item = await anext(stream)
                except StopAsyncIteration:
                    return
            yield item
