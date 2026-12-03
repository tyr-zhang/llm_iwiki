"""The SSE event stream: fan-out, replay, and reconnect semantics.

The stream's docstring promises a fan-out queue — every subscriber sees every
event. That promise is load-bearing: the workbench, a second browser tab and
a debugging ``curl -N`` can all watch the same run, and one of them draining
the stream must never steal events from the others. The replay path matters
for the same reason: an EventSource that reconnects mid-run relies on the
replay to restore the story, so a subscriber that joins mid-replay must not
see events twice.
"""

from __future__ import annotations

import asyncio

from iwiki.web.sse import EventStream


async def _drain(stream: EventStream, *, replay: bool, count: int) -> list[str]:
    collected: list[str] = []
    iterator = stream.subscribe(replay=replay)
    while len(collected) < count:
        event = await asyncio.wait_for(iterator.__anext__(), timeout=1.0)
        collected.append(event.name)
    return collected


def test_every_subscriber_sees_every_event() -> None:
    """Two live subscribers each receive the full sequence — no stealing."""

    async def scenario() -> tuple[list[str], list[str]]:
        stream = EventStream()
        first = asyncio.ensure_future(_drain(stream, replay=True, count=3))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(_drain(stream, replay=True, count=3))
        await asyncio.sleep(0)
        stream.emit("a", {})
        stream.emit("b", {})
        stream.emit("c", {})
        return await first, await second

    first, second = asyncio.run(scenario())
    assert first == ["a", "b", "c"]
    assert second == ["a", "b", "c"]


def test_late_subscriber_replays_history_without_duplicates() -> None:
    """Joining mid-replay must not double the events emitted during replay."""

    async def scenario() -> list[str]:
        stream = EventStream()
        stream.emit("a", {})
        subscriber = asyncio.ensure_future(_drain(stream, replay=True, count=3))
        # Emit while the subscriber is still replaying "a" from history.
        await asyncio.sleep(0)
        stream.emit("b", {})
        stream.emit("c", {})
        return await subscriber

    assert asyncio.run(scenario()) == ["a", "b", "c"]


def test_close_terminates_every_subscriber() -> None:
    async def scenario() -> tuple[list[str], list[str]]:
        stream = EventStream()
        first = asyncio.ensure_future(_collect(stream))
        second = asyncio.ensure_future(_collect(stream))
        await asyncio.sleep(0)
        stream.emit("a", {})
        stream.close()
        return await first, await second

    async def _collect(stream: EventStream) -> list[str]:
        names = []
        async for event in stream.subscribe(replay=True):
            names.append(event.name)
        return names

    first, second = asyncio.run(scenario())
    # "finished" is the close sentinel the SSE layer sends; the queue's None
    # terminates the iterator instead of surfacing as an event.
    assert first == ["a"]
    assert second == ["a"]


def test_replay_of_closed_stream_is_idempotent() -> None:
    """A reconnect after the run finished sees history exactly once, then ends."""

    async def scenario() -> list[str]:
        stream = EventStream()
        stream.emit("query:start", {})
        stream.emit("finished", {})
        stream.close()
        names = []
        async for event in stream.subscribe(replay=True):
            names.append(event.name)
        return names

    assert asyncio.run(scenario()) == ["query:start", "finished"]
