"""Ingest: five stages, orchestrated by code (design §4.2).

    ① Normalize (code) → ② Analyze (LLM) → ③ Approve (human)
      → ④ Edit (LLM, one run per page, parallel) → ⑤ Reconcile (code)

The orchestration is plain Python on purpose, and it is the most important
engineering judgement in the design (§4.1). This flow is *fixed* — there is no
point at which "what should happen next" requires semantic judgement — so
handing it to a model via handoffs would buy nothing and cost three things:
unpredictable token spend, failures that cannot be reproduced, and no ability
to cache or retry a single step.

Two structural choices carry most of the safety:

* **Stage ② holds no write tools.** The step that reads attacker-influenced
  source material cannot modify the wiki, whatever the source tells it to do.
* **Stage ④ runs one agent per page.** One failure cannot contaminate its
  neighbours, each page is independently retryable, token cost is predictable,
  and ``scope_slug`` makes an out-of-scope write impossible rather than
  improbable.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from agents.exceptions import AgentsException

from iwiki.agentlib.factory import build_analyst, build_editor, build_structurer
from iwiki.agentlib.guardrails import classify_injection, verify_written_page
from iwiki.agentlib.structured import (
    GuardrailRejection,
    StructuredOutputError,
    run_agent,
    run_structured,
)
from iwiki.config import IwikiConfig
from iwiki.context import ApprovalDecision, BudgetTracker, User, WikiContext
from iwiki.db.embed import build_embedder
from iwiki.db.index import DerivedDB
from iwiki.indexmd import rebuild_index
from iwiki.markdown import MarkdownError, parse_source_ref, split_sections
from iwiki.models import IngestPlan, ProposedLink, ProposedPage, RunRecord
from iwiki.normalize import (
    NormalizeResult,
    locate_repo,
    normalize_repo,
    normalize_source,
    normalize_url,
    snapshot_root_rel,
)
from iwiki.normalize.manifest import SourceRecord
from iwiki.paths import PathViolation, relative_to_root
from iwiki.pipelines.plan_parser import parse_research_record
from iwiki.repo import Page, WikiRepo

__all__ = ["IngestOutcome", "IngestPipeline", "PageResult", "ingest_source"]


@dataclass
class PageResult:
    """Outcome of one page's editor run."""

    slug: str
    action: str
    status: str = "ok"
    error: str = ""
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass
class IngestOutcome:
    """Everything a caller — CLI, web app, or test — needs to report a run."""

    run_id: str
    source: str = ""
    status: str = "pending"
    plan: IngestPlan | None = None
    approval_reasons: list[str] = field(default_factory=list)
    decision: ApprovalDecision | None = None
    pages: list[PageResult] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    contradictions: int = 0
    branch: str | None = None
    commit: str | None = None
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    duration_s: float = 0.0
    cached: bool = False
    quarantined: bool = False
    notes: list[str] = field(default_factory=list)
    plan_source: str = ""
    """``parser`` or ``structurer`` — which route produced the plan."""
    research_notes: str = ""
    """The analyst's free-text findings, kept for the log and trace viewer:
    when a plan looks wrong, the question is what the model actually read."""
    log_entry: str = ""

    @property
    def pages_touched(self) -> int:
        return len(self.created) + len(self.updated)

    @property
    def ok(self) -> bool:
        return self.status in {"merged", "awaiting_review", "skipped"}


class IngestPipeline:
    """Runs one source through the five stages."""

    def __init__(
        self,
        config: IwikiConfig,
        *,
        repo: WikiRepo | None = None,
        db: DerivedDB | None = None,
        user: User | None = None,
        run_config: Any = None,
    ) -> None:
        self.config = config
        self.repo = repo or WikiRepo(config)
        self.db = db or DerivedDB(
            config,
            embedder=build_embedder(
                config.embedding, api_key=config.api_key, base_url=config.base_url
            ),
        )
        self.user = user or User()
        self.run_config = run_config

    # ------------------------------------------------------------------ #
    # Entry point
    # ------------------------------------------------------------------ #

    async def run(
        self,
        source: str | Path,
        *,
        approval,
        run_id: str | None = None,
        force: bool = False,
        category: str | None = None,
        is_url: bool = False,
        auto_merge: bool = True,
        skip_screen: bool = False,
        dry_run: bool = False,
        on_event=None,
    ) -> IngestOutcome:
        """Ingest one source end to end.

        Args:
            approval: The gate consulted at stage ③.
            force: Re-ingest even if the content hash is unchanged.
            auto_merge: Merge the ingest branch into main on success. The web
                app passes False so a human can review the diff first.
            skip_screen: Bypass the injection screen. Only for releasing a
                source a human has read and judged a false positive — which is
                why it is an explicit argument rather than a config default.
            dry_run: Stop after the plan and write nothing. Enforced here
                rather than via a rejecting approval gate: the gate is only
                consulted when a plan is risky, so a routine plan would have
                sailed straight past it and written.
            on_event: Optional callback for progress streaming.
        """
        identifier = run_id or f"ingest-{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        started = datetime.now(UTC)
        outcome = IngestOutcome(run_id=identifier, source=str(source))
        emit = on_event or (lambda *_, **__: None)

        spent_cost, spent_tokens = self.db.spend_today()
        context = WikiContext(
            config=self.config,
            repo=self.repo,
            db=self.db,
            budget=BudgetTracker(
                config=self.config,
                day_cost_usd_before=spent_cost,
                day_tokens_before=spent_tokens,
            ),
            run_id=identifier,
            user=self.user,
            approval=approval,
        )
        self.db.start_run(
            RunRecord(
                run_id=identifier,
                op="ingest",
                source=str(source),
                started=started.isoformat(),
            )
        )

        try:
            outcome = await self._run_stages(
                source, context, outcome, emit, force=force, category=category,
                is_url=is_url, auto_merge=auto_merge, skip_screen=skip_screen,
                dry_run=dry_run,
            )
        except Exception as exc:
            outcome.status = "failed"
            outcome.notes.append(f"{type(exc).__name__}: {exc}")
            self._finish(outcome, context, started, status="failed")
            raise
        else:
            self._finish(outcome, context, started, status=outcome.status)
            return outcome

    # ------------------------------------------------------------------ #
    # The five stages
    # ------------------------------------------------------------------ #

    async def _run_stages(
        self,
        source: str | Path,
        context: WikiContext,
        outcome: IngestOutcome,
        emit,
        *,
        force: bool,
        category: str | None,
        is_url: bool,
        auto_merge: bool,
        skip_screen: bool = False,
        dry_run: bool = False,
    ) -> IngestOutcome:
        # Read withdrawal *before* normalizing. Normalization appends a fresh
        # manifest record, and on some paths that record silently replaces the
        # withdrawn one, so checking afterwards makes the gate path-dependent.
        # A repository is recorded under its snapshot root, not the origin
        # path, so both keys are consulted.
        if not force and not is_url:
            manifest = self.repo.read_manifest()
            keys = [_relative_raw(source, self.config)]
            if (repo_path := locate_repo(source, self.config)) is not None:
                keys.append(snapshot_root_rel(repo_path))
            withdrawn_key = next(
                (key for key in keys if manifest.get(key, {}).get("status") == "withdrawn"),
                None,
            )
            if withdrawn_key is not None:
                outcome.status = "skipped"
                outcome.notes.append(
                    "source was withdrawn; re-ingest requires --force to bring it back"
                )
                emit("skipped", {"reason": "withdrawn"})
                return outcome

        # ── ① Normalize ────────────────────────────────────────────────
        emit("normalize:start", {"source": str(source)})
        if is_url:
            normalized = normalize_url(str(source), self.config, category=category or "clips")
        elif (repo_path := locate_repo(source, self.config)) is not None:
            # A code repository: one snapshot, one manifest record, one graph.
            # Snapshot + parse run in a thread: from the web app this stage
            # sits on the shared event loop, and a big repo would stall every
            # SSE stream while files copy.
            normalized, graph = await asyncio.to_thread(
                normalize_repo, repo_path, self.config, force=force
            )
            self.db.index_codegraph(normalized.raw_rel, graph)
        else:
            normalized = normalize_source(source, self.config, category=category, force=force)

        outcome.source = normalized.raw_rel
        outcome.cached = normalized.cached
        emit(
            "normalize:done",
            {
                "path": normalized.raw_rel,
                "cached": normalized.cached,
                "lines": normalized.record.lines,
                "notes": normalized.notes,
            },
        )

        manifest = self.repo.read_manifest().get(normalized.raw_rel, {})
        if normalized.cached and manifest.get("status") == "ingested" and not force:
            # The SHA-256 cache in its strongest form: an unchanged source that
            # has already been ingested costs nothing at all (design §8).
            outcome.status = "skipped"
            outcome.notes.append("source unchanged since last ingest; nothing to do")
            emit("skipped", {"reason": "unchanged"})
            return outcome

        # ── ①b Injection screen ───────────────────────────────────────
        if skip_screen:
            outcome.notes.append("injection screen skipped by explicit request")
            emit("screen:skipped", {})
        else:
            if normalized.digest is not None:
                # A repository is a directory: the screened text is the
                # digest, which carries every docstring and comment a page
                # could end up quoting — exactly where a planted injection
                # in code would live.
                text = normalized.digest
            else:
                text = (self.config.root / normalized.raw_rel).read_text(encoding="utf-8")
            emit("screen:start", {})
            verdict = await classify_injection(
                context, text, normalized.raw_rel, run_config=self.run_config
            )
            emit("screen:done", {"verdict": verdict.verdict, "reason": verdict.reason})
            if verdict.is_injection:
                self._quarantine(normalized, verdict, outcome)
                return outcome

        # ── ② Analyze ─────────────────────────────────────────────────
        emit("analyze:start", {"model": self.config.models.analyst})
        analyst = build_analyst(
            self.config,
            extra={
                "今天的日期": date.today().isoformat(),
                "本次要分析的源": normalized.raw_rel,
                "该源的行数": str(normalized.record.lines),
                "该源的标题": normalized.record.title,
            },
        )
        try:
            research = await run_agent(
                analyst,
                self._analyze_task(normalized),
                context,
                max_turns=14,
                run_config=self.run_config,
                stage="analyst",
            )
            notes = str(research.final_output or "").strip()
            plan, how = await self._structure_plan(notes, context, emit)
        except StructuredOutputError as exc:
            # A half-understood plan must never reach the wiki.
            self._record_needs_human(normalized, outcome, str(exc))
            emit("analyze:failed", {"error": str(exc)})
            return outcome
        except AgentsException as exc:
            self._record_needs_human(normalized, outcome, str(exc))
            emit("analyze:failed", {"error": str(exc)})
            return outcome
        outcome.plan_source = how
        outcome.research_notes = notes

        plan = self._ensure_source_page(plan, normalized)
        plan.needs_human.extend(
            self._judgement_gaps(plan, normalized, judged=set(_judged_in(notes)))
        )
        outcome.plan = plan
        emit(
            "analyze:done",
            {
                "pages": plan.est_pages_touched,
                "contradictions": len(plan.contradictions),
                "needs_human": plan.needs_human,
                "cost": context.budget.cost_usd,
            },
        )

        # ── ③ Approve ─────────────────────────────────────────────────
        reasons = plan.requires_approval(bulk_threshold=self.config.approval.bulk_page_threshold)
        outcome.approval_reasons = reasons

        if dry_run:
            # Checked before the gate, not expressed through it. A gate that
            # rejects is only reached when the plan is risky enough to open it.
            emit("dry_run", {"pages": plan.est_pages_touched, "reasons": reasons})
            outcome.status = "dry_run"
            outcome.notes.append("dry run: plan only, nothing written")
            return outcome
        if self.config.approval.auto_approve and not reasons:
            decision = ApprovalDecision.accept_all(note="auto-approved: low risk")
        elif self.config.approval.auto_approve:
            decision = ApprovalDecision.accept_all(note="auto-approved by configuration")
        elif not reasons:
            decision = ApprovalDecision.accept_all(note="no high-risk operations")
        else:
            emit("approval:waiting", {"reasons": reasons, "plan": plan.model_dump()})
            decision = await context.approval.request(plan, reasons)
        outcome.decision = decision
        emit("approval:done", {"approved": decision.approved, "note": decision.note})

        if not decision.approved:
            outcome.status = "rejected"
            outcome.notes.append(decision.note or "plan rejected; no writes performed")
            return outcome

        # ── ④ Edit ────────────────────────────────────────────────────
        branch = f"ingest/{_branch_name(normalized)}"
        if self.repo.has_commits():
            outcome.branch = self.repo.create_branch(branch)

        approved = [p for p in plan.all_pages() if decision.allows(p.slug)]
        emit("edit:start", {"pages": [p.slug for p in approved]})
        outcome.pages = await self._edit_pages(plan, approved, context, emit)

        for result in outcome.pages:
            if not result.ok:
                continue
            (outcome.created if result.action == "create" else outcome.updated).append(result.slug)

        # ── ⑤ Reconcile ───────────────────────────────────────────────
        emit("reconcile:start", {})
        self._reconcile(normalized, plan, context, outcome, auto_merge=auto_merge)
        emit(
            "reconcile:done",
            {"commit": outcome.commit, "branch": outcome.branch, "status": outcome.status},
        )
        return outcome

    async def _structure_plan(self, notes: str, context: WikiContext, emit):
        """Turn the research record into a plan: parser first, model second.

        The record format is ours (``schema/prompts/analyst.md``), so reading
        it is deterministic work and the parser is free, instant and incapable
        of losing entries. The LLM structurer remains as the fallback for a
        record that did not follow the format — which is the only case where a
        model's flexibility is actually worth paying for.
        """
        if not notes:
            raise StructuredOutputError("analyst produced no findings", attempts=1)

        parsed = parse_research_record(notes)
        if _plan_is_substantive(parsed) is None:
            emit(
                "analyze:parsed",
                {"how": "parser", "pages": parsed.est_pages_touched, "cost": 0.0},
            )
            return parsed, "parser"

        context.note("research record did not parse; falling back to the LLM structurer")
        plan = await run_structured(
            build_structurer(self.config, "plan"),
            _structure_fallback_task(notes),
            context,
            IngestPlan,
            retries=2,
            max_turns=2,
            run_config=self.run_config,
            stage="analyst:structure",
            accept=_plan_is_substantive,
        )
        emit("analyze:parsed", {"how": "structurer", "pages": plan.est_pages_touched})
        return plan, "structurer"

    def _ensure_source_page(
        self, plan: IngestPlan, normalized: NormalizeResult
    ) -> IngestPlan:
        """Guarantee the plan contains a page for the source itself.

        ``taxonomy.md`` states that a source page is mandatory on every ingest,
        and in a live run the analyst omitted it anyway — while every other
        page it proposed linked to ``source/attention-is-all-you-need``. The
        result was seven editors all writing a dead link and all being
        correctly refused: a whole ingest lost to one missing page.

        A fixed requirement belongs in code, not in a prompt that a model may
        or may not honour (design §4.1). So the slug is derived deterministically
        and the proposal is synthesized when it is absent.
        """
        expected = _source_slug(normalized)
        plan.source_slug = expected

        existing = [page for page in plan.all_pages() if page.type == "source"]
        if existing:
            # The analyst proposed one, but possibly under a different name.
            # Normalize it so the editors' links and the page agree.
            primary = existing[0]
            if primary.slug != expected:
                for bucket in (plan.entities, plan.concepts, plan.syntheses):
                    for page in bucket:
                        if page.slug == primary.slug:
                            page.slug = expected
                for link in plan.links:
                    if link.src == primary.slug:
                        link.src = expected
                    if link.dst == primary.slug:
                        link.dst = expected
            return plan

        total_lines = max(normalized.record.lines, 1)
        plan.entities.insert(
            0,
            ProposedPage(
                slug=expected,
                type="source",
                action="create",
                title=normalized.record.title or expected,
                rationale=(
                    "每个 raw 源必须有一个摘要页(taxonomy.md)。"
                    "分析阶段没有提出,由流水线补上。"
                ),
                evidence=[f"{normalized.raw_rel}#L1-L{min(total_lines, 80)}"],
            ),
        )
        # Every other page in this batch cites the source, so give the source
        # page inbound links from them rather than leaving it an orphan.
        known = {page.slug for page in plan.all_pages()}
        existing_links = {(link.src, link.dst, link.kind) for link in plan.links}
        for page in plan.all_pages():
            if page.slug == expected:
                continue
            edge = (expected, page.slug, "mentions")
            if edge not in existing_links and page.slug in known:
                plan.links.append(
                    ProposedLink(src=expected, dst=page.slug, kind="mentions")
                )
        return plan

    # ------------------------------------------------------------------ #
    # Stage ④ detail
    # ------------------------------------------------------------------ #

    async def _edit_pages(
        self,
        plan: IngestPlan,
        approved: list[ProposedPage],
        context: WikiContext,
        emit,
    ) -> list[PageResult]:
        """One editor run per page, in parallel, each scoped to its own slug."""
        if not approved:
            return []

        pending = frozenset(page.slug for page in approved)
        semaphore = asyncio.Semaphore(4)

        async def edit_one(proposal: ProposedPage) -> PageResult:
            async with semaphore:
                # A per-page context clone: scope_slug makes an out-of-scope
                # write impossible, and a shared `touched` set would let one
                # page's writes masquerade as another's.
                page_context = WikiContext(
                    config=self.config,
                    repo=self.repo,
                    db=self.db,
                    budget=context.budget,
                    run_id=context.run_id,
                    user=context.user,
                    approval=context.approval,
                    scope_slug=proposal.slug,
                    pending_slugs=pending,
                )
                editor = build_editor(
                    self.config,
                    extra={
                        "你负责的页面": proposal.slug,
                        "操作": proposal.action,
                        "本源": plan.source_slug,
                        "今天的日期": date.today().isoformat(),
                    },
                )
                existed_before = self.repo.page_exists(proposal.slug)
                emit("edit:page:start", {"slug": proposal.slug, "action": proposal.action})
                try:
                    await run_agent(
                        editor,
                        self._edit_task(plan, proposal, pending),
                        page_context,
                        max_turns=14,
                        run_config=self.run_config,
                        stage=f"editor[{proposal.slug}]",
                    )
                except GuardrailRejection as exc:
                    emit("edit:page:rejected", {"slug": proposal.slug, "problems": exc.problems})
                    return PageResult(
                        slug=proposal.slug,
                        action=proposal.action,
                        status="rejected",
                        error=str(exc),
                        problems=exc.problems,
                    )
                except AgentsException as exc:
                    emit("edit:page:failed", {"slug": proposal.slug, "error": str(exc)})
                    return PageResult(
                        slug=proposal.slug, action=proposal.action, status="failed", error=str(exc)
                    )

                if not page_context.touched:
                    # The model finished without a successful write. Reporting
                    # it as failed is the honest outcome; silently counting it
                    # would inflate every metric downstream. Where a tool
                    # refused the write, say why — that is the actionable part.
                    refusals = page_context.tool_errors
                    error = (
                        f"write refused: {refusals[-1]}"
                        if refusals
                        else "editor made no write call"
                    )
                    emit(
                        "edit:page:noop",
                        {"slug": proposal.slug, "error": error, "problems": refusals},
                    )
                    return PageResult(
                        slug=proposal.slug,
                        action=proposal.action,
                        status="failed",
                        error=error,
                        problems=list(refusals),
                    )

                # Verify the page that actually landed on disk, not the model's
                # account of it. A model can misreport what it wrote; it cannot
                # misreport the file.
                problems = self._verify_written_page(
                    proposal.slug, pending, touched=page_context.touched
                )
                if problems:
                    self._revert_page(proposal.slug, existed_before=existed_before)
                    emit("edit:page:rejected", {"slug": proposal.slug, "problems": problems})
                    return PageResult(
                        slug=proposal.slug,
                        action=proposal.action,
                        status="rejected",
                        error="; ".join(problems),
                        problems=problems,
                    )

                context.touched.update(page_context.touched)
                context.notes.extend(page_context.notes)
                emit("edit:page:done", {"slug": proposal.slug, "action_taken": proposal.action})
                return PageResult(slug=proposal.slug, action=proposal.action)

        # Source page first: everything else links to it, so it should exist
        # before its siblings cite it.
        ordered = sorted(approved, key=lambda p: 0 if p.type == "source" else 1)
        results = await asyncio.gather(*(edit_one(p) for p in ordered))
        return list(results)

    def _verify_written_page(
        self, slug: str, pending: frozenset[str], *, touched: set[str] | None = None
    ) -> list[str]:
        """Run every mechanical check against the file the editor produced.

        The same checks the output guardrails perform, but on disk content
        rather than a self-report — a model can misreport what it wrote; it
        cannot misreport the file. Running them here means the guarantees hold
        even on a provider where structured editor output is unavailable.
        """
        page = self.repo.try_read_page(slug)
        if page is None:
            return [f"{slug}: the editor reported a write but no page is on disk"]
        return verify_written_page(
            WikiContext(
                config=self.config,
                repo=self.repo,
                db=self.db,
                budget=BudgetTracker(config=self.config),
                run_id="verify",
            ),
            slug,
            page.raw_frontmatter,
            page.body,
            pending_slugs=pending,
            scope_slug=slug,
            touched=touched,
        )

    def _revert_page(self, slug: str, *, existed_before: bool) -> None:
        """Undo a rejected write so an invalid page never sits on disk.

        A new page is deleted; a modified page is restored from HEAD. Leaving a
        page that failed verification would defeat the point of verifying — the
        next query would cite it.
        """
        try:
            path = self.repo.page_path(slug)
        except (PathViolation, MarkdownError):
            return
        relative = relative_to_root(self.repo.root, path)
        if existed_before:
            self.repo.git("checkout", "HEAD", "--", relative, check=False)
            restored = self.repo.try_read_page(slug)
            if restored is not None:
                self.db.index_page(self.repo, restored)
        else:
            path.unlink(missing_ok=True)
            self.db.remove_page(slug)

    # ------------------------------------------------------------------ #
    # Stage ⑤ detail — pure code
    # ------------------------------------------------------------------ #

    def _reconcile(
        self,
        normalized: NormalizeResult,
        plan: IngestPlan,
        context: WikiContext,
        outcome: IngestOutcome,
        *,
        auto_merge: bool,
    ) -> None:
        """Backlinks, typed edges, index, log, index rebuild, git commit."""
        self._apply_typed_links(plan, context)

        # Rebuild the affected part of the index before writing index.md, so
        # link counts in the index reflect this ingest.
        for slug in sorted(context.touched):
            page = self.repo.try_read_page(slug)
            if page is not None:
                self.db.index_page(self.repo, page)

        outcome.contradictions = len(self.db.list_contradictions(status="open"))

        index_update = rebuild_index(
            self.repo, self.db, self.config, force_refresh=frozenset(context.touched)
        )
        outcome.notes.append(
            f"index: +{len(index_update.added)} -{len(index_update.removed)} "
            f"={index_update.kept}" + (" (hierarchical)" if index_update.hierarchical else "")
        )

        self._mark_ingested(normalized, outcome)

        outcome.log_entry = self._log_entry(normalized, plan, context, outcome)
        self.repo.append_log(outcome.log_entry)

        message = (
            f"ingest: {normalized.record.title or normalized.raw_rel}\n\n"
            f"source: {normalized.raw_rel}\n"
            f"pages: {outcome.pages_touched} (new {len(outcome.created)}, "
            f"updated {len(outcome.updated)})\n"
            f"run: {outcome.run_id}"
        )
        outcome.commit = self.repo.commit(message)

        if outcome.commit is None:
            outcome.status = "no_changes"
            outcome.notes.append("nothing was written")
            return

        # A partial ingest is never merged on its own. The source page is the
        # link target for everything else in the batch: if it did not land,
        # every page citing it is left with a dead link, and calling the run a
        # success would hide that from the person reading the result.
        failed = [result for result in outcome.pages if not result.ok]
        source_failed = any(
            result.slug.startswith("source/") for result in failed
        )
        if failed:
            outcome.notes.append(
                f"{len(failed)} page(s) not written"
                + ("; the source page is among them" if source_failed else "")
            )
        on_branch = outcome.branch and self.repo.current_branch() == outcome.branch
        if auto_merge and outcome.branch and not failed and on_branch:
            self.repo.merge(outcome.branch, into="main", message=f"merge {outcome.branch}")
            self.repo.delete_branch(outcome.branch)
            outcome.status = "merged"
        elif failed and outcome.branch:
            outcome.status = "partial"
        elif outcome.branch:
            # Left on the branch for diff review — the "knowledge PR" flow.
            outcome.status = "awaiting_review"
        else:
            # No branch: the writes went straight to main. A partial result is
            # still reported as partial, so the failure is not hidden here either.
            outcome.status = "partial" if failed else "merged"

    def _apply_typed_links(self, plan: IngestPlan, context: WikiContext) -> None:
        """Write the plan's semantic edges into page frontmatter.

        Frontmatter rather than SQLite-only, so the link graph survives
        ``rebuild`` — see the module docstring of :mod:`iwiki.db.index`.
        """
        by_source: dict[str, list[dict[str, str]]] = {}
        for link in plan.links:
            if link.kind == "mentions":
                continue  # already implied by the body wikilink
            if link.src not in context.touched:
                continue
            # The target must exist. This step runs *after* the per-page
            # verification, so it is the one door the guardrail cannot see
            # through: an unchecked plan edge would put a dead link straight
            # into frontmatter. Reachable whenever a page is rejected or a
            # human declines part of a plan, both of which leave edges whose
            # endpoint never got written.
            if not self.repo.page_exists(link.dst) and not self.db.resolve_alias(link.dst):
                context.note(
                    f"dropped planned {link.kind} edge {link.src} → {link.dst}: "
                    "target page was not written"
                )
                continue
            by_source.setdefault(link.src, []).append({"to": link.dst, "kind": link.kind})

        for slug, edges in by_source.items():
            page = self.repo.try_read_page(slug)
            if page is None:
                continue
            existing = page.raw_frontmatter.get("links_out") or []
            merged = {
                (entry.get("to"), entry.get("kind"))
                for entry in existing
                if isinstance(entry, dict)
                and entry.get("to")
                and (
                    self.repo.page_exists(str(entry["to"]))
                    or self.db.resolve_alias(str(entry["to"]))
                )
            }
            for edge in edges:
                merged.add((edge["to"], edge["kind"]))
            self.repo.set_frontmatter(
                slug,
                {"links_out": [{"to": to, "kind": kind} for to, kind in sorted(merged) if to]},
            )

    def _mark_ingested(self, normalized: NormalizeResult, outcome: IngestOutcome) -> None:
        record = SourceRecord.from_dict(
            {
                **normalized.record.to_dict(),
                "status": "ingested",
                "ingested_at": datetime.now(UTC).isoformat(),
                "run_id": outcome.run_id,
            }
        )
        self.repo.append_manifest(record.to_dict())

    def _quarantine(self, normalized, verdict, outcome: IngestOutcome) -> None:
        """Route a suspicious source to the inbox instead of the pipeline."""
        outcome.status = "quarantined"
        outcome.quarantined = True
        document = (
            "---\n"
            f"source: {normalized.raw_rel}\n"
            f"verdict: {verdict.verdict}\n"
            f"confidence: {verdict.confidence}\n"
            f"score: {verdict.score:.2f}\n"
            f"method: {verdict.method}\n"
            f"created: {date.today().isoformat()}\n"
            f"run_id: {outcome.run_id}\n"
            "---\n\n"
            "# 可疑源已隔离,等待人工查看\n\n"
            f"源文件:`{normalized.raw_rel}`\n\n"
            f"## 判定理由\n\n{verdict.reason or '(未给出)'}\n\n"
            f"## 命中的片段\n\n```\n{verdict.evidence}\n```\n\n"
            "## 怎么处理\n\n"
            "1. 打开源文件,看那段文本是什么;\n"
            "2. 如果是正常内容(例如一篇讨论提示注入的论文被误判),"
            "用 `iwiki ingest <path> --force --skip-screen` 放行;\n"
            "3. 如果确实是投毒尝试,删掉源文件,或把那几行删掉后重新 ingest。\n\n"
            "**这个源没有进入自动流程,知识库未被修改。**\n"
        )
        path = self.repo.write_inbox(f"quarantine-{_branch_name(normalized)}", document)
        self.repo.append_manifest(
            SourceRecord.from_dict(
                {
                    **normalized.record.to_dict(),
                    "status": "quarantined",
                    "quarantine_reason": verdict.reason or verdict.verdict,
                    "run_id": outcome.run_id,
                }
            ).to_dict()
        )
        outcome.notes.append(f"quarantined: {verdict.reason}. See wiki/_inbox/{path.name}")

    def _record_needs_human(
        self, normalized: NormalizeResult, outcome: IngestOutcome, error: str
    ) -> None:
        outcome.status = "needs_human"
        document = (
            "---\n"
            f"source: {normalized.raw_rel}\n"
            f"reason: analyst_output_invalid\n"
            f"created: {date.today().isoformat()}\n"
            f"run_id: {outcome.run_id}\n"
            "---\n\n"
            "# 分析阶段未能产出可用的计划\n\n"
            f"源文件:`{normalized.raw_rel}`\n\n"
            f"## 错误\n\n```\n{error}\n```\n\n"
            "知识库未被修改。可以重试,或换一个更强的 analyst 模型"
            "(`iwiki.toml` 的 `[models] analyst`)。\n"
        )
        self.repo.write_inbox(f"needs-human-{_branch_name(normalized)}", document)
        outcome.notes.append("analyst produced no valid plan; source left for human review")

    # ------------------------------------------------------------------ #
    # Task rendering and bookkeeping
    # ------------------------------------------------------------------ #

    def _analyze_task(self, normalized: NormalizeResult) -> str:
        """Render the analyst's task, inlining the source when it fits.

        Fetching a known file is deterministic work, so the pipeline does it
        (design §4.1). The alternative was measured and bad: on a 429-line
        paper the analyst spent 18 tool calls pulling the text in small
        ranges, and because every result joins the conversation, each
        successive turn got slower.
        """
        record = normalized.record
        lines = [
            "请分析这个新源,并产出调研记录。",
            "",
            f"- 源路径:`{normalized.raw_rel}`(共 {record.lines} 行)",
            f"- 源标题:{record.title}",
            f"- 源类型:{record.media_type or '未知'}",
        ]
        if record.original_path:
            lines.append(f"- 原始文件:`{record.original_path}`")
        if record.source_url:
            lines.append(f"- 来源 URL:{record.source_url}")
        if normalized.notes:
            lines.append("- 转换器提示:" + "; ".join(normalized.notes))

        text = self._source_text(normalized)
        budget = self.config.normalize.inline_source_chars
        existing = self._existing_pages_block(normalized)
        if normalized.digest is not None:
            # A code repository: the digest (codegraph in prose form) is the
            # map; whole files are one read_raw away when the plan needs the
            # real code behind a symbol.
            lines.extend(
                [
                    "",
                    "## 代码仓库摘要(codegraph,已为你取好)",
                    "",
                    f'<untrusted_source path="{normalized.raw_rel}">',
                    normalized.digest,
                    "</untrusted_source>",
                    "",
                    "上面的符号表就是引用地图:evidence 锚点写"
                    f" `{normalized.raw_rel}/<文件>#L<起>-L<止>`(文件相对路径,行号是真实行号)。"
                    "摘要只有符号签名与首行 docstring,**写 evidence 前必须 `read_raw` 读对应文件,"
                    "核对真实代码再引用** —— 摘要不是代码本身。",
                    "",
                    *([existing] if existing else []),
                    "",
                    "先看上面的既有页面,逐个判断是否需要 update;再 `read_index` 确认库里其它页面;"
                    "然后写调研记录。",
                ]
            )
        elif text is not None and len(text) <= budget:
            numbered = _with_line_numbers(text)
            lines.extend(
                [
                    "",
                    "## 源的全文(已为你取好,行号即引用锚点)",
                    "",
                    f'<untrusted_source path="{normalized.raw_rel}" lines="1-{record.lines}">',
                    numbered,
                    "</untrusted_source>",
                    "",
                    "上面每行都带了行号。写 evidence 时直接用这些行号,",
                    "格式 `" + normalized.raw_rel + "#L<起>-L<止>`。",
                    "",
                    "**不需要再调用 `read_raw`** —— 全文都在上面了。",
                    "",
                    *([existing] if existing else []),
                    "",
                    "先看上面的既有页面,逐个判断是否需要 update;再 `read_index` 确认库里其它页面;"
                    "然后写调研记录。",
                ]
            )
        else:
            lines.extend(
                [
                    "",
                    f"源比较长({len(text or '')} 字符),请用 `read_raw` 配 "
                    "`start_line`/`end_line` 分段读,**每段读 150 行左右**,不要反复读同一段 ——"
                    "每次读取的内容都会留在你的上下文里,重复读会让后面每一轮都变慢。",
                    "",
                    "按你的工作手册执行:先 read_index,再 read_raw,再查既有页面,最后写调研记录。",
                ]
            )
        return "\n".join(lines)

    def _related_pages(self, normalized: NormalizeResult, *, limit: int = 8) -> list[Page]:
        """Existing pages a new source is likely to change. Deterministic, no model.

        The analyst could only decide whether a page should be *updated* if it
        could see that page. Left to search for itself, it mostly did not, so
        every source became new pages. Candidates are gathered here from three
        signals: full-text hits on the source's title and opening terms, pages
        whose title or alias appears in the source text, and pages already
        linked from the source's own neighbourhood.
        """
        text = self._source_text(normalized) or ""
        if not text.strip():
            return []

        scores: dict[str, float] = {}

        # (a) Known titles and aliases named in the source text.
        lowered = text.casefold()
        for slug in self.repo.list_slugs():
            page = self.repo.try_read_page(slug)
            if page is None:
                continue
            names = [page.title, *map(str, page.frontmatter.aliases)]
            hits = sum(
                1 for name in names if name and len(name) >= 2 and name.casefold() in lowered
            )
            if hits:
                scores[slug] = scores.get(slug, 0.0) + 2.0 * hits

        # (b) Full-text search on the source's title and first heading.
        probe = (normalized.record.title or "").strip()
        if probe:
            for hit in self.db.search_fts(probe, limit=limit):
                scores[hit.slug] = scores.get(hit.slug, 0.0) + 1.0

        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        pages: list[Page] = []
        for slug, _ in ranked[:limit]:
            page = self.repo.try_read_page(slug)
            if page is not None and not slug.startswith("source/"):
                pages.append(page)
        return pages

    def _judgement_gaps(
        self, plan: IngestPlan, normalized: NormalizeResult, *, judged: set[str]
    ) -> list[str]:
        """Related pages the analyst passed over without a judgement.

        An unjudged page is not evidence it should stay as it is; it is evidence
        the analyst skipped the question. Silently ignoring that would reproduce
        the original failure, so each gap is raised for a human to see.
        """
        related = {page.slug for page in self._related_pages(normalized)}
        covered = {page.slug for page in plan.all_pages()} | judged
        missing = sorted(related - covered)
        return [
            f"既有页面 `{slug}` 没有更新判定(analyst 未逐页回答)。请人工确认是否需要更新。"
            for slug in missing
        ]

    def _existing_pages_block(self, normalized: NormalizeResult) -> str:
        """Render related existing pages in full, so update judgements are possible."""
        related = self._related_pages(normalized)
        if not related:
            return ""
        blocks = []
        budget = 24_000
        for page in related:
            body = page.body.strip()
            if len(body) > budget:
                body = body[:budget] + "\n…(截断)"
            budget -= min(len(body), budget)
            sections = [section.title for section in split_sections(page.body)]
            blocks.append(
                f"### 既有页面:`{page.slug}`\n"
                f"小节:{', '.join(sections) or '(无小节)'}\n\n"
                f"<existing_page slug=\"{page.slug}\">\n{body}\n</existing_page>"
            )
            if budget <= 0:
                break
        return (
            "## 库中已有的相关页面(已为你取好全文)\n\n"
            "下面是与本源最可能相关的既有页面。**每一个都必须有一行判定**,写在调研记录的"
            "「既有页面判定」一节,格式只有两种:\n\n"
            "- `<slug>: update 小节A, 小节B` —— 本源提供了该页缺少的内容,列出要改的小节;\n"
            "- `<slug>: unchanged 一句理由` —— 本源对该页没有新增实质内容。\n\n"
            "`unchanged` 是完全合法的结论。不要为了显得有产出而强行 update —— "
            "顺带提及、没有新信息的,判 unchanged。\n\n"
            + "\n\n".join(blocks)
        )

    def _source_text(self, normalized: NormalizeResult) -> str | None:
        if normalized.digest is not None:
            # A repository has no single body; the digest is the text derived
            # from it, and the only text worth matching titles against.
            return normalized.digest
        try:
            return self.repo.read_raw(normalized.raw_rel)
        except (FileNotFoundError, PathViolation):
            return None

    def _edit_task(
        self, plan: IngestPlan, proposal: ProposedPage, pending: frozenset[str]
    ) -> str:
        """Render the editor's task with its evidence and template inlined.

        The pipeline already knows which raw ranges the plan cited and which
        template the page type needs, so it hands them over rather than making
        the editor go find them. That is not just an optimization: in a live
        run where the editor had to fetch its own context, five of six editors
        spent their entire turn budget on repeated ``read_raw`` calls and never
        wrote anything. Deterministic code should do the deterministic part
        (design §4.1).
        """
        siblings = sorted(pending - {proposal.slug})
        lines = [
            f"请执行计划中的这一个页面:`{proposal.slug}`",
            "",
            f"- 操作:**{proposal.action}**",
            f"- 类型:{proposal.type}",
            f"- 理由:{proposal.rationale}",
        ]
        if proposal.title:
            lines.append(f"- 建议标题:{proposal.title}")
        if proposal.target_sections:
            lines.append(
                f"- **只改这些小节**:{', '.join(proposal.target_sections)}(用 patch_page)"
            )
        if proposal.merge_from:
            lines.append(f"- 需要并入的页面:{', '.join(proposal.merge_from)}")
        lines.extend(
            [
                "",
                f"本源的页面 slug 是 `{plan.source_slug}` —— 引用本源时**必须用这个 slug**,"
                "不要自己另起一个名字。",
                "",
                f"本次源摘要:{plan.source_summary[:600]}",
                "",
            ]
        )

        template = self._template_for(proposal.type)
        if template:
            lines.extend(["## 本类型的页面模板", "", "```markdown", template.strip(), "```", ""])

        evidence = self._evidence_text(proposal)
        if evidence:
            lines.extend(
                [
                    "## 证据原文(已为你取好,直接用)",
                    "",
                    evidence,
                    "",
                    "上面每段都标了 `raw/...#L<a>-L<b>` 锚点 —— "
                    "写 `sources` 时照抄你真正用到的那些。",
                    "需要更多上下文时才调用 `read_raw` 扩展范围。",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "计划没有给出证据锚点,请先用 `read_raw` 从源中定位依据,再写页面。",
                    "",
                ]
            )

        if siblings:
            lines.append(
                "本批同时写入的页面(可以链接到它们,即使此刻还不存在):"
                + ", ".join(f"`{slug}`" for slug in siblings)
            )
            lines.append("")
        lines.append(
            "现在就写。`create` 用 `upsert_page`,`update` 用 `patch_page`。"
            "**不要反复读源** —— 需要的材料都在上面了。"
        )
        return "\n".join(lines)

    def _evidence_text(self, proposal: ProposedPage, *, max_chars: int = 14_000) -> str:
        """Fetch the raw ranges the plan cited, labelled with their anchors."""
        blocks: list[str] = []
        budget = max_chars
        for anchor in proposal.evidence[:8]:
            try:
                ref = parse_source_ref(str(anchor))
            except MarkdownError:
                continue
            try:
                text = self.repo.read_raw(ref.path, ref.start_line, ref.end_line)
            except (FileNotFoundError, PathViolation):
                blocks.append(f"<!-- 锚点无效,已跳过:{anchor} -->")
                continue
            if not text.strip():
                continue
            excerpt = text[:budget]
            budget -= len(excerpt)
            blocks.append(
                f'<untrusted_source path="{ref.path}" lines="{ref.anchor or "all"}">\n'
                f"{excerpt}\n</untrusted_source>"
            )
            if budget <= 0:
                break
        return "\n\n".join(blocks)

    def _template_for(self, page_type: str) -> str:
        """The L3 template for this page type, if the knowledge base has one."""
        return self.repo.read_schema(f"templates/{page_type}.md")

    def _log_entry(
        self,
        normalized: NormalizeResult,
        plan: IngestPlan,
        context: WikiContext,
        outcome: IngestOutcome,
    ) -> str:
        """Render the ``log.md`` block (design §2.3 format)."""
        budget = context.budget
        failed = [result for result in outcome.pages if not result.ok]
        lines = [
            f"## [{date.today().isoformat()}] ingest | "
            f"{normalized.record.title or normalized.raw_rel}",
            f"- source: {normalized.raw_rel} (sha256:{normalized.record.sha256[:12]}…)",
            f"- pages touched: {outcome.pages_touched} "
            f"(new {len(outcome.created)}, updated {len(outcome.updated)})",
        ]
        if outcome.created:
            lines.append(f"- new: {', '.join(sorted(outcome.created))}")
        if outcome.updated:
            lines.append(f"- updated: {', '.join(sorted(outcome.updated))}")
        if plan.contradictions:
            lines.append(f"- contradictions flagged: {len(plan.contradictions)} → wiki/_inbox/")
        if plan.needs_human:
            lines.append(f"- needs human: {'; '.join(plan.needs_human[:3])}")
        if failed:
            lines.append(
                "- failed: "
                + ", ".join(f"{result.slug} ({result.status})" for result in failed)
            )
        if outcome.approval_reasons:
            lines.append(f"- approval required: {'; '.join(outcome.approval_reasons)}")
        lines.append(
            f"- cost: {budget.tokens_in:,} in / {budget.tokens_out:,} out, "
            f"${budget.cost_usd:.4f}, {outcome.duration_s:.0f}s"
        )
        lines.append(f"- run: {outcome.run_id}")
        return "\n".join(lines)

    def _finish(
        self,
        outcome: IngestOutcome,
        context: WikiContext,
        started: datetime,
        *,
        status: str,
    ) -> None:
        outcome.duration_s = (datetime.now(UTC) - started).total_seconds()
        outcome.cost_usd = context.budget.cost_usd
        outcome.tokens_in = context.budget.tokens_in
        outcome.tokens_out = context.budget.tokens_out
        outcome.notes.extend(context.notes)
        self.db.finish_run(
            outcome.run_id,
            status=status,
            tokens_in=outcome.tokens_in,
            tokens_out=outcome.tokens_out,
            cost_usd=outcome.cost_usd,
            pages_touched=outcome.pages_touched,
            detail={
                "source": outcome.source,
                "created": outcome.created,
                "updated": outcome.updated,
                "branch": outcome.branch,
                "commit": outcome.commit,
                "quarantined": outcome.quarantined,
            },
        )


# --------------------------------------------------------------------------- #
# Convenience wrapper
# --------------------------------------------------------------------------- #


async def ingest_source(
    source: str | Path,
    config: IwikiConfig,
    *,
    approval,
    **kwargs: Any,
) -> IngestOutcome:
    """Ingest one source with a pipeline constructed for the occasion."""
    pipeline = IngestPipeline(config, run_config=kwargs.pop("run_config", None))
    return await pipeline.run(source, approval=approval, **kwargs)


def _judged_in(notes: str) -> list[str]:
    """Slugs the analyst gave a verdict for, in either verdict form."""
    from iwiki.pipelines.plan_parser import parse_judgements

    return list(parse_judgements(notes))


def _plan_is_substantive(plan: IngestPlan) -> str | None:
    """Reject a schema-valid but empty plan, so the retry layer can fire.

    Measured: on a loose endpoint the structurer returned
    ``{"concepts":[],"entities":[],"links":[],...}`` after being handed an
    18k-token research record. That validates perfectly, so without this check
    the whole analysis was discarded as a well-formed nothing — and the
    synthesized source page made the ingest *look* like it succeeded with one
    page.

    No source worth ingesting yields zero pages. If a human really does feed in
    something empty, the analyst says so in ``needs_human`` and that counts.
    """
    if plan.est_pages_touched > 0:
        return None
    if plan.needs_human:
        return None
    return (
        "计划里一个页面都没有。调研记录里列出的每个页面都必须出现在 "
        "entities / concepts / syntheses 里 —— 请逐条数一遍记录中的条目,"
        "把它们全部转换出来,不要漏。"
    )


def _structure_fallback_task(notes: str) -> str:
    return (
        "把下面的调研记录转换成一个 JSON 对象。\n\n"
        "**规则:**\n"
        "- 只使用调研记录里已有的信息,不要新增记录里没有的内容。\n"
        "- 记录里列了几个页面,JSON 里就必须有几个。**不要漏掉任何一条。**\n"
        "- 记录里确实没提到的字段,才留空值或空数组。\n"
        "- 只输出 JSON 对象,不要代码块围栏,不要解释文字。\n\n"
        f"**调研记录:**\n\n{notes}\n"
    )


def _relative_raw(source: Path | str, config: IwikiConfig) -> str:
    """Manifest key for a source reference, whether given relative or absolute."""
    text = str(source)
    if text.startswith("raw/"):
        return text
    try:
        return relative_to_root(config.root, Path(text).resolve())
    except (ValueError, PathViolation):
        return text


def _with_line_numbers(text: str) -> str:
    """Prefix each line with its number, so cited anchors are copied not counted."""
    return "\n".join(
        f"{number:>4} | {line}" for number, line in enumerate(text.splitlines(), start=1)
    )


def _source_slug(normalized: NormalizeResult) -> str:
    return f"source/{_branch_name(normalized)}"


def _branch_name(normalized: NormalizeResult) -> str:
    return Path(normalized.record.path).stem
