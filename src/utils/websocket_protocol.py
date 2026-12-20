"""Serialize WebSocket flow control for uvicorn's default implementation.

The websockets legacy protocol keeps a single drain waiter and asserts when a second task waits.
With a slow client, a keepalive ping and speech audio can overlap: one of them then fails, losing
either the keepalive task or the next spoken line. Waiting in turn avoids that and keeps both
backpressure and keepalive, which uvicorn's newer implementations do not fully provide yet.
"""
import asyncio


def websocket_protocol():
    """Return a value for uvicorn's ws option."""
    try:
        from uvicorn.protocols.websockets.websockets_impl import WebSocketProtocol
    except ImportError:
        return "auto"

    class SerializedDrainProtocol(WebSocketProtocol):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._shikigami_drain_lock = asyncio.Lock()

        async def drain(self):
            async with self._shikigami_drain_lock:
                await super().drain()

    return SerializedDrainProtocol
