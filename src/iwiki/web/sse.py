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
    rather than joining mid-story. And every subscriber gets every event: the
    workbench, a second browser tab, and a debugging ``curl -N`` may all
    watch the same run, and one of them draining the stream must not steal
    events from the others — so each subscription reads its own queue.
    """

    def __init__(self, *, maxsize: int = 1000) -> None:
        self._subscribers: list[_Subscriber] = []
        self.history: list[Event] = []
        self.closed = False
        self._maxsize = maxsize

    def emit(self, name: str, data: dict[str, Any] | None = None) -> None:
        event = Event(name=name, data=data or {})
        self.history.append(event)
        # Dropping progress chatter is acceptable; blocking the pipeline on a
        # slow reader is not.
        for subscriber in self._subscribers:
            with contextlib.suppress(asyncio.QueueFull):
                subscriber.queue.put_nowait(event)

    def close(self) -> None:
        self.closed = True
        for subscriber in self._subscribers:
            with contextlib.suppress(asyncio.QueueFull):
                subscriber.queue.put_nowait(None)

    def subscribe(self, *, replay: bool = True) -> _Subscriber:
        """Join the stream. Eager: registration and replay snapshot happen now.

        The snapshot is taken at join time and events are deduplicated by
        identity — the same ``Event`` instance reaches both the history and
        every queue — so an emit racing the join is seen exactly once, whether
        it lands in the snapshot or in the queue.
        """
        subscriber = _Subscriber(self, list(self.history) if replay else [])
        self._subscribers.append(subscriber)
        return subscriber

    def _unsubscribe(self, subscriber: _Subscriber) -> None:
        if subscriber in self._subscribers:
            self._subscribers.remove(subscriber)


class _Subscriber:
    """One consumer's view of an :class:`EventStream`."""

    def __init__(self, stream: EventStream, snapshot: list[Event]) -> None:
        self._stream = stream
        self._snapshot = snapshot
        self._seen = {id(event) for event in snapshot}
        self._index = 0
        self.queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=stream._maxsize)

    def __aiter__(self) -> _Subscriber:
        return self

    async def __anext__(self) -> Event:
        while self._index < len(self._snapshot):
            event = self._snapshot[self._index]
            self._index += 1
            return event
        if self._stream.closed and self.queue.empty():
            raise StopAsyncIteration
        event = await self.queue.get()
        if event is None:
            raise StopAsyncIteration
        # An event emitted before this subscription joined reached both the
        # snapshot and the queue — the same instance — so drop the duplicate.
        if id(event) in self._seen:
            return await self.__anext__()
        self._seen.add(id(event))
        return event

    async def aclose(self) -> None:
        self._stream._unsubscribe(self)


async def sse_response(stream: EventStream, *, keepalive_s: float = 15.0):
    """Encode a stream as SSE, with keepalives so proxies do not time it out."""
    iterator = stream.subscribe()
    try:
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
    finally:
        await iterator.aclose()
