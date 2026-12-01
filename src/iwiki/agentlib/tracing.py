"""Trace capture to ``.iwiki/runs/<run_id>.jsonl`` (design §4.6).

Traces go to local JSONL, never to a hosted collector. Two reasons: the
knowledge base is the user's private material, and replaying a run offline is
the only effective way to debug the L3 schema — when a page comes out wrong,
the question is which rule the model was following and what it read, and that
answer is in the span sequence.

One file per run, one JSON object per line, so the web app's trace viewer can
stream it and ``jq`` can read it.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agents.tracing import TracingProcessor, set_trace_processors

__all__ = ["JsonlTraceProcessor", "install_tracing", "list_traces", "read_trace"]

_MAX_FIELD_CHARS = 20_000


class JsonlTraceProcessor(TracingProcessor):
    """Appends every span to the run's JSONL file.

    Writes are serialized with a lock because the editor stage runs pages in
    parallel and would otherwise interleave partial lines.
    """

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = runs_dir
        self._lock = threading.Lock()

    def _append(self, record: dict[str, Any]) -> None:
        run_id = record.get("trace_id") or "unknown"
        safe = "".join(c for c in str(run_id) if c.isalnum() or c in "-_")[:120] or "unknown"
        path = self.runs_dir / f"{safe}.jsonl"
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    # -- TracingProcessor interface ----------------------------------------- #

    def on_trace_start(self, trace: Any) -> None:
        self._append(
            {
                "kind": "trace_start",
                "trace_id": getattr(trace, "trace_id", None),
                "name": getattr(trace, "name", None),
                "at": datetime.now(UTC).isoformat(),
            }
        )

    def on_trace_end(self, trace: Any) -> None:
        self._append(
            {
                "kind": "trace_end",
                "trace_id": getattr(trace, "trace_id", None),
                "at": datetime.now(UTC).isoformat(),
            }
        )

    def on_span_start(self, span: Any) -> None:
        self._append(
            {
                "kind": "span_start",
                "trace_id": getattr(span, "trace_id", None),
                "span_id": getattr(span, "span_id", None),
                "parent_id": getattr(span, "parent_id", None),
                "type": _span_type(span),
                "at": getattr(span, "started_at", None) or datetime.now(UTC).isoformat(),
            }
        )

    def on_span_end(self, span: Any) -> None:
        self._append(
            {
                "kind": "span_end",
                "trace_id": getattr(span, "trace_id", None),
                "span_id": getattr(span, "span_id", None),
                "parent_id": getattr(span, "parent_id", None),
                "type": _span_type(span),
                "at": getattr(span, "ended_at", None) or datetime.now(UTC).isoformat(),
                "error": getattr(span, "error", None),
                "data": _span_data(span),
            }
        )

    def shutdown(self) -> None:
        return None

    def force_flush(self) -> None:
        return None


def _span_type(span: Any) -> str:
    data = getattr(span, "span_data", None)
    return getattr(data, "type", type(data).__name__ if data else "unknown")


def _span_data(span: Any) -> dict[str, Any]:
    """Serialize span payload, truncating long fields.

    A whole 40k-character source document in a trace line makes the file
    unreadable and the viewer slow, so long values are clipped with a marker
    rather than dropped silently.
    """
    data = getattr(span, "span_data", None)
    if data is None:
        return {}
    exported = data.export() if hasattr(data, "export") else dict(getattr(data, "__dict__", {}))
    if not isinstance(exported, dict):
        return {"value": str(exported)[:_MAX_FIELD_CHARS]}
    return {key: _clip(value) for key, value in exported.items()}


def _clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _MAX_FIELD_CHARS:
        return value[:_MAX_FIELD_CHARS] + f"…[clipped, {len(value)} chars total]"
    if isinstance(value, list):
        return [_clip(item) for item in value[:50]]
    if isinstance(value, dict):
        return {key: _clip(item) for key, item in value.items()}
    return value


_installed: set[str] = set()


def disable_hosted_export() -> None:
    """Remove the SDK's hosted trace exporter, unless local tracing is already on.

    Called from :func:`iwiki.agentlib.provider.configure_models`, because the
    exporter is installed by default and a knowledge base's contents are the
    user's private material. Without this, merely configuring a model sends
    spans — page bodies, source excerpts, tool arguments — to a third party,
    and the only visible sign is a ``Tracing client error 401`` line if the
    key happens not to work there.
    """
    if _installed:
        return
    set_trace_processors([])


def install_tracing(runs_dir: Path) -> None:
    """Make the JSONL processor the *only* trace processor.

    Replacing rather than appending is deliberate: the SDK installs a hosted
    exporter by default, and a knowledge base's contents are the user's private
    material. Nothing should leave the machine because tracing was switched on.
    """
    key = str(runs_dir.resolve())
    if key in _installed:
        return
    runs_dir.mkdir(parents=True, exist_ok=True)
    set_trace_processors([JsonlTraceProcessor(runs_dir)])
    _installed.add(key)


def read_trace(runs_dir: Path, run_id: str) -> list[dict[str, Any]]:
    """Load one run's spans for replay."""
    safe = "".join(c for c in run_id if c.isalnum() or c in "-_")[:120]
    path = runs_dir / f"{safe}.jsonl"
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def list_traces(runs_dir: Path) -> list[str]:
    if not runs_dir.is_dir():
        return []
    return sorted((path.stem for path in runs_dir.glob("*.jsonl")), reverse=True)
