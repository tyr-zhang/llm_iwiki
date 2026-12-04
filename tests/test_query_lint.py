"""Query and lint pipelines, offline.

The through-line: an answer is only as good as the citations that survive
mechanical verification, and lint earns its keep by doing the free checks first
and refusing to touch meaning without a human.
"""

from __future__ import annotations

import pytest

from helpers import write_page, write_raw
from iwiki.agentlib.provider import (
    FakeModelProvider,
    fake_run_config,
    json_turn,
    text_turn,
    tool_turn,
)
from iwiki.pipelines.lint import AUTO_FIX_CHECKS, LintPipeline
from iwiki.pipelines.query import QueryPipeline, archive_answer

RESEARCH = """## 答案

知识编译把综合的结果当作正式产物保存。

## 引用

- page: concept/knowledge-compilation
  raw_anchor: raw/docs/karpathy-llm-wiki.md#L3-L5
  quote: 把综合的结果本身当作正式产物保存

## 置信度

high

## 缺口

- 缺少 2026 年之后关于知识编译在大规模团队中的实践数据

## 值得归档

no
"""

# Notes whose citation names a page that does not exist: well-formed template,
# mechanically unverifiable content.
RESEARCH_BAD_PAGE = RESEARCH.replace(
    "page: concept/knowledge-compilation", "page: concept/entirely-invented"
)

# Notes whose anchor points past the end of the raw file.
RESEARCH_BAD_ANCHOR = RESEARCH.replace(
    "raw/docs/karpathy-llm-wiki.md#L3-L5", "raw/docs/karpathy-llm-wiki.md#L900-L950"
)

# Free-form notes: no template sections, so the deterministic parser declines
# and the structurer fallback fires.
NOTES_FREEFORM = "这份材料讲的是知识编译:把综合的结果当作正式产物保存,而不是每次提问都从头推导。"


def _answer(
    *,
    citations=None,
    gaps=None,
    worth_archiving=False,
    text="知识编译把综合的结果当作正式产物保存,而非每次重新推导。",
    confidence="high",
):
    return {
        "text": text,
        "citations": citations
        if citations is not None
        else [
            {
                "page": "concept/knowledge-compilation",
                "raw_anchor": "raw/docs/karpathy-llm-wiki.md#L3-L5",
                "quote": "把综合的结果本身当作正式产物保存",
            }
        ],
        "confidence": confidence,
        "gaps": gaps or [],
        "worth_archiving": worth_archiving,
        "pages_read": [],
    }


@pytest.fixture
def indexed(db, seeded):
    db.rebuild(seeded)
    return db


# --------------------------------------------------------------------------- #
# Query
# --------------------------------------------------------------------------- #


async def test_query_answers_with_verified_citations(config, seeded, indexed) -> None:
    provider = FakeModelProvider(
        {
            "hy4": [
                tool_turn(
                    ("read_index", {}),
                    ("read_page", {"slug": "concept/knowledge-compilation"}),
                ),
                text_turn(RESEARCH),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("什么是知识编译?")

    assert outcome.ok
    answer = outcome.answer
    assert answer.citations[0].page == "concept/knowledge-compilation"
    assert answer.gaps == ["缺少 2026 年之后关于知识编译在大规模团队中的实践数据"]
    assert "concept/knowledge-compilation" in outcome.pages_read
    # The templated notes are parsed in code: no structurer model call happens.
    assert len(provider.model("hy4").calls) == 2


async def test_query_preloads_the_index_and_style(config, seeded, indexed) -> None:
    """Latency layer 1: the index rides along with the task, and the answer
    style reaches the librarian as a runtime fact."""
    provider = FakeModelProvider({"hy4": [text_turn(RESEARCH)]})
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("什么是知识编译?")
    assert outcome.ok

    model = provider.model("hy4")
    first_task = str(model.calls[0]["input"])
    assert "已预载" in first_task
    assert "## 源摘要 / Sources" in first_task  # the index content itself
    first_instructions = model.calls[0]["instructions"]
    assert "答案风格" in first_instructions
    assert "concise" in first_instructions


async def test_query_falls_back_to_structurer_on_unparseable_notes(
    config, seeded, indexed
) -> None:
    """Notes that do not follow the template still get answered — by the model."""
    events: list[tuple[str, dict]] = []
    provider = FakeModelProvider(
        {"hy4": [text_turn(NOTES_FREEFORM), json_turn(_answer())]}
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("什么是知识编译?", on_event=lambda n, d: events.append((n, d)))

    assert outcome.ok
    assert outcome.answer.citations[0].page == "concept/knowledge-compilation"
    # One librarian call + one structurer call.
    assert len(provider.model("hy4").calls) == 2
    assert ("query:structuring", {}) in events


async def test_query_streams_progress_events(config, seeded, indexed) -> None:
    """Tool calls and answer text reach the caller while the run is live."""
    events: list[tuple[str, dict]] = []
    provider = FakeModelProvider(
        {
            "hy4": [
                tool_turn(
                    ("read_index", {}),
                    ("read_page", {"slug": "concept/knowledge-compilation"}),
                ),
                text_turn(RESEARCH),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run(
        "什么是知识编译?", on_event=lambda name, data: events.append((name, data))
    )

    assert outcome.ok
    names = [name for name, _ in events]
    assert names[0] == "query:start"
    assert ("query:tool", {"tool": "read_index", "arguments": {}}) in events
    assert (
        "query:tool",
        {"tool": "read_page", "arguments": {"slug": "concept/knowledge-compilation"}},
    ) in events
    # The draft answer streamed before the run finished.
    streamed = "".join(data["text"] for name, data in events if name == "query:answer_delta")
    assert "知识编译把综合的结果当作正式产物保存" in streamed
    assert "query:parsed" in names
    assert "query:done" in names


async def test_query_reads_the_index_first(config, seeded, indexed) -> None:
    """Index-first navigation is the design, not a hint (§4.3)."""
    provider = FakeModelProvider(
        {
            "hy4": [
                tool_turn(("read_index", {})),
                text_turn(RESEARCH),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    await pipeline.run("什么是知识编译?")

    conversation = str(provider.model("hy4").calls[1]["input"])
    assert "index" in conversation.lower()


async def test_query_rejects_an_answer_citing_a_nonexistent_page(
    config, seeded, indexed
) -> None:
    """An answer whose citation does not resolve is not an answer.

    The templated-notes parse path is in play here, which is the point: the
    parser can produce a well-formed answer, but the mechanical verification
    is still what decides whether it reaches the user.
    """
    provider = FakeModelProvider(
        {
            "hy4": [
                text_turn(RESEARCH_BAD_PAGE),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("随便问点什么")

    assert outcome.status == "rejected"
    assert any("does not exist" in problem for problem in outcome.problems)


async def test_query_rejects_an_invented_raw_anchor(config, seeded, indexed) -> None:
    provider = FakeModelProvider(
        {
            "hy4": [
                text_turn(RESEARCH_BAD_ANCHOR),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("问题")
    assert outcome.status == "rejected"
    assert any("anchor does not resolve" in problem for problem in outcome.problems)


async def test_query_read_budget_is_enforced(config, seeded, indexed) -> None:
    """Over budget returns a partial answer plus gaps, not an endless walk."""
    config.retrieval.max_pages_per_query = 2
    slugs = seeded.list_slugs()
    provider = FakeModelProvider(
        {
            "hy4": [
                tool_turn(*[("read_page", {"slug": slug}) for slug in slugs]),
                text_turn(RESEARCH),
                json_turn(_answer()),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("读很多页")

    assert len(outcome.pages_read) <= 2
    conversation = str(provider.model("hy4").calls[1]["input"])
    assert "read budget reached" in conversation


async def test_query_is_recorded_for_the_cost_panel(config, seeded, indexed) -> None:
    provider = FakeModelProvider(
        {"hy4": [text_turn(RESEARCH), json_turn(_answer())]}
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("问题")

    rows = indexed.list_runs(op="query")
    assert rows and rows[0]["run_id"] == outcome.run_id
    assert "] query |" in seeded.read_log()


async def test_semantic_mode_degrades_to_full_text(config, seeded, indexed) -> None:
    """With no embedder, semantic search falls back rather than failing."""
    from iwiki.db.embed import NullEmbedder

    indexed.embedder = NullEmbedder()
    provider = FakeModelProvider(
        {
            "hy4": [
                tool_turn(("search_wiki", {"query": "知识编译", "mode": "semantic"})),
                text_turn(RESEARCH),
                json_turn(_answer()),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("知识是怎么累积的")

    conversation = str(provider.model("hy4").calls[1]["input"])
    assert "concept/knowledge-compilation" in conversation
    assert outcome.ok


# --------------------------------------------------------------------------- #
# Write-back
# --------------------------------------------------------------------------- #


async def test_archive_is_never_automatic(config, seeded, indexed) -> None:
    """worth_archiving is a proposal; the page appears only when asked for."""
    provider = FakeModelProvider(
        {
            "hy4": [
                text_turn(RESEARCH.replace("## 值得归档\n\nno", "## 值得归档\n\nyes")),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("问题")

    assert outcome.answer.worth_archiving is True
    assert not any(slug.startswith("synthesis/") for slug in seeded.list_slugs())

    slug = archive_answer(
        outcome, config, slug="synthesis/knowledge-compounding", title="知识复利",
        repo=seeded, db=indexed, decided_by="test",
    )
    page = seeded.read_page(slug)
    assert page.frontmatter.sources, "an archived page needs provenance like any other"
    assert "## 依据" in page.body
    assert "] archive |" in seeded.read_log()


async def test_archive_refuses_an_unciteable_answer(config, seeded, indexed) -> None:
    provider = FakeModelProvider(
        {"hy4": [text_turn(NOTES_FREEFORM), json_turn(_answer(citations=[]))]}
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("问题")

    with pytest.raises(ValueError, match="nothing to cite"):
        archive_answer(
            outcome, config, slug="synthesis/x", title="X", repo=seeded, db=indexed
        )


def test_archive_rejects_a_non_synthesis_slug(config, seeded, indexed) -> None:
    from iwiki.pipelines.query import QueryOutcome

    outcome = QueryOutcome(run_id="r", question="q")
    with pytest.raises(ValueError, match="no answer"):
        archive_answer(outcome, config, slug="synthesis/x", title="X", repo=seeded, db=indexed)


# --------------------------------------------------------------------------- #
# Lint L1 — free, so it always runs
# --------------------------------------------------------------------------- #


def test_structural_lint_costs_nothing(config, seeded, indexed) -> None:
    from iwiki.indexmd import rebuild_index

    rebuild_index(seeded, indexed, config)
    pipeline = LintPipeline(config, repo=seeded, db=indexed)
    assert pipeline.structural_findings() == [], "the seeded base is structurally sound"


def test_lint_finds_dead_links(config, seeded, indexed) -> None:
    seeded.patch_page(
        "concept/knowledge-compilation",
        "出自 [[source/karpathy-llm-wiki|原始提案]]",
        "出自 [[source/ghost|幽灵]]",
    )
    indexed.rebuild(seeded)
    checks = {f.check for f in LintPipeline(config, repo=seeded, db=indexed).structural_findings()}
    assert "dead_link" in checks


def test_lint_finds_orphans(config, seeded, indexed) -> None:
    write_raw(seeded, "docs/x.md", "a\nb\nc\n")
    write_page(seeded, "entity/lonely", title="孤儿", body="没人链接我。\n",
               sources=["raw/docs/x.md#L1"])
    indexed.rebuild(seeded)
    findings = LintPipeline(config, repo=seeded, db=indexed).structural_findings()
    assert any(f.check == "orphan_marker" and f.slug == "entity/lonely" for f in findings)


def test_lint_finds_unsourced_pages(config, seeded, indexed) -> None:
    """These should be impossible via the agent path, so finding one means a human did it."""
    seeded.set_frontmatter("concept/three-layer-ownership", {"sources": []})
    indexed.rebuild(seeded)
    findings = LintPipeline(config, repo=seeded, db=indexed).structural_findings()
    assert any(f.check == "missing_provenance" for f in findings)


def test_lint_finds_broken_anchors(config, seeded, indexed) -> None:
    seeded.set_frontmatter(
        "concept/three-layer-ownership",
        {"sources": ["raw/docs/karpathy-llm-wiki.md#L500-L600"]},
    )
    indexed.rebuild(seeded)
    findings = LintPipeline(config, repo=seeded, db=indexed).structural_findings()
    assert any(f.check == "broken_anchor" for f in findings)


def test_lint_finds_expired_ttl(config, seeded, indexed) -> None:
    from datetime import date, timedelta

    old = (date.today() - timedelta(days=400)).isoformat()
    seeded.set_frontmatter("entity/andrej-karpathy", {"updated": old, "ttl_days": 30})
    indexed.rebuild(seeded)
    findings = LintPipeline(config, repo=seeded, db=indexed).structural_findings()
    assert any(f.check == "ttl_expired" for f in findings)


def test_lint_finds_index_drift(config, seeded, indexed) -> None:
    from iwiki.indexmd import rebuild_index

    rebuild_index(seeded, indexed, config)
    write_raw(seeded, "docs/x.md", "a\nb\n")
    write_page(seeded, "concept/unlisted", title="没进索引", body="x。\n",
               sources=["raw/docs/x.md#L1"])
    indexed.rebuild(seeded)
    findings = LintPipeline(config, repo=seeded, db=indexed).structural_findings()
    assert any(f.check == "index_rebuild" and "漏了" in f.message for f in findings)


def test_lint_finds_schema_lag(config, seeded, indexed) -> None:
    (config.layout.schema / "version.txt").write_text("3", encoding="utf-8")
    indexed.rebuild(seeded)
    findings = LintPipeline(config, repo=seeded, db=indexed).structural_findings()
    lagging = [f for f in findings if f.check == "schema_lag"]
    assert len(lagging) == len(seeded.list_slugs())
    assert all(f.severity == "info" for f in lagging)


def test_lint_finds_malformed_frontmatter(config, seeded, indexed) -> None:
    path = seeded.page_path("concept/knowledge-compilation")
    path.write_text("没有 frontmatter 的正文。\n", encoding="utf-8")
    findings = LintPipeline(config, repo=seeded, db=indexed).structural_findings()
    assert any(f.check == "frontmatter_backfill" for f in findings)


async def test_structural_only_run_spends_nothing(config, seeded, indexed) -> None:
    provider = FakeModelProvider({"hy4": [text_turn("should never be called")]})
    pipeline = LintPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run(semantic=False)

    assert provider.total_calls == 0
    assert outcome.cost_usd == 0.0
    assert outcome.health.citation_coverage == 1.0


# --------------------------------------------------------------------------- #
# Lint L2 and the fix whitelist
# --------------------------------------------------------------------------- #


async def test_semantic_findings_cannot_mark_themselves_auto_fixable(
    config, seeded, indexed
) -> None:
    """The model does not decide what runs unattended.

    Even a finding that claims ``auto_fixable: true`` is re-derived from the
    whitelist — otherwise a model could talk its way into editing content
    without review, which is the exact boundary the design draws.
    """
    report = {
        "findings": [
            {
                "check": "contradiction",
                "severity": "error",
                "slug": "concept/knowledge-compilation",
                "message": "与另一页冲突",
                "auto_fixable": True,
                "related": ["concept/retrieval-augmented-generation"],
            }
        ],
        "stage": "semantic",
        "pages_checked": 3,
    }
    provider = FakeModelProvider(
        {"hy4": [text_turn("## 发现\n\n- check: contradiction\n  ..."), json_turn(report)]}
    )
    pipeline = LintPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run(semantic=True, categories=["concept"])

    semantic = [f for f in outcome.findings if f.check == "contradiction"]
    assert semantic, "the semantic finding should be reported"
    assert all(not f.auto_fixable for f in semantic)
    assert "contradiction" not in AUTO_FIX_CHECKS


def test_auto_fix_whitelist_is_exactly_the_four_mechanical_checks() -> None:
    assert {
        "dead_link_rename",
        "frontmatter_backfill",
        "index_rebuild",
        "orphan_marker",
    } == AUTO_FIX_CHECKS


def test_auto_fix_redirects_a_renamed_link(config, seeded, indexed) -> None:
    # rename_page records the old slug as an alias, which is what makes the
    # redirect mechanical rather than a judgement call.
    seeded.rename_page("concept/three-layer-ownership", "concept/ownership-layers")
    indexed.rebuild(seeded)

    pipeline = LintPipeline(config, repo=seeded, db=indexed)
    findings = pipeline.structural_findings()
    renames = [f for f in findings if f.check == "dead_link_rename"]
    assert renames, "a renamed page with an alias should be auto-redirectable"

    results = pipeline.apply_fixes(renames, mode="auto")
    assert any(result.applied for result in results)
    assert "concept/ownership-layers" in seeded.read_page("source/karpathy-llm-wiki").body


def test_auto_fix_backfills_frontmatter_but_never_invents_sources(
    config, seeded, indexed
) -> None:
    """Giving an unsourced page a plausible citation would be the worst
    possible 'fix' — so the backfill refuses to touch provenance."""
    seeded.set_frontmatter(
        "entity/andrej-karpathy", {"sources": [], "confidence": None, "status": None}
    )
    indexed.rebuild(seeded)
    pipeline = LintPipeline(config, repo=seeded, db=indexed)

    findings = pipeline.structural_findings()
    pipeline.apply_fixes(findings, mode="auto")

    page = seeded.read_page("entity/andrej-karpathy")
    assert page.frontmatter.sources == [], "sources must stay empty and visible"
    assert any(f.check == "missing_provenance" for f in findings)


def test_auto_fix_marks_an_orphan_without_inventing_a_link(config, seeded, indexed) -> None:
    write_raw(seeded, "docs/x.md", "a\nb\n")
    write_page(seeded, "entity/lonely", title="孤儿", body="没人链接我。\n",
               sources=["raw/docs/x.md#L1"])
    indexed.rebuild(seeded)
    pipeline = LintPipeline(config, repo=seeded, db=indexed)

    orphans = [f for f in pipeline.structural_findings() if f.check == "orphan_marker"]
    pipeline.apply_fixes(orphans, mode="auto")

    page = seeded.read_page("entity/lonely")
    assert page.frontmatter.status == "draft"
    assert indexed.links_in("entity/lonely") == [], "no link may be fabricated"


def test_auto_mode_refuses_everything_outside_the_whitelist(config, seeded, indexed) -> None:
    from iwiki.models import LintFinding

    pipeline = LintPipeline(config, repo=seeded, db=indexed)
    results = pipeline.apply_fixes(
        [
            LintFinding(
                check="contradiction",
                severity="error",
                slug="concept/knowledge-compilation",
                message="冲突",
                auto_fixable=True,  # the model's claim, deliberately ignored
            )
        ],
        mode="auto",
    )
    assert not results[0].applied
    assert "whitelist" in results[0].detail


def test_fixes_are_committed_as_their_own_change(config, seeded, indexed) -> None:
    """A lint fix is one commit, so it can be reverted independently (§5.1)."""
    write_raw(seeded, "docs/x.md", "a\nb\n")
    write_page(seeded, "entity/lonely", title="孤儿", body="x。\n",
               sources=["raw/docs/x.md#L1"])
    seeded.commit("test: add orphan")
    indexed.rebuild(seeded)

    before = seeded.head_sha()
    pipeline = LintPipeline(config, repo=seeded, db=indexed)
    orphans = [f for f in pipeline.structural_findings() if f.check == "orphan_marker"]
    pipeline.apply_fixes(orphans, mode="auto")

    assert seeded.head_sha() != before
    assert "lint: apply" in seeded.git("log", "-1", "--format=%s")


async def test_empty_answer_triggers_a_retry(config, seeded, indexed) -> None:
    """An Answer with empty text validates perfectly — and is never useful."""
    provider = FakeModelProvider(
        {
            "hy4": [
                text_turn(NOTES_FREEFORM),
                json_turn(_answer(text="")),  # well-formed nothing
                json_turn(_answer(text="知识编译把综合结果当作正式产物保存。")),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("什么是知识编译?")

    assert outcome.ok
    assert outcome.answer.text.strip()
    retry_prompt = str(provider.model("hy4").calls[2]["input"])
    assert "答案正文是空的" in retry_prompt


async def test_honest_no_answer_is_accepted(config, seeded, indexed) -> None:
    """'The wiki cannot answer this' is a result, not a failure."""
    provider = FakeModelProvider(
        {
            "hy4": [
                text_turn(NOTES_FREEFORM),
                json_turn(
                    _answer(
                        text="库里没有关于这个主题的材料。",
                        citations=[],
                        gaps=["需要补充 2026 年之后的基准数据"],
                        confidence="low",
                    )
                ),
            ]
        }
    )
    pipeline = QueryPipeline(config, repo=seeded, db=indexed, run_config=fake_run_config(provider))
    outcome = await pipeline.run("一个库里没有的主题")

    assert outcome.ok
    assert outcome.answer.gaps
    assert outcome.answer.citations == []
