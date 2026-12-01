"""Lint: a health check in three escalating tiers (design §4.4).

    L1 structural (pure SQL, zero tokens)
      → L2 semantic (LLM, batched by category)
        → L3 enrichment (LLM + web, only after a human approves)

Ordering is the whole economy of this pipeline. Dead links, orphans, malformed
frontmatter, expired TTLs and schema lag are all decidable by query, so they
cost nothing and run every time. The model is only asked about what genuinely
requires reading the content — and it is told explicitly not to repeat the
structural work.

Auto-fixing is restricted to a four-item whitelist that touches no content
semantics. That boundary is the point: a knowledge base whose meaning can be
edited without review is one whose contents nobody can trust, and the trust is
the product.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from iwiki.agentlib.factory import build_linter, build_structurer
from iwiki.agentlib.structured import StructuredOutputError, research_then_structure
from iwiki.config import IwikiConfig
from iwiki.context import AutoApproveGate, BudgetTracker, User, WikiContext
from iwiki.db.embed import build_embedder
from iwiki.db.index import DerivedDB
from iwiki.indexmd import rebuild_index
from iwiki.markdown import MarkdownError
from iwiki.models import HealthMetrics, LintFinding, LintReport, RunRecord
from iwiki.repo import WikiRepo

__all__ = ["AUTO_FIX_CHECKS", "FixResult", "LintOutcome", "LintPipeline"]

#: The only checks whose fixes may run unattended (design §4.4). Each one is
#: mechanical: it rewrites a reference, backfills a missing header field,
#: regenerates a derived file, or sets a status flag. None of them change what
#: a page *says*.
AUTO_FIX_CHECKS: frozenset[str] = frozenset(
    {
        "dead_link_rename",
        "frontmatter_backfill",
        "index_rebuild",
        "orphan_marker",
    }
)


@dataclass
class FixResult:
    check: str
    slug: str | None
    applied: bool
    detail: str = ""


@dataclass
class LintOutcome:
    run_id: str
    report: LintReport = field(default_factory=LintReport)
    health: HealthMetrics = field(default_factory=HealthMetrics)
    fixes: list[FixResult] = field(default_factory=list)
    status: str = "ok"
    error: str = ""
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    duration_s: float = 0.0
    commit: str | None = None
    recompile_queue: list[str] = field(default_factory=list)

    @property
    def findings(self) -> list[LintFinding]:
        return self.report.findings


class LintPipeline:
    """Runs the health check and, on request, the whitelisted fixes."""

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
        *,
        semantic: bool = True,
        categories: list[str] | None = None,
        run_id: str | None = None,
        on_event=None,
    ) -> LintOutcome:
        """Run L1, then optionally L2.

        Args:
            semantic: Include the LLM pass. False gives a free structural check,
                which is what a pre-commit hook or a cron job should run most of
                the time.
            categories: Restrict the semantic pass to these page types.
        """
        identifier = run_id or f"lint-{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        started = datetime.now(UTC)
        outcome = LintOutcome(run_id=identifier)
        emit = on_event or (lambda *_, **__: None)

        self.db.start_run(
            RunRecord(run_id=identifier, op="lint", started=started.isoformat())
        )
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
            approval=AutoApproveGate(),
        )

        emit("lint:l1:start", {})
        structural = self.structural_findings()
        outcome.report.findings.extend(structural)
        outcome.report.pages_checked = self.db.page_count()
        emit("lint:l1:done", {"findings": len(structural)})

        if semantic and self.db.page_count() > 0:
            emit("lint:l2:start", {"model": self.config.models.linter})
            try:
                semantic_findings = await self._semantic_findings(context, categories)
            except StructuredOutputError as exc:
                outcome.status = "partial"
                outcome.error = str(exc)
                emit("lint:l2:failed", {"error": str(exc)})
            else:
                outcome.report.findings.extend(semantic_findings)
                emit("lint:l2:done", {"findings": len(semantic_findings)})

        outcome.health = self.db.snapshot_health()
        outcome.recompile_queue = [row["slug"] for row in self.db.schema_lagging()]
        outcome.duration_s = (datetime.now(UTC) - started).total_seconds()
        outcome.cost_usd = context.budget.cost_usd
        outcome.tokens_in = context.budget.tokens_in
        outcome.tokens_out = context.budget.tokens_out

        self.db.finish_run(
            identifier,
            status=outcome.status,
            tokens_in=outcome.tokens_in,
            tokens_out=outcome.tokens_out,
            cost_usd=outcome.cost_usd,
            detail={
                "findings": len(outcome.findings),
                "errors": len(outcome.report.by_severity("error")),
                "health": outcome.health.model_dump(),
            },
        )
        self._log(outcome)
        return outcome

    # ------------------------------------------------------------------ #
    # L1 — pure SQL, zero tokens
    # ------------------------------------------------------------------ #

    def structural_findings(self) -> list[LintFinding]:
        """Everything decidable by query. Free, so it always runs."""
        findings: list[LintFinding] = []

        for row in self.db.dead_links():
            # Auto-fixable only when the target was renamed and we can point the
            # link at its new home; otherwise a human decides.
            successor = self.db.resolve_alias(row["dst"])
            findings.append(
                LintFinding(
                    check="dead_link_rename" if successor else "dead_link",
                    severity="error",
                    slug=row["src"],
                    message=(
                        f"链接 [[{row['dst']}]] 指向不存在的页面"
                        + (f",疑似已改名为 {successor}" if successor else "")
                    ),
                    auto_fixable=bool(successor),
                    suggested_patch=successor,
                    related=[row["dst"]],
                )
            )

        for row in self.db.orphans():
            findings.append(
                LintFinding(
                    check="orphan_marker",
                    severity="warning",
                    slug=row["slug"],
                    message="没有任何入链。在实际使用中等于不存在 —— 需要从相关页面链向它。",
                    auto_fixable=True,
                )
            )

        for row in self.db.unsourced_pages():
            findings.append(
                LintFinding(
                    check="missing_provenance",
                    severity="error",
                    slug=row["slug"],
                    message="没有任何 raw 溯源。这类页面本应被写入时拒绝,出现说明它是人工编辑的。",
                    auto_fixable=False,
                )
            )

        for row in self.db.broken_anchors():
            findings.append(
                LintFinding(
                    check="broken_anchor",
                    severity="error",
                    slug=row["slug"],
                    message=f"溯源锚点无法定位:{row['raw_path']}#{row['anchor']}",
                    auto_fixable=False,
                )
            )

        for row in self.db.stale_pages():
            findings.append(
                LintFinding(
                    check="ttl_expired",
                    severity="warning",
                    slug=row["slug"],
                    message=(
                        f"已超过 ttl_days={row['ttl_days']} 未更新"
                        f"(updated: {row['updated']}),需要重新核对。"
                    ),
                    auto_fixable=False,
                    suggested_patch="status: stale",
                )
            )

        findings.extend(self._frontmatter_findings())
        findings.extend(self._index_findings())

        for row in self.db.duplicate_titles():
            findings.append(
                LintFinding(
                    check="duplicate_title",
                    severity="warning",
                    slug=None,
                    message=f"多个页面共用标题「{row['norm']}」:{row['slugs']}",
                    auto_fixable=False,
                    related=str(row["slugs"]).split("|"),
                )
            )

        for row in self.db.schema_lagging():
            findings.append(
                LintFinding(
                    check="schema_lag",
                    severity="info",
                    slug=row["slug"],
                    message=(
                        f"schema_version={row['schema_version']},"
                        f"当前为 {self.config.schema_version};可排入增量重编译。"
                    ),
                    auto_fixable=False,
                )
            )

        return findings

    def _frontmatter_findings(self) -> list[LintFinding]:
        """Header problems, found by loading each page rather than by query.

        The database cannot report these: a page whose frontmatter does not
        parse never made it into the index in the first place.
        """
        from iwiki.markdown import TYPE_DIRS, path_to_slug, split_frontmatter
        from iwiki.paths import relative_to_root

        findings: list[LintFinding] = []
        for path in self.repo.iter_page_paths():
            relative = relative_to_root(self.repo.layout.wiki, path)
            try:
                slug = path_to_slug(relative)
            except MarkdownError as exc:
                findings.append(
                    LintFinding(
                        check="bad_path",
                        severity="error",
                        slug=relative,
                        message=f"文件位置不符合规范:{exc}",
                    )
                )
                continue

            try:
                raw_frontmatter, _ = split_frontmatter(path.read_text(encoding="utf-8"))
            except MarkdownError as exc:
                findings.append(
                    LintFinding(
                        check="invalid_frontmatter",
                        severity="error",
                        slug=slug,
                        message=f"frontmatter 无法解析:{exc}",
                    )
                )
                continue

            if not raw_frontmatter:
                findings.append(
                    LintFinding(
                        check="frontmatter_backfill",
                        severity="error",
                        slug=slug,
                        message="页面没有 frontmatter。",
                        auto_fixable=True,
                    )
                )
                continue

            missing = [
                key for key in ("title", "type", "sources") if not raw_frontmatter.get(key)
            ]
            if missing:
                findings.append(
                    LintFinding(
                        check=(
                            "frontmatter_backfill"
                            if "sources" not in missing
                            else "missing_provenance"
                        ),
                        severity="error" if "sources" in missing else "warning",
                        slug=slug,
                        message=f"frontmatter 缺字段:{', '.join(missing)}",
                        auto_fixable="sources" not in missing,
                    )
                )

            declared = str(raw_frontmatter.get("type", ""))
            expected_dir = TYPE_DIRS.get(declared)
            if expected_dir and not relative.startswith(f"{expected_dir}/"):
                findings.append(
                    LintFinding(
                        check="type_directory_mismatch",
                        severity="error",
                        slug=slug,
                        message=f"type={declared} 与所在目录 {relative} 不一致。",
                        auto_fixable=False,
                    )
                )
        return findings

    def _index_findings(self) -> list[LintFinding]:
        """``index.md`` out of step with the filesystem."""
        from iwiki.indexmd import parse_index

        path = self.config.layout.index_md
        if not path.is_file():
            return [
                LintFinding(
                    check="index_rebuild",
                    severity="error",
                    message="index.md 不存在。它是智能体回答查询时第一个读的文件。",
                    auto_fixable=True,
                )
            ]
        listed, _ = parse_index(path.read_text(encoding="utf-8"))
        actual = set(self.repo.list_slugs())
        missing = sorted(actual - set(listed))
        extra = sorted(set(listed) - actual)
        findings: list[LintFinding] = []
        if missing:
            findings.append(
                LintFinding(
                    check="index_rebuild",
                    severity="warning",
                    message=f"index.md 漏了 {len(missing)} 个页面:{', '.join(missing[:8])}",
                    auto_fixable=True,
                    related=missing,
                )
            )
        if extra:
            findings.append(
                LintFinding(
                    check="index_rebuild",
                    severity="warning",
                    message=f"index.md 列了 {len(extra)} 个已不存在的页面:{', '.join(extra[:8])}",
                    auto_fixable=True,
                    related=extra,
                )
            )
        return findings

    # ------------------------------------------------------------------ #
    # L2 — semantic, batched
    # ------------------------------------------------------------------ #

    async def _semantic_findings(
        self, context: WikiContext, categories: list[str] | None
    ) -> list[LintFinding]:
        """One LLM pass per category, so a large base does not need one huge call."""
        buckets = categories or ["concept", "entity", "synthesis"]
        findings: list[LintFinding] = []
        for category in buckets:
            rows = self.db.list_pages(type=category, limit=200)
            if not rows:
                continue
            report, _ = await research_then_structure(
                build_linter(self.config, extra=self._runtime_facts(category, len(rows))),
                build_structurer(self.config, "lint"),
                self._semantic_task(category, rows),
                context,
                LintReport,
                max_turns=12,
                run_config=self.run_config,
                stage=f"linter[{category}]",
            )
            for finding in report.findings:
                # The model does not get to decide what runs unattended. Even if
                # it marks something auto_fixable, only the whitelist applies.
                finding.auto_fixable = finding.check in AUTO_FIX_CHECKS
                findings.append(finding)
        return findings

    def _runtime_facts(self, category: str, count: int) -> dict[str, str]:
        return {
            "今天的日期": date.today().isoformat(),
            "本轮检查的类目": category,
            "该类目页面数": str(count),
            "库中总页面数": str(self.db.page_count()),
            "结构性检查": "已由 SQL 完成,不要重复报告死链 / 孤儿页 / frontmatter 问题",
        }

    def _semantic_task(self, category: str, rows: list) -> str:
        listing = "\n".join(
            f"- {row['slug']} | {row['title']} | status:{row['status']} "
            f"| confidence:{row['confidence']} | updated:{row['updated'] or '?'}"
            for row in rows[:120]
        )
        return (
            f"请对 `{category}` 类目做语义体检。\n\n"
            f"该类目共 {len(rows)} 页:\n\n{listing}\n\n"
            "用 read_page 读你认为可疑的页面全文(矛盾、过时论断、近重复、"
            "该独立成页的概念、信息缺口),然后按格式输出发现。\n"
            "**不要报告死链、孤儿页、frontmatter 问题** —— 那些已经由 SQL 查过了。"
        )

    # ------------------------------------------------------------------ #
    # Fixes — whitelist only
    # ------------------------------------------------------------------ #

    def apply_fixes(
        self,
        findings: list[LintFinding],
        *,
        mode: str = "auto",
        decided_by: str = "local",
    ) -> list[FixResult]:
        """Apply fixes.

        Args:
            mode: ``auto`` applies only whitelisted checks. ``reviewed`` means a
                human has looked at these specific findings and approved them,
                which widens what may be applied — but still only to checks
                with a mechanical fix, because nothing here knows how to rewrite
                prose.
        """
        results: list[FixResult] = []
        index_needs_rebuild = False

        for finding in findings:
            if mode == "auto" and finding.check not in AUTO_FIX_CHECKS:
                results.append(
                    FixResult(
                        check=finding.check,
                        slug=finding.slug,
                        applied=False,
                        detail="not in the auto-fix whitelist; needs review",
                    )
                )
                continue

            if finding.check == "dead_link_rename" and finding.suggested_patch:
                results.append(self._fix_dead_link(finding))
            elif finding.check == "frontmatter_backfill":
                results.append(self._fix_frontmatter(finding))
            elif finding.check == "index_rebuild":
                index_needs_rebuild = True
                results.append(
                    FixResult(check=finding.check, slug=None, applied=True, detail="queued")
                )
            elif finding.check == "orphan_marker":
                results.append(self._fix_orphan_marker(finding))
            elif finding.check == "ttl_expired" and mode == "reviewed":
                results.append(self._fix_stale_status(finding))
            else:
                results.append(
                    FixResult(
                        check=finding.check,
                        slug=finding.slug,
                        applied=False,
                        detail="no mechanical fix exists for this check",
                    )
                )

        if index_needs_rebuild:
            rebuild_index(self.repo, self.db, self.config)

        applied = [result for result in results if result.applied]
        if applied:
            self.repo.append_log(
                f"## [{date.today().isoformat()}] lint-fix | {len(applied)} 项\n"
                + "\n".join(
                    f"- {result.check}: {result.slug or '-'} — {result.detail}"
                    for result in applied
                )
                + f"\n- mode: {mode}\n- by: {decided_by}"
            )
            self.repo.commit(
                f"lint: apply {len(applied)} fix(es) [{mode}]\n\n"
                + "\n".join(f"{r.check}: {r.slug or '-'}" for r in applied)
            )
        return results

    def _fix_dead_link(self, finding: LintFinding) -> FixResult:
        """Redirect a link whose target was renamed."""
        target = finding.related[0] if finding.related else None
        successor = finding.suggested_patch
        if not (finding.slug and target and successor):
            return FixResult(finding.check, finding.slug, False, "missing rename target")
        page = self.repo.try_read_page(finding.slug)
        if page is None:
            return FixResult(finding.check, finding.slug, False, "page is gone")

        body = page.body.replace(f"[[{target}|", f"[[{successor}|").replace(
            f"[[{target}]]", f"[[{successor}]]"
        )
        if body == page.body:
            return FixResult(finding.check, finding.slug, False, "link text not found")
        updated = self.repo.write_page(
            finding.slug, page.raw_frontmatter, body, touch_updated=False
        )
        self.db.index_page(self.repo, updated)
        return FixResult(finding.check, finding.slug, True, f"{target} → {successor}")

    def _fix_frontmatter(self, finding: LintFinding) -> FixResult:
        """Backfill missing header fields with safe defaults.

        Never invents ``sources``: a page with no provenance stays broken and
        visible, because quietly giving it a plausible citation would be the
        single worst thing this tool could do.
        """
        if not finding.slug:
            return FixResult(finding.check, None, False, "no page named")
        page = self.repo.try_read_page(finding.slug)
        if page is None:
            return FixResult(finding.check, finding.slug, False, "page is gone")

        updates: dict[str, Any] = {}
        header = page.raw_frontmatter
        if not header.get("title"):
            updates["title"] = finding.slug.split("/", 1)[-1].replace("-", " ")
        if not header.get("type"):
            updates["type"] = finding.slug.split("/", 1)[0]
        if not header.get("status"):
            updates["status"] = "active"
        if not header.get("confidence"):
            updates["confidence"] = "low"
        if not header.get("schema_version"):
            updates["schema_version"] = self.config.schema_version
        if not header.get("updated"):
            updates["updated"] = date.today().isoformat()

        if not updates:
            return FixResult(finding.check, finding.slug, False, "nothing missing")
        updated = self.repo.set_frontmatter(finding.slug, updates)
        self.db.index_page(self.repo, updated)
        return FixResult(
            finding.check, finding.slug, True, f"backfilled {', '.join(sorted(updates))}"
        )

    def _fix_orphan_marker(self, finding: LintFinding) -> FixResult:
        """Flag an orphan as a draft. Does not invent a link.

        Marking is mechanical; deciding which page *should* link here is a
        judgement about meaning, and that needs a human.
        """
        if not finding.slug:
            return FixResult(finding.check, None, False, "no page named")
        page = self.repo.try_read_page(finding.slug)
        if page is None:
            return FixResult(finding.check, finding.slug, False, "page is gone")
        if page.frontmatter.status == "draft":
            return FixResult(finding.check, finding.slug, False, "already marked")
        updated = self.repo.set_frontmatter(finding.slug, {"status": "draft"})
        self.db.index_page(self.repo, updated)
        return FixResult(finding.check, finding.slug, True, "status → draft (orphan)")

    def _fix_stale_status(self, finding: LintFinding) -> FixResult:
        if not finding.slug or not self.repo.page_exists(finding.slug):
            return FixResult(finding.check, finding.slug, False, "page is gone")
        updated = self.repo.set_frontmatter(finding.slug, {"status": "stale"})
        self.db.index_page(self.repo, updated)
        return FixResult(finding.check, finding.slug, True, "status → stale")

    # ------------------------------------------------------------------ #

    def _log(self, outcome: LintOutcome) -> None:
        report = outcome.report
        health = outcome.health
        lines = [
            f"## [{date.today().isoformat()}] lint | {report.pages_checked} 页",
            f"- findings: {len(report.findings)} "
            f"(error {len(report.by_severity('error'))}, "
            f"warning {len(report.by_severity('warning'))}, "
            f"info {len(report.by_severity('info'))})",
            f"- health: 引用覆盖 {health.citation_coverage:.0%} | "
            f"孤儿率 {health.orphan_rate:.0%} | 链接密度 {health.link_density:.1f} | "
            f"未决矛盾 {health.open_contradictions}",
        ]
        if outcome.recompile_queue:
            lines.append(f"- schema lag: {len(outcome.recompile_queue)} 页待重编译")
        if outcome.error:
            lines.append(f"- error: {outcome.error[:200]}")
        lines.append(
            f"- cost: {outcome.tokens_in:,} in / {outcome.tokens_out:,} out, "
            f"${outcome.cost_usd:.4f}, {outcome.duration_s:.0f}s"
        )
        lines.append(f"- run: {outcome.run_id}")
        self.repo.append_log("\n".join(lines))
