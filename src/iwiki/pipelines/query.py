"""Query: index-first navigation, answers from whole pages (design §4.3).

The navigation order is the design, not a heuristic:

    ① read index.md → ② pick candidates → ③ follow [[links]] 1–2 hops
      → ④ answer with citations
                 ↓ not enough found
           ④' fall back to FTS / vector search

Retrieval sits at step ④', deliberately demoted. It never supplies an answer —
it only helps locate *which page to read* when index navigation comes up short.
Answers always come from a page's full text, because a retrieved chunk drops
the qualifiers, dates and caveats that are frequently the whole point. That
placement is what lets the system scale past a few hundred pages without giving
up the precision of explicit structure (design §12).

Two outputs matter as much as the answer itself:

* ``gaps`` — what the wiki could not answer, phrased as a concrete sourcing
  need. This is the loop that makes the knowledge base compound: an honest gap
  makes it stronger next time, a fabricated answer makes it dirtier.
* ``worth_archiving`` — a *proposal* only. Writing a model's own synthesis back
  as knowledge without a human saying yes is the fastest route to a polluted
  base, so archiving is a separate, human-triggered action.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from iwiki.agentlib.factory import build_librarian, build_structurer
from iwiki.agentlib.structured import (
    GuardrailRejection,
    StructuredOutputError,
    run_agent_streamed,
    run_structured,
    structure_task,
)
from iwiki.config import IwikiConfig
from iwiki.context import AutoApproveGate, BudgetTracker, User, WikiContext
from iwiki.db.embed import build_embedder
from iwiki.db.index import DerivedDB
from iwiki.models import Answer, Citation, RunRecord
from iwiki.pipelines.answer_notes import parse_answer_notes
from iwiki.repo import WikiRepo

__all__ = ["QueryOutcome", "QueryPipeline", "answer_question", "archive_answer"]


def _answer_is_substantive(answer: Answer) -> str | None:
    """Reject an empty answer, so the retry layer can fire.

    An ``Answer`` with ``text=""`` validates against its schema perfectly, and
    on a loose endpoint that is a real outcome — the same silent failure that
    turned a full ingest analysis into a well-formed empty plan. An empty
    answer is never useful: if the wiki cannot answer, the honest result is
    text saying so plus a concrete ``gaps`` entry.
    """
    if answer.text.strip():
        return None
    return (
        "答案正文是空的。即使知识库回答不了,也要在 text 里说清为什么,"
        "并在 gaps 里写出缺什么素材。"
    )


@dataclass
class QueryOutcome:
    run_id: str
    question: str
    answer: Answer | None = None
    research_notes: str = ""
    pages_read: list[str] = field(default_factory=list)
    status: str = "ok"
    error: str = ""
    problems: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    duration_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.answer is not None


class QueryPipeline:
    """Answers one question against the wiki."""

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

    async def run(
        self,
        question: str,
        *,
        run_id: str | None = None,
        on_event=None,
    ) -> QueryOutcome:
        identifier = run_id or f"query-{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        started = datetime.now(UTC)
        outcome = QueryOutcome(run_id=identifier, question=question)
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
            approval=AutoApproveGate(),
        )
        self.db.start_run(
            RunRecord(run_id=identifier, op="query", source=question[:200],
                      started=started.isoformat())
        )

        emit("query:start", {"question": question, "pages": self.db.page_count()})
        try:
            answer, notes = await self._investigate(question, context, emit)
        except GuardrailRejection as exc:
            outcome.status = "rejected"
            outcome.error = str(exc)
            outcome.problems = exc.problems
            emit("query:rejected", {"problems": exc.problems})
        except StructuredOutputError as exc:
            outcome.status = "failed"
            outcome.error = str(exc)
            emit("query:failed", {"error": str(exc)})
        else:
            answer.pages_read = list(context.pages_read)
            outcome.research_notes = notes

            # Mechanical citation check, run here rather than as an output
            # guardrail: the structurer carries no `output_type` (see
            # build_structurer), so there is no structured output for a
            # guardrail to intercept. An answer whose citations do not resolve
            # is not an answer — it reads as sourced while being unsourced,
            # which is worse than admitting a gap.
            problems = self._verify_citations(answer)
            if problems:
                outcome.status = "rejected"
                outcome.problems = problems
                outcome.error = "; ".join(problems)
                emit("query:rejected", {"problems": problems})
            else:
                outcome.answer = self._tidy(answer, context)
                emit(
                    "query:done",
                    {
                        "citations": len(outcome.answer.citations),
                        "gaps": outcome.answer.gaps,
                        "pages_read": outcome.answer.pages_read,
                    },
                )

        outcome.pages_read = list(context.pages_read)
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
            pages_touched=len(outcome.pages_read),
            detail={
                "question": question,
                "pages_read": outcome.pages_read,
                "gaps": outcome.answer.gaps if outcome.answer else [],
            },
        )
        self._log(outcome)
        return outcome

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    async def _investigate(self, question, context, emit) -> tuple[Answer, str]:
        """Run the librarian streamed, then turn its notes into an ``Answer``.

        The notes follow the fixed template from ``schema/prompts/query.md``
        (答案/引用/置信度/缺口/值得归档), so the common path is a
        deterministic, zero-token parse. The structurer model call — which on
        the gateway this was measured against cost 81 of 130 seconds to
        *transcribe* those notes into JSON — now runs only as a fallback when
        the parse fails, and with one retry instead of two.

        Progress is forwarded while the librarian works: every tool call
        becomes a ``query:tool`` event, and the draft answer (text after the
        last tool call) streams as ``query:answer_delta``. Deltas are for the
        waiting human only; the authoritative answer is what this method
        returns, and it still passes mechanical citation verification before
        reaching the user.
        """
        draft: list[str] = []
        pending: list[str] = []

        def on_tool(name: str, arguments: dict) -> None:
            # A tool call starts a new turn: whatever text streamed before it
            # was pre-answer chatter, not the answer. Drop it so the draft the
            # UI accumulates is only the final turn's text.
            pending.clear()
            emit("query:tool", {"tool": name, "arguments": arguments})

        def on_delta(text: str) -> None:
            pending.append(text)
            if sum(len(part) for part in pending) >= 48:
                emit("query:answer_delta", {"text": "".join(pending)})
                draft.extend(pending)
                pending.clear()

        def flush() -> None:
            if pending:
                emit("query:answer_delta", {"text": "".join(pending)})
                draft.extend(pending)
                pending.clear()

        research = await run_agent_streamed(
            build_librarian(self.config, extra=self._runtime_facts()),
            self._task(question),
            context,
            max_turns=self.config.retrieval.max_pages_per_query + 6,
            run_config=self.run_config,
            stage="librarian",
            on_delta=on_delta,
            on_tool=on_tool,
        )
        flush()
        notes = str(research.final_output or "").strip()
        if not notes:
            raise StructuredOutputError(
                "librarian: research phase produced no findings", attempts=1
            )

        parsed = parse_answer_notes(notes)
        if parsed is not None and _answer_is_substantive(parsed) is None:
            emit("query:parsed", {"citations": len(parsed.citations)})
            return parsed, notes

        emit("query:structuring", {})
        answer = await run_structured(
            build_structurer(self.config, "answer"),
            structure_task(notes, Answer),
            context,
            Answer,
            retries=1,
            max_turns=2,
            run_config=self.run_config,
            stage="librarian:structure",
            accept=_answer_is_substantive,
        )
        return answer, notes

    def _runtime_facts(self) -> dict[str, str]:
        total = self.db.page_count()
        style = self.config.retrieval.answer_style
        return {
            "今天的日期": date.today().isoformat(),
            "库中页面数": str(total),
            "最多可读页面数": str(self.config.retrieval.max_pages_per_query),
            "最多展开跳数": str(self.config.retrieval.max_hops),
            "索引形态": (
                "分层索引(先读根索引选类目)"
                if total >= self.config.retrieval.hierarchical_index_threshold
                else "单一 index.md"
            ),
            "语义检索": (
                "可用" if self.db.embedder.enabled else "未配置,semantic 模式会自动回落全文检索"
            ),
            "答案风格": (
                "concise —— 把问题答清楚即止:不铺垫、不总结收尾、不复述引用原文"
                "(原文摘录属于「引用」小节的 quote 字段,写进正文等于同一内容付两遍 token)"
                if style == "concise"
                else "thorough —— 完整综合展开,可归档质量"
            ),
        }

    def _task(self, question: str) -> str:
        return (
            f"请回答这个问题,并带上引用。\n\n**问题:**{question}\n\n"
            "按你的工作手册:从下方已预载的索引选候选页,再 read_page 读全文,"
            "顺 [[链接]] 展开 1–2 跳;index 导航不够时才用 search_wiki 兜底。\n"
            + self._inline_index()
        )

    def _inline_index(self) -> str:
        """Preload the root index into the task itself (latency layer 1).

        Reading the index costs a full model round-trip, yet the index is one
        line per page — small enough to hand over with the question. The
        model still consults the same directory; it just arrives before the
        first turn instead of after it. Guarded by a size cap: an oversized
        root index keeps the tool flow, where category indexes can be pulled
        on demand.
        """
        try:
            text = self.config.layout.index_md.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        if not text or len(text) > 30_000:
            return ""
        return f"\n---\n\n# 索引(已预载;无需再 read_index 读根索引)\n\n{text}\n"

    def _verify_citations(self, answer: Answer) -> list[str]:
        """Check every citation against the filesystem.

        A model can invent a citation; it cannot make the page or the lines
        exist. Same asymmetry as ``citation_guard``, same reason it is
        trustworthy.
        """
        from iwiki.markdown import MarkdownError, parse_source_ref

        problems: list[str] = []
        for citation in answer.citations:
            page = citation.page.strip()
            if page and not self.repo.page_exists(page) and not self.db.resolve_alias(page):
                problems.append(f"citation names a page that does not exist: {page}")
            if not citation.raw_anchor:
                continue
            try:
                ref = parse_source_ref(str(citation.raw_anchor))
            except MarkdownError:
                problems.append(f"malformed citation anchor: {citation.raw_anchor}")
                continue
            if not self.repo.anchor_resolves(ref.path, ref.anchor):
                problems.append(f"citation anchor does not resolve: {citation.raw_anchor}")
        return problems

    def _tidy(self, answer: Answer, context: WikiContext) -> Answer:
        """Drop citations the structurer invented, keeping verified ones.

        ``citation_guard`` already refuses an answer whose citations do not
        resolve. This is the gentler sibling for the cosmetic case: a duplicate
        entry, or a page named with an alias rather than its slug.
        """
        seen: set[tuple[str, str]] = set()
        kept: list[Citation] = []
        for citation in answer.citations:
            page = citation.page.strip()
            if not page:
                continue
            if not self.repo.page_exists(page):
                resolved = self.db.resolve_alias(page)
                if resolved is None:
                    continue
                page = resolved
            key = (page, citation.quote[:80])
            if key in seen:
                continue
            seen.add(key)
            kept.append(
                Citation(page=page, raw_anchor=citation.raw_anchor, quote=citation.quote)
            )
        answer.citations = kept
        if not answer.pages_read:
            answer.pages_read = list(context.pages_read)
        return answer

    def _log(self, outcome: QueryOutcome) -> None:
        """Append to ``log.md``. Queries are logged too: the activity log is how
        a human sees what the agent has been doing, and asking is activity."""
        answer = outcome.answer
        lines = [
            f"## [{date.today().isoformat()}] query | {outcome.question[:80]}",
            f"- status: {outcome.status}",
            f"- pages read: {len(outcome.pages_read)}"
            + (f" ({', '.join(outcome.pages_read[:8])})" if outcome.pages_read else ""),
        ]
        if answer is not None:
            lines.append(f"- citations: {len(answer.citations)} | confidence: {answer.confidence}")
            if answer.gaps:
                lines.append(f"- gaps: {'; '.join(answer.gaps[:3])}")
            if answer.worth_archiving:
                lines.append("- worth_archiving: proposed (needs human confirmation)")
        if outcome.error:
            lines.append(f"- error: {outcome.error[:200]}")
        lines.append(
            f"- cost: {outcome.tokens_in:,} in / {outcome.tokens_out:,} out, "
            f"${outcome.cost_usd:.4f}, {outcome.duration_s:.0f}s"
        )
        lines.append(f"- run: {outcome.run_id}")
        self.repo.append_log("\n".join(lines))


async def answer_question(
    question: str, config: IwikiConfig, **kwargs: Any
) -> QueryOutcome:
    """Answer one question with a pipeline constructed for the occasion."""
    pipeline = QueryPipeline(config, run_config=kwargs.pop("run_config", None))
    return await pipeline.run(question, **kwargs)


# --------------------------------------------------------------------------- #
# Write-back — human-triggered only
# --------------------------------------------------------------------------- #


def archive_answer(
    outcome: QueryOutcome,
    config: IwikiConfig,
    *,
    slug: str,
    title: str,
    repo: WikiRepo | None = None,
    db: DerivedDB | None = None,
    decided_by: str = "local",
) -> str:
    """Write a query result into ``syntheses/`` as a page.

    **Never called automatically.** ``worth_archiving`` is a proposal; this
    function runs only when a human presses the button. Letting a model promote
    its own synthesis to "knowledge" unattended is the fastest way to pollute
    the base, because the next query would then cite it as a source
    (design §4.3).

    Deterministic code rather than another agent run: the content is already
    written and already verified, so re-deriving it through a model would only
    add a chance to change it.
    """
    answer = outcome.answer
    if answer is None:
        raise ValueError("this query produced no answer to archive")
    if not slug.startswith("synthesis/"):
        raise ValueError(f"archived answers belong under synthesis/, got {slug!r}")

    repository = repo or WikiRepo(config)
    index = db or DerivedDB(config)

    # Provenance for a synthesis is the union of its citations' raw anchors,
    # so the page is traceable to raw/ exactly like any other page — the
    # citation guard makes no exception for write-backs.
    sources: list[str] = []
    for citation in answer.citations:
        if citation.raw_anchor:
            sources.append(citation.raw_anchor)
        else:
            cited = repository.try_read_page(citation.page)
            if cited is not None:
                sources.extend(str(entry) for entry in cited.frontmatter.sources)
    sources = list(dict.fromkeys(sources))
    if not sources:
        raise ValueError(
            "nothing to cite: this answer's pages have no raw provenance, so an "
            "archived page would fail the citation check"
        )

    evidence = "\n".join(
        f"{number}. {citation.quote.strip()[:300]} —— [[{citation.page}]]"
        + (f", `{citation.raw_anchor}`" if citation.raw_anchor else "")
        for number, citation in enumerate(answer.citations, start=1)
    )
    related = "\n".join(f"- [[{page}]]" for page in answer.pages_read)
    body = (
        f"{answer.text.strip()}\n\n"
        f"## 依据\n\n{evidence or '(无)'}\n\n"
        + ("## 已知的未知\n\n" + "\n".join(f"- {gap}" for gap in answer.gaps) + "\n\n"
           if answer.gaps else "")
        + f"## 相关页面\n\n{related or '(无)'}\n\n"
        f"---\n\n"
        f"> 本页由 {date.today().isoformat()} 的一次查询归档而来,经 {decided_by} 确认。\n"
        f"> 原问题:{outcome.question}\n"
    )

    page = repository.write_page(
        slug,
        {
            "title": title,
            "type": "synthesis",
            "sources": sources,
            "confidence": answer.confidence,
            "status": "active",
            "ttl_days": 90,
        },
        body,
    )
    index.index_page(repository, page)

    from iwiki.indexmd import rebuild_index

    rebuild_index(repository, index, config, force_refresh=frozenset({slug}))
    repository.append_log(
        f"## [{date.today().isoformat()}] archive | {title}\n"
        f"- new: {slug}\n"
        f"- from query: {outcome.question[:120]}\n"
        f"- citations: {len(answer.citations)}\n"
        f"- confirmed by: {decided_by}\n"
        f"- run: {outcome.run_id}"
    )
    repository.commit(f"archive: {slug}\n\nfrom query run {outcome.run_id}")
    return slug
