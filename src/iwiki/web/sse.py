"""Server-sent events helper.

Ingest is a minutes-long job, so the web app cannot hold a request open
waiting for it. Each long operation runs as a background task that pushes
progress events into a queue, and the browser reads that queue over SSE. The
same event names the CLI prints to the terminal drive the web progress view,
so there is one vocabulary for "what is the pipeline doing right now".
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

__all__ = ["Event", "EventStream", "sse_response"]


@dataclass
class Event:
    name: str
    data: dict[str, Any] = field(default_factory=dict)
    at: str = ""

    def __post_init__(self) -> None:
        if not self.at:
            self.at = datetime.now(UTC).isoformat()

    def encode(self) -> str:
        payload = json.dumps({**self.data, "at": self.at}, ensure_ascii=False, default=str)
        return f"event: {self.name}\ndata: {payload}\n\n"


class EventStream:
    """A fan-out queue for one run's progress.

    Buffers everything emitted before a client connects, so a browser that
    subscribes a second after the job starts still sees the first stages
    rather than joining mid-story.
    """

    def __init__(self, *, maxsize: int = 1000) -> None:
        self._queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=maxsize)
        self.history: list[Event] = []
        self.closed = False

    def emit(self, name: str, data: dict[str, Any] | None = None) -> None:
        event = Event(name=name, data=data or {})
        self.history.append(event)
        # Dropping progress chatter is acceptable; blocking the pipeline on a
        # slow reader is not.
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(event)

    def close(self) -> None:
        self.closed = True
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)

    async def subscribe(self, *, replay: bool = True) -> AsyncIterator[Event]:
        if replay:
            for event in list(self.history):
                yield event
        if self.closed:
            return
        while True:
            event = await self._queue.get()
            if event is None:
                return
            yield event


async def sse_response(stream: EventStream, *, keepalive_s: float = 15.0):
    """Encode a stream as SSE, with keepalives so proxies do not time it out."""
    iterator = stream.subscribe()
    while True:
        try:
            event = await asyncio.wait_for(iterator.__anext__(), timeout=keepalive_s)
        except TimeoutError:
            yield ": keepalive\n\n"
            continue
        except StopAsyncIteration:
            yield "event: end\ndata: {}\n\n"
            return
        yield event.encode()
