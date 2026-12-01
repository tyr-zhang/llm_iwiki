"""Typed contracts between the deterministic code and the models.

Every LLM stage in iwiki returns one of these. They are the reason the pipeline
can be orchestrated in plain Python instead of handed to a model to improvise:
the shape of each handoff is known in advance, so each stage is cacheable,
retryable, and inspectable (design §4.1).

``confidence`` and ``status`` are first-class fields rather than prose hedges,
so uncertainty survives into the knowledge base instead of being flattened by a
model's confident tone (design §3.2).
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator

__all__ = [
    "Answer",
    "Citation",
    "Confidence",
    "Contradiction",
    "Frontmatter",
    "HealthMetrics",
    "IngestPlan",
    "LinkKind",
    "LintFinding",
    "LintReport",
    "PageAction",
    "PageStatus",
    "PageType",
    "ProposedLink",
    "ProposedPage",
    "RunRecord",
    "Severity",
]

PageType = Literal["source", "entity", "concept", "synthesis"]
Confidence = Literal["high", "medium", "low"]
PageStatus = Literal["active", "stale", "contested", "draft"]
PageAction = Literal["create", "update", "merge", "split"]
Severity = Literal["error", "warning", "info"]

# Semantic link types live in derived.db, never in the Markdown (design §3.3).
# `contradicts` and `supersedes` are what make contradiction and staleness
# management possible at all.
LinkKind = Literal["mentions", "defines", "contradicts", "supersedes", "part_of"]

# Actions that must never happen without a human looking at the diff first
# (design §4.2 ③). Destructive or wide-blast-radius operations only.
HIGH_RISK_ACTIONS: frozenset[str] = frozenset({"merge", "split"})


class Frontmatter(BaseModel):
    """The page header contract (design §3.2).

    ``sources`` is mandatory and mechanically verified: a page that cannot be
    traced back to a specific location in ``raw/`` is refused at write time by
    ``citation_guard``. That check is what makes the 100% citation-coverage
    target a property of the system rather than an aspiration.
    """

    model_config = {"extra": "allow"}

    slug: str
    title: str
    type: PageType
    aliases: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    updated: date | None = None
    confidence: Confidence = "medium"
    status: PageStatus = "active"
    ttl_days: int | None = 180
    schema_version: int = 1

    @field_validator("slug")
    @classmethod
    def _slug_shape(cls, value: str) -> str:
        from iwiki.markdown import is_valid_slug

        if not is_valid_slug(value):
            raise ValueError(
                f"invalid slug {value!r}: expected <source|entity|concept|synthesis>/<kebab-name>"
            )
        return value

    @field_validator("aliases", "sources", mode="before")
    @classmethod
    def _coerce_list(cls, value: object) -> object:
        # Models occasionally emit a bare string where a list belongs; that is a
        # formatting slip, not a semantic error, so it is cheaper to absorb it
        # here than to burn a retry round-trip on it.
        if isinstance(value, str):
            return [value]
        if value is None:
            return []
        return value


class ProposedPage(BaseModel):
    """One page the analyst wants created or changed — a proposal, not a write.

    The analyst stage holds no write tools at all, so this object is the only
    thing it can produce. Nothing reaches the wiki until the approval gate and
    then a separate editor run act on it (design §6.2 ①).
    """

    slug: str
    type: PageType
    action: PageAction
    rationale: str = Field(description="Why this page needs to change, in one or two sentences.")
    target_sections: list[str] = Field(
        default_factory=list,
        description="For `update`: only these sections may be touched. Enables "
        "section-level patching instead of whole-page rewrites.",
    )
    evidence: list[str] = Field(
        default_factory=list,
        description="raw/ anchors backing this page, e.g. raw/docs/paper.md#L12-L40.",
    )
    title: str | None = None
    merge_from: list[str] = Field(
        default_factory=list, description="For `merge`: slugs being folded into this page."
    )

    @property
    def is_high_risk(self) -> bool:
        """Whether this proposal needs explicit human sign-off on its own."""
        if self.action in HIGH_RISK_ACTIONS:
            return True
        # A full rewrite of an existing page is the silent-data-loss path
        # (design §11), so an `update` that names no sections counts as risky.
        return self.action == "update" and not self.target_sections


class ProposedLink(BaseModel):
    """A typed edge the analyst wants recorded in the link graph."""

    src: str
    dst: str
    kind: LinkKind = "mentions"


class Contradiction(BaseModel):
    """Two claims that cannot both be true.

    Routed to ``wiki/_inbox/`` for human adjudication rather than resolved by
    the model: picking a winner between conflicting sources is a judgement
    call, and getting it wrong plants an error that every later query inherits.
    """

    page_a: str
    page_b: str
    claim_a: str
    claim_b: str
    evidence: list[str] = Field(default_factory=list)
    suggested_resolution: str = ""


class IngestPlan(BaseModel):
    """The analyst's complete output for one source (design §4.2 ②).

    Produced before a single byte is written, which is what makes the plan
    reviewable as a diff preview and the cost predictable up front.
    """

    source_slug: str = ""
    source_title: str = ""
    source_summary: str = ""
    entities: list[ProposedPage] = Field(default_factory=list)
    concepts: list[ProposedPage] = Field(default_factory=list)
    syntheses: list[ProposedPage] = Field(default_factory=list)
    links: list[ProposedLink] = Field(default_factory=list)
    contradictions: list[Contradiction] = Field(default_factory=list)
    needs_human: list[str] = Field(
        default_factory=list, description="Anything the analyst could not settle on its own."
    )

    def all_pages(self) -> list[ProposedPage]:
        """Every proposed page, source page first so it exists to link to."""
        return [*self.syntheses, *self.entities, *self.concepts]

    @property
    def est_pages_touched(self) -> int:
        return len(self.all_pages())

    def requires_approval(self, *, bulk_threshold: int) -> list[str]:
        """Reasons this plan cannot be auto-approved; empty means it can.

        Graded approval is a deliberate design choice, not a convenience:
        confirmation fatigue is itself a vulnerability, so the gate stays quiet
        for routine work and interrupts only where damage would be real
        (design §7.1).
        """
        reasons: list[str] = []
        pages = self.all_pages()
        if len(pages) >= bulk_threshold:
            reasons.append(f"touches {len(pages)} pages (threshold {bulk_threshold})")
        risky = [p for p in pages if p.is_high_risk]
        for page in risky:
            if page.action in HIGH_RISK_ACTIONS:
                reasons.append(f"{page.action} {page.slug}")
            else:
                reasons.append(f"whole-page rewrite of {page.slug} (no target_sections)")
        if self.contradictions:
            reasons.append(f"{len(self.contradictions)} contradiction(s) found")
        if self.needs_human:
            reasons.append(f"{len(self.needs_human)} item(s) flagged needs_human")
        return reasons


class Citation(BaseModel):
    """Evidence for one assertion in an answer, traceable to raw/."""

    page: str
    raw_anchor: str | None = None
    quote: str = ""


class Answer(BaseModel):
    """A query result (design §4.3)."""

    text: str
    citations: list[Citation] = Field(default_factory=list)
    confidence: Confidence = "medium"
    gaps: list[str] = Field(
        default_factory=list,
        description="Parts of the question the wiki could not answer. These become "
        "the 'sources wanted' list that drives the next ingest.",
    )
    worth_archiving: bool = False
    pages_read: list[str] = Field(default_factory=list)


class LintFinding(BaseModel):
    """One health problem found in the knowledge base."""

    check: str
    severity: Severity = "warning"
    slug: str | None = None
    message: str = ""
    auto_fixable: bool = False
    suggested_patch: str | None = None
    related: list[str] = Field(
        default_factory=list,
        description="Other slugs or raw paths involved, e.g. the other side of a "
        "near-duplicate pair.",
    )

    @property
    def finding_id(self) -> str:
        import hashlib

        digest = hashlib.sha256(f"{self.check}|{self.slug}|{self.message}".encode()).hexdigest()
        return digest[:12]


class LintReport(BaseModel):
    findings: list[LintFinding] = Field(default_factory=list)
    stage: Literal["structural", "semantic", "enrich", "all"] = "all"
    pages_checked: int = 0

    def by_severity(self, severity: Severity) -> list[LintFinding]:
        return [f for f in self.findings if f.severity == severity]

    @property
    def auto_fixable(self) -> list[LintFinding]:
        return [f for f in self.findings if f.auto_fixable]


class HealthMetrics(BaseModel):
    """The §9 dashboard numbers, all computed by SQL over derived.db."""

    total_pages: int = 0
    citation_coverage: float = 0.0
    orphan_rate: float = 0.0
    link_density: float = 0.0
    open_contradictions: int = 0
    stale_rate: float = 0.0
    schema_lag_pages: int = 0
    by_type: dict[str, int] = Field(default_factory=dict)

    def targets(self) -> dict[str, tuple[float, bool]]:
        """Metric -> (value, meets design §9 target)."""
        return {
            "citation_coverage": (self.citation_coverage, self.citation_coverage >= 1.0),
            "orphan_rate": (self.orphan_rate, self.orphan_rate < 0.05),
            "link_density": (self.link_density, 4.0 <= self.link_density <= 8.0),
            "open_contradictions": (float(self.open_contradictions), self.open_contradictions == 0),
            "stale_rate": (self.stale_rate, self.stale_rate < 0.10),
        }


class RunRecord(BaseModel):
    """One row of the cost panel (design §7.3 ⑥)."""

    run_id: str
    op: Literal["ingest", "query", "lint", "rebuild"]
    source: str | None = None
    status: str = "running"
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    started: str = ""
    ended: str | None = None
    pages_touched: int = 0
