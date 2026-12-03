"""The CLI, driven through typer's runner.

The command line is the P0 deliverable: everything the web app does is
available here first, because a knowledge base you can only operate through a
GUI is one you cannot script, cron, or debug. So the commands get tested like
the API does.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from helpers import write_page, write_raw
from iwiki.agentlib.provider import (
    FakeModelProvider,
    fake_run_config,
    json_turn,
    text_turn,
    tool_turn,
)
from iwiki.cli import app, find_root

runner = CliRunner()


@pytest.fixture
def cli(monkeypatch, kb_root):
    """Run commands against an initialized knowledge base."""
    monkeypatch.setenv("IWIKI_ROOT", str(kb_root))
    monkeypatch.chdir(kb_root)
    return kb_root


def invoke(*args: str):
    return runner.invoke(app, list(args), catch_exceptions=False)


def output(result) -> str:
    """stdout plus stderr — errors are printed to stderr by design."""
    return result.stdout + (result.stderr if result.stderr_bytes else "")


# --------------------------------------------------------------------------- #
# init / info
# --------------------------------------------------------------------------- #


def test_init_creates_the_three_layers(tmp_path) -> None:
    result = invoke("init", str(tmp_path / "fresh"))
    assert result.exit_code == 0
    root = tmp_path / "fresh"
    for expected in ("raw", "wiki", "schema", "iwiki.toml", "wiki/index.md", "wiki/log.md"):
        assert (root / expected).exists(), expected
    assert (root / "schema" / "AGENTS.md").is_file()
    assert (root / ".git").is_dir()


def test_init_is_safe_to_rerun(tmp_path) -> None:
    invoke("init", str(tmp_path / "fresh"))
    custom = tmp_path / "fresh" / "schema" / "style.md"
    custom.write_text("# 我的风格规则\n", encoding="utf-8")

    result = invoke("init", str(tmp_path / "fresh"))
    assert result.exit_code == 0
    assert custom.read_text(encoding="utf-8") == "# 我的风格规则\n"


def test_info_never_prints_the_key(cli) -> None:
    """info reports where a credential comes from, never its value."""
    result = invoke("info")
    assert result.exit_code == 0
    assert "OPENAI_API_KEY" in result.stdout
    assert "environment" in result.stdout or "system keychain" in result.stdout
    assert "test-key-not-used-offline" not in result.stdout, "the key itself must never print"


def test_root_discovery_walks_upward(cli, monkeypatch) -> None:
    """Running from anywhere inside the base should just work."""
    nested = cli / "wiki" / "concepts"
    monkeypatch.delenv("IWIKI_ROOT", raising=False)
    monkeypatch.chdir(nested)
    assert find_root() == cli


def test_missing_knowledge_base_explains_the_fix(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("IWIKI_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["info"])
    assert result.exit_code != 0
    assert "iwiki init" in output(result)


# --------------------------------------------------------------------------- #
# rebuild / health
# --------------------------------------------------------------------------- #


def test_rebuild_and_health_on_a_seeded_base(cli, seeded, monkeypatch) -> None:
    monkeypatch.setenv("IWIKI_ROOT", str(seeded.root))
    assert invoke("rebuild").exit_code == 0

    result = invoke("health")
    assert result.exit_code == 0
    assert "引用覆盖率" in result.stdout
    assert "100.0%" in result.stdout


def test_rebuild_fresh_proves_the_db_is_disposable(cli, seeded, monkeypatch) -> None:
    monkeypatch.setenv("IWIKI_ROOT", str(seeded.root))
    invoke("rebuild")
    assert seeded.layout.derived_db.is_file()

    result = invoke("rebuild", "--fresh")
    assert result.exit_code == 0
    assert "已删除" in result.stdout
    assert "6 页" in result.stdout


def test_health_on_an_empty_base_says_so(cli) -> None:
    result = invoke("health")
    assert result.exit_code == 0
    assert "还没有页面" in result.stdout


# --------------------------------------------------------------------------- #
# lint
# --------------------------------------------------------------------------- #


def test_structural_lint_is_free_and_reports_cleanly(cli, seeded, monkeypatch) -> None:
    monkeypatch.setenv("IWIKI_ROOT", str(seeded.root))
    invoke("rebuild")
    result = invoke("lint", "--structural-only")
    assert result.exit_code == 0
    assert "健康度" in result.stdout


def test_lint_reports_an_orphan_and_offers_the_fix(cli, seeded, monkeypatch) -> None:
    monkeypatch.setenv("IWIKI_ROOT", str(seeded.root))
    write_raw(seeded, "docs/o.md", "a\nb\n")
    write_page(
        seeded, "entity/lonely", title="孤儿", body="没人链接我。\n", sources=["raw/docs/o.md#L1"]
    )
    invoke("rebuild")

    result = invoke("lint", "--structural-only")
    assert "entity/lonely" in result.stdout
    assert "orphan_marker" in result.stdout
    assert "可自动修复" in result.stdout, "the CLI should say the fix is mechanical"


def test_lint_fix_applies_only_the_whitelist(cli, seeded, monkeypatch) -> None:
    monkeypatch.setenv("IWIKI_ROOT", str(seeded.root))
    write_raw(seeded, "docs/o.md", "a\nb\n")
    write_page(
        seeded, "entity/lonely", title="孤儿", body="x。\n", sources=["raw/docs/o.md#L1"]
    )
    invoke("rebuild")

    result = invoke("lint", "--structural-only", "--fix")
    assert result.exit_code == 0
    assert "已修复" in result.stdout
    assert seeded.read_page("entity/lonely").frontmatter.status == "draft"


# --------------------------------------------------------------------------- #
# ingest / query, driven by the fake model
# --------------------------------------------------------------------------- #

RECORD = """## 源摘要

一篇讨论单写者队列的短文。

## 源页面

- slug: source/queue
  title: 单写者队列
  action: create
  evidence: raw/docs/queue.md#L1-L5
  rationale: 本次 ingest 的源摘要页。

## 概念页面

- slug: concept/single-writer-queue
  title: 单写者队列
  action: create
  evidence: raw/docs/queue.md#L1-L5
  rationale: 本源提出该概念。

## 链接

- source/queue -> concept/single-writer-queue : mentions

## 矛盾

无

## 需要人工介入

无
"""

SOURCE_BODY = (
    "一篇关于单写者队列的短文。\n\n## 核心内容\n\n"
    "见 [[concept/single-writer-queue|单写者队列]]。\n"
)
CONCEPT_BODY = (
    "所有写操作串行进入队列。\n\n## 解决什么问题\n\n"
    "并发写会互相覆盖。\n出自 [[source/queue|短文]]。\n"
)


@pytest.fixture
def ingest_cli(cli, monkeypatch, seeded):
    """CLI pointed at a seeded base, with the model replaced."""
    monkeypatch.setenv("IWIKI_ROOT", str(seeded.root))
    write_raw(seeded, "docs/queue.md", "单写者队列\n第二行\n第三行\n第四行\n第五行\n")
    seeded.commit("test: add source")

    provider = FakeModelProvider(
        {"hy4": [text_turn(RECORD)]},
        routes={
            "这一个页面:`source/queue`": [
                tool_turn(
                    (
                        "upsert_page",
                        {
                            "slug": "source/queue",
                            "title": "单写者队列",
                            "body": SOURCE_BODY,
                            "sources": ["raw/docs/queue.md#L1-L5"],
                            "reason": "源摘要页",
                        },
                    )
                ),
                text_turn("已写入。"),
            ],
            "这一个页面:`concept/single-writer-queue`": [
                tool_turn(
                    (
                        "upsert_page",
                        {
                            "slug": "concept/single-writer-queue",
                            "title": "单写者队列",
                            "body": CONCEPT_BODY,
                            "sources": ["raw/docs/queue.md#L1-L5"],
                            "reason": "本源提出该概念",
                        },
                    )
                ),
                text_turn("已写入。"),
            ],
        },
    )

    # The CLI builds its own pipeline, so patch at the construction point and
    # skip the live credential wiring.
    import iwiki.cli as cli_module
    from iwiki.pipelines.ingest import IngestPipeline
    from iwiki.pipelines.query import QueryPipeline

    monkeypatch.setattr(
        "iwiki.agentlib.provider.configure_models", lambda *a, **k: None, raising=True
    )

    original_ingest = IngestPipeline.__init__
    original_query = QueryPipeline.__init__

    def patched_ingest(self, config, **kwargs):
        kwargs["run_config"] = fake_run_config(provider)
        original_ingest(self, config, **kwargs)

    def patched_query(self, config, **kwargs):
        kwargs["run_config"] = fake_run_config(provider)
        original_query(self, config, **kwargs)

    monkeypatch.setattr(IngestPipeline, "__init__", patched_ingest)
    monkeypatch.setattr(QueryPipeline, "__init__", patched_query)
    assert cli_module  # keep the import meaningful
    return provider


def test_ingest_writes_pages_and_reports_cost(ingest_cli, seeded) -> None:
    result = invoke("ingest", "raw/docs/queue.md", "--yes")
    assert result.exit_code == 0, result.stdout
    assert "① normalize" in result.stdout
    assert "② analyze" in result.stdout
    assert "merged" in result.stdout
    assert seeded.page_exists("concept/single-writer-queue")
    assert seeded.page_exists("source/queue")


def test_dry_run_previews_without_writing(ingest_cli, seeded) -> None:
    """--dry-run must hold even when the plan is routine.

    It used to be expressed as a rejecting approval gate, which is only
    consulted when a plan is risky — so a low-risk plan sailed past it and
    wrote. The stop is now in the pipeline itself.
    """
    before = set(seeded.list_slugs())
    head_before = seeded.head_sha()

    result = invoke("ingest", "raw/docs/queue.md", "--dry-run")
    assert result.exit_code == 0
    assert "计划预览" in result.stdout
    assert "未写入任何内容" in result.stdout
    assert set(seeded.list_slugs()) == before
    assert seeded.head_sha() == head_before


def test_ingest_a_directory_expands_to_its_files(ingest_cli, seeded) -> None:
    result = invoke("ingest", "raw/docs", "--yes")
    assert result.exit_code == 0
    # raw/docs holds the seeded source as well, so the directory expands to two.
    assert "(1/2)" in result.stdout
    assert "(2/2)" in result.stdout


def test_ingest_a_missing_path_fails_without_a_traceback(ingest_cli) -> None:
    result = invoke("ingest", "raw/docs/nope.pdf", "--yes")
    combined = output(result)
    assert "失败" in combined
    assert "not a file" in combined
    assert "Traceback" not in combined


def test_query_prints_citations_and_gaps(ingest_cli, seeded, monkeypatch) -> None:
    invoke("rebuild")
    answer = {
        "text": (
            "知识编译把综合结果当作正式产物保存。"
            "见 [[concept/knowledge-compilation|知识编译]]。"
        ),
        "citations": [
            {
                "page": "concept/knowledge-compilation",
                "raw_anchor": "raw/docs/karpathy-llm-wiki.md#L3-L5",
                "quote": "把综合的结果本身当作正式产物保存",
            }
        ],
        "confidence": "high",
        "gaps": ["缺少大规模团队的实践数据"],
        "worth_archiving": False,
        "pages_read": [],
    }
    ingest_cli._scripts["hy4"] = [
        text_turn("这份材料讲的是知识编译,把综合结果当作正式产物保存。"),
        json_turn(answer),
    ]
    ingest_cli.models.clear()

    result = invoke("query", "什么是知识编译?")
    assert result.exit_code == 0
    assert "引用" in result.stdout
    assert "concept/knowledge-compilation" in result.stdout
    assert "知识缺口" in result.stdout
    assert "缺少大规模团队的实践数据" in result.stdout
    # The wikilink in the answer text must render, not collapse to [].
    assert "知识编译" in result.stdout


# --------------------------------------------------------------------------- #
# trace
# --------------------------------------------------------------------------- #


def test_trace_lists_nothing_gracefully(cli) -> None:
    result = invoke("trace")
    assert result.exit_code == 0
    assert "还没有 trace" in result.stdout


def test_trace_of_an_unknown_run_fails_clearly(cli) -> None:
    result = runner.invoke(app, ["trace", "does-not-exist"])
    assert result.exit_code != 0
    assert "找不到 trace" in output(result)
