"""Run context: budget accounting and the human-approval gate.

``WikiContext`` is passed to ``Runner.run(..., context=...)`` and reaches tools
through ``RunContextWrapper``. It is **never serialized into a prompt**
(design §4.6): repo paths, user identity and budget state are things tools need
and models have no business seeing.

The approval gate is modelled as a protocol with several implementations so the
same pipeline code serves the CLI (interactive prompt), the web app (blocks
until an HTTP call resolves it), and the tests (deterministic auto-approve).
Human-in-the-loop is a permanent part of the design, not a stage to be
automated away (design §7.1), so it gets a first-class abstraction.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from iwiki.config import IwikiConfig
from iwiki.models import IngestPlan

if TYPE_CHECKING:
    from iwiki.db.index import DerivedDB
    from iwiki.repo import WikiRepo

__all__ = [
    "ApprovalDecision",
    "ApprovalGate",
    "AutoApproveGate",
    "BudgetExceeded",
    "BudgetTracker",
    "CallbackGate",
    "DenyGate",
    "PendingApprovalGate",
    "User",
    "WikiContext",
]


@dataclass(frozen=True)
class User:
    """Who is driving this run. Single-user installs can leave the defaults."""

    id: str = "local"
    name: str = "local"


class BudgetExceeded(RuntimeError):
    """A hard spending limit was hit. Raised to abort, not to warn."""


@dataclass
class BudgetTracker:
    """Live token and cost accounting for one run (design §8 lever 5).

    Fed by ``AgentHooks.on_llm_end`` and checked by ``budget_guard``. Daily
    totals are seeded from previously recorded runs so a limit cannot be evaded
    by starting a fresh process.
    """

    config: IwikiConfig
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    calls: int = 0
    day_cost_usd_before: float = 0.0
    day_tokens_before: int = 0
    per_model: dict[str, tuple[int, int]] = field(default_factory=dict)

    def record(self, model: str, tokens_in: int, tokens_out: int) -> None:
        self.calls += 1
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        self.cost_usd += self.config.models.cost_usd(model, tokens_in, tokens_out)
        prior_in, prior_out = self.per_model.get(model, (0, 0))
        self.per_model[model] = (prior_in + tokens_in, prior_out + tokens_out)

    @property
    def total_tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    def overage(self) -> str | None:
        """The limit that has been breached, or None. Pure check, no side effects."""
        limits = self.config.budget
        if not limits.enabled:
            return None
        if self.total_tokens > limits.max_tokens_per_run:
            return (
                f"run token limit exceeded: {self.total_tokens:,} > "
                f"{limits.max_tokens_per_run:,}"
            )
        if self.cost_usd > limits.max_usd_per_run:
            return f"run cost limit exceeded: ${self.cost_usd:.2f} > ${limits.max_usd_per_run:.2f}"
        day_cost = self.day_cost_usd_before + self.cost_usd
        if day_cost > limits.max_usd_per_day:
            return f"daily cost limit exceeded: ${day_cost:.2f} > ${limits.max_usd_per_day:.2f}"
        day_tokens = self.day_tokens_before + self.total_tokens
        if day_tokens > limits.max_tokens_per_day:
            return f"daily token limit exceeded: {day_tokens:,} > {limits.max_tokens_per_day:,}"
        return None

    def check(self) -> None:
        reason = self.overage()
        if reason is not None:
            raise BudgetExceeded(reason)

    def summary(self) -> str:
        return (
            f"{self.tokens_in:,} in / {self.tokens_out:,} out, "
            f"${self.cost_usd:.4f}, {self.calls} call(s)"
        )


@dataclass(frozen=True)
class ApprovalDecision:
    """The outcome of one approval request.

    ``approved_slugs`` lets a human accept part of a plan and reject the rest,
    which is what makes the gate usable on a 13-page plan where one proposal
    looks wrong.
    """

    approved: bool
    approved_slugs: frozenset[str] | None = None
    """None means "all proposed pages". An empty set means none."""
    rejected_slugs: frozenset[str] = frozenset()
    note: str = ""
    decided_by: str = "local"

    def allows(self, slug: str) -> bool:
        if not self.approved:
            return False
        if slug in self.rejected_slugs:
            return False
        return self.approved_slugs is None or slug in self.approved_slugs

    @classmethod
    def accept_all(cls, note: str = "", by: str = "auto") -> ApprovalDecision:
        return cls(approved=True, note=note, decided_by=by)

    @classmethod
    def reject(cls, note: str = "", by: str = "auto") -> ApprovalDecision:
        return cls(approved=False, approved_slugs=frozenset(), note=note, decided_by=by)


@runtime_checkable
class ApprovalGate(Protocol):
    """Blocks a pipeline until a human decides (design §4.2 ③)."""

    async def request(self, plan: IngestPlan, reasons: list[str]) -> ApprovalDecision: ...


class AutoApproveGate:
    """Approves everything. For tests and explicitly trusted batch backfills.

    Never the right choice for web clips or IM exports: those are
    attacker-influenced input, and the gate is one of the four defenses that
    stand between them and the wiki.
    """

    def __init__(self, *, by: str = "auto") -> None:
        self._by = by

    async def request(self, plan: IngestPlan, reasons: list[str]) -> ApprovalDecision:
        return ApprovalDecision.accept_all(note="auto-approved", by=self._by)


class DenyGate:
    """Rejects everything — used for ``--dry-run`` plan previews."""

    async def request(self, plan: IngestPlan, reasons: list[str]) -> ApprovalDecision:
        return ApprovalDecision.reject(note="dry run: no writes performed")


class CallbackGate:
    """Delegates to a callable. The CLI uses this for its interactive prompt."""

    def __init__(self, callback) -> None:
        self._callback = callback

    async def request(self, plan: IngestPlan, reasons: list[str]) -> ApprovalDecision:
        result = self._callback(plan, reasons)
        if asyncio.iscoroutine(result):
            return await result
        return result


class PendingApprovalGate:
    """Parks the pipeline on an ``asyncio.Future`` until someone resolves it.

    This is how the web app implements the gate: ``POST /api/ingest/{run_id}/
    analyze`` leaves the run waiting here, and ``.../approve`` calls
    :meth:`resolve` from the request handler.
    """

    def __init__(self, *, timeout_s: float | None = 3600.0) -> None:
        self._future: asyncio.Future[ApprovalDecision] | None = None
        self._timeout_s = timeout_s
        self.plan: IngestPlan | None = None
        self.reasons: list[str] = []

    @property
    def waiting(self) -> bool:
        return self._future is not None and not self._future.done()

    async def request(self, plan: IngestPlan, reasons: list[str]) -> ApprovalDecision:
        self.plan = plan
        self.reasons = list(reasons)
        self._future = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.wait_for(self._future, timeout=self._timeout_s)
        except TimeoutError:
            return ApprovalDecision.reject(note="approval timed out; no writes performed")

    def resolve(self, decision: ApprovalDecision) -> bool:
        """Hand a decision to the waiting pipeline. False if nobody is waiting."""
        if self._future is None or self._future.done():
            return False
        self._future.set_result(decision)
        return True


@dataclass
class WikiContext:
    """What tools get, and models do not (design §4.6)."""

    config: IwikiConfig
    repo: WikiRepo
    db: DerivedDB
    budget: BudgetTracker
    run_id: str
    user: User = field(default_factory=User)
    approval: ApprovalGate = field(default_factory=AutoApproveGate)

    # Per-run bookkeeping the tool layer maintains.
    scope_slug: str | None = None
    """When set, write tools refuse any other page. The editor stage sets this
    per page so one editor run physically cannot touch its neighbours
    (design §6.3 ``scope_guard``)."""

    touched: set[str] = field(default_factory=set)
    """Slugs written during this run, for the log entry and the reconcile step."""

    pending_slugs: frozenset[str] = frozenset()
    """Every page the approved batch will write. A link to a sibling in the
    same ingest is legitimate even though the target does not exist on disk
    yet, so ``citation_guard`` consults this rather than treating it as dead.
    Scoped to the *approved* set: a link to a page the human rejected is dead,
    and should be refused."""

    pages_read: list[str] = field(default_factory=list)
    """Read trail, used for query read-budget enforcement and trace replay."""

    quarantined: set[str] = field(default_factory=set)
    """Raw paths the injection classifier flagged."""

    notes: list[str] = field(default_factory=list)

    tool_errors: list[str] = field(default_factory=list)
    """Refusals returned by write tools. A tool reports its error to the model
    so it can correct course, but the human needs it too: "the editor made no
    write call" is far less useful than "the editor cited a file that does not
    exist"."""

    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def layout(self):
        return self.config.layout

    def note(self, message: str) -> None:
        self.notes.append(message)

    def tool_error(self, message: str) -> str:
        """Record a tool refusal and return it for the model to read."""
        self.tool_errors.append(message)
        return f"ERROR: {message}"
