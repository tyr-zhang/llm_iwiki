"""Run registry: the state behind the web app's long operations.

An ingest is a minutes-long job that pauses in the middle to ask a human a
question. That shape — start, stream progress, block, resolve, continue —
needs somewhere to live between HTTP requests, and this is it.

Deliberately in-process. The queue on disk (:mod:`iwiki.taskqueue`) is what
survives a restart; this holds the live objects a request handler needs to
reach: the event stream to subscribe to, and the approval gate to resolve.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from iwiki.context import PendingApprovalGate
from iwiki.web.sse import EventStream

__all__ = ["RunRegistry", "RunState"]


@dataclass
class RunState:
    """One in-flight (or recently finished) operation."""

    run_id: str
    op: str
    stream: EventStream = field(default_factory=EventStream)
    gate: PendingApprovalGate = field(default_factory=PendingApprovalGate)
    status: str = "running"
    result: Any = None
    error: str = ""
    task: asyncio.Task | None = None
    started: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    ended: str | None = None

    @property
    def awaiting_approval(self) -> bool:
        return self.gate.waiting

    def finish(self, *, status: str, result: Any = None, error: str = "") -> None:
        self.status = status
        self.result = result
        self.error = error
        self.ended = datetime.now(UTC).isoformat()
        self.stream.emit("finished", {"status": status, "error": error})
        self.stream.close()

    def summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "op": self.op,
            "status": self.status,
            "awaiting_approval": self.awaiting_approval,
            "error": self.error,
            "started": self.started,
            "ended": self.ended,
        }


class RunRegistry:
    """Bounded map of run id to live state.

    Bounded because a long-lived server would otherwise accumulate every run's
    event history in memory. Finished runs age out; their durable record lives
    in ``derived.db`` and their trace in ``.iwiki/runs/``.
    """

    def __init__(self, *, max_runs: int = 100) -> None:
        self._runs: dict[str, RunState] = {}
        self._max_runs = max_runs

    def create(self, run_id: str, op: str) -> RunState:
        self._evict()
        state = RunState(run_id=run_id, op=op)
        self._runs[run_id] = state
        return state

    def get(self, run_id: str) -> RunState | None:
        return self._runs.get(run_id)

    def list(self, *, op: str | None = None) -> list[RunState]:
        runs = [state for state in self._runs.values() if op is None or state.op == op]
        return sorted(runs, key=lambda state: state.started, reverse=True)

    def _evict(self) -> None:
        if len(self._runs) < self._max_runs:
            return
        finished = sorted(
            (state for state in self._runs.values() if state.status != "running"),
            key=lambda state: state.ended or state.started,
        )
        for state in finished[: max(1, len(self._runs) - self._max_runs + 1)]:
            self._runs.pop(state.run_id, None)
