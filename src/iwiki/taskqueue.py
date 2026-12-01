"""Single-writer serialization and a job queue (design §5.3).

The concurrency model is deliberately the simplest one that is actually
correct for a single knowledge base and a small team: **one writer at a time**.
Every write — ingest, lint fix, archive — takes an exclusive lock on the repo,
and human edits in the web app use optimistic concurrency on ``content_hash``.

No distributed locks, no CRDTs. Those solve a problem this product does not
have, and the cost of pretending otherwise is a system nobody can reason about
when a merge goes wrong. If the scale changes, so can this.

The lock is an ``flock`` on a file under ``.iwiki/``, so it is released by the
operating system even if a worker is killed — a lock held by a dead process
would wedge the queue permanently, which is the failure mode a
database-row-based lock invites.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from iwiki.config import IwikiConfig

__all__ = ["Job", "LockTimeout", "RepoLock", "StaleWriteError", "TaskQueue"]

JobStatus = Literal["queued", "running", "done", "failed", "cancelled"]

_QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id        TEXT PRIMARY KEY,
    kind      TEXT NOT NULL,
    payload   TEXT NOT NULL DEFAULT '{}',
    status    TEXT NOT NULL DEFAULT 'queued',
    result    TEXT,
    error     TEXT,
    created   TEXT NOT NULL,
    started   TEXT,
    ended     TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status_idx ON jobs(status, created);
"""


class LockTimeout(TimeoutError):
    """Another writer holds the repo lock."""


class StaleWriteError(RuntimeError):
    """A human edit was based on a version that has since changed.

    Raised instead of overwriting: losing someone's edit silently is worse than
    making them refresh.
    """


class RepoLock:
    """Exclusive write lock on one knowledge base."""

    def __init__(self, config: IwikiConfig) -> None:
        self.path = config.layout.derived / "repo.lock"

    @contextmanager
    def held(self, *, timeout_s: float = 120.0, poll_s: float = 0.1):
        """Acquire the lock, or raise :class:`LockTimeout`."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+")
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockTimeout(
                            f"another writer has held the repo lock for over {timeout_s:.0f}s "
                            f"({self.path})"
                        ) from None
                    time.sleep(poll_s)
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()} {datetime.now(UTC).isoformat()}\n")
            handle.flush()
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()


@dataclass
class Job:
    """One queued unit of work."""

    id: str
    kind: str
    payload: dict[str, Any]
    status: JobStatus = "queued"
    result: dict[str, Any] | None = None
    error: str = ""
    created: str = ""
    started: str | None = None
    ended: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Job:
        return cls(
            id=row["id"],
            kind=row["kind"],
            payload=json.loads(row["payload"] or "{}"),
            status=row["status"],
            result=json.loads(row["result"]) if row["result"] else None,
            error=row["error"] or "",
            created=row["created"],
            started=row["started"],
            ended=row["ended"],
        )


class TaskQueue:
    """Durable job list in ``.iwiki/queue.db``.

    Jobs exist so the web app can report "ingest running, 3 queued" without
    holding an HTTP connection open for a minutes-long task. The queue itself
    is disposable: losing it loses pending work, never knowledge.
    """

    def __init__(self, config: IwikiConfig, *, path: Path | None = None) -> None:
        self.config = config
        self.path = path or config.layout.queue_db
        self.lock = RepoLock(config)
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.executescript(_QUEUE_SCHEMA)
            self._conn.commit()
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def enqueue(self, kind: str, payload: dict[str, Any] | None = None) -> Job:
        job = Job(
            id=f"{kind}-{uuid.uuid4().hex[:10]}",
            kind=kind,
            payload=payload or {},
            created=datetime.now(UTC).isoformat(),
        )
        with self.conn as conn:
            conn.execute(
                "INSERT INTO jobs (id, kind, payload, status, created) VALUES (?,?,?,?,?)",
                (job.id, job.kind, json.dumps(job.payload, default=str), "queued", job.created),
            )
        return job

    def claim(self) -> Job | None:
        """Take the oldest queued job, atomically."""
        with self.conn as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' ORDER BY created LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            now = datetime.now(UTC).isoformat()
            updated = conn.execute(
                "UPDATE jobs SET status='running', started=? WHERE id=? AND status='queued'",
                (now, row["id"]),
            )
            if updated.rowcount == 0:
                return None  # another worker won the race
        job = Job.from_row(row)
        job.status = "running"
        job.started = now
        return job

    def finish(
        self,
        job_id: str,
        *,
        status: JobStatus,
        result: dict[str, Any] | None = None,
        error: str = "",
    ) -> None:
        with self.conn as conn:
            conn.execute(
                "UPDATE jobs SET status=?, result=?, error=?, ended=? WHERE id=?",
                (
                    status,
                    json.dumps(result, default=str) if result is not None else None,
                    error[:4000],
                    datetime.now(UTC).isoformat(),
                    job_id,
                ),
            )

    def get(self, job_id: str) -> Job | None:
        with closing(self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))) as cursor:
            row = cursor.fetchone()
        return Job.from_row(row) if row else None

    def list_jobs(self, *, status: JobStatus | None = None, limit: int = 50) -> list[Job]:
        sql = "SELECT * FROM jobs"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created DESC LIMIT ?"
        params.append(limit)
        with closing(self.conn.execute(sql, params)) as cursor:
            return [Job.from_row(row) for row in cursor]

    def pending_count(self) -> int:
        with closing(
            self.conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE status = 'queued'")
        ) as cursor:
            return int(cursor.fetchone()["n"])

    def cancel(self, job_id: str) -> bool:
        """Cancel a job that has not started. A running job is left alone."""
        with self.conn as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status='cancelled', ended=? WHERE id=? AND status='queued'",
                (datetime.now(UTC).isoformat(), job_id),
            )
        return cursor.rowcount > 0

    def reap_orphans(self) -> int:
        """Mark jobs left ``running`` by a crashed process as failed.

        Called at startup: a job stuck in ``running`` forever would make the
        queue look permanently busy.
        """
        with self.conn as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status='failed', error=?, ended=? WHERE status='running'",
                (
                    "worker exited without finishing this job",
                    datetime.now(UTC).isoformat(),
                ),
            )
        return cursor.rowcount
