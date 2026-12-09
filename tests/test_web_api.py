"""Web API, driven end to end with the fake model.

The interesting case is the approval gate: an ingest must *pause* mid-run
waiting for an HTTP call, then continue. That is the hardest part of putting a
human in the loop over a request/response protocol, so it is tested directly
rather than assumed.
"""

from __future__ import annotations

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from helpers import write_raw
from iwiki.agentlib.provider import (
    FakeModelProvider,
    fake_run_config,
    json_turn,
    text_turn,
    tool_turn,
)
from iwiki.web.app import create_app

SOURCE_TEXT = """# 单写者队列

所有写操作串行进入队列,一次只有一个 worker 持有仓库写锁。

人类在 Web 端的直接编辑走乐观锁,基于 content_hash。

不做分布式锁,不做 CRDT。规模上来再说。
"""

NOTES = """## 调研记录

读了 raw/docs/queue.md(7 行)。提出「单写者队列」概念,证据在 L1-L7。
"""

BODY = (
    "所有写操作串行进入队列,一次只有一个 worker 持有仓库写锁。\n\n"
    "## 解决什么问题\n\n"
    "并发写会让版本历史互相覆盖。\n"
    "见 [[concept/knowledge-compilation|知识编译]]。\n"
)

PLAN = {
    "source_slug": "source/queue",
    "source_title": "单写者队列",
    "source_summary": "讨论小团队规模下的并发写方案。",
    "entities": [],
    "concepts": [
        {
            "slug": "concept/single-writer-queue",
            "type": "concept",
            "action": "create",
            "rationale": "本源提出该概念。",
            "target_sections": [],
            "evidence": ["raw/docs/queue.md#L1-L7"],
        }
    ],
    "syntheses": [],
    "links": [],
    "contradictions": [],
    "needs_human": [],
}


def _script():
    return FakeModelProvider(
        {"hy4": [text_turn(NOTES), json_turn(PLAN)]},
        routes={
            "这一个页面:`concept/single-writer-queue`": [
                tool_turn(
                    (
                        "upsert_page",
                        {
                            "slug": "concept/single-writer-queue",
                            "title": "单写者队列",
                            "body": BODY,
                            "sources": ["raw/docs/queue.md#L1-L7"],
                            "reason": "本源提出该概念",
                        },
                    )
                ),
                text_turn("已写入 concept/single-writer-queue。"),
            ],
            # The synthesized source page needs its own scripted editor. Without
            # one it is correctly reported as not written, and the run is partial.
            "这一个页面:`source/queue`": [
                tool_turn(
                    (
                        "upsert_page",
                        {
                            "slug": "source/queue",
                            "title": "单写者队列",
                            "body": "一篇讨论单写者队列的源摘要。\n",
                            "sources": ["raw/docs/queue.md#L1-L7"],
                            "reason": "源摘要页",
                        },
                    )
                ),
                text_turn("已写入 source/queue。"),
            ],
        },
    )


@pytest.fixture
async def client(config, seeded, db):
    write_raw(seeded, "docs/queue.md", SOURCE_TEXT)
    seeded.commit("test: add source")
    db.rebuild(seeded)

    app = create_app(config, run_config=fake_run_config(_script()), cors=False)
    app.state.repo = seeded
    app.state.db = db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def _wait_for(http: AsyncClient, url: str, predicate, *, tries: int = 200):
    """Poll a status endpoint until the condition holds."""
    for _ in range(tries):
        payload = (await http.get(url)).json()
        if predicate(payload):
            return payload
        await asyncio.sleep(0.01)
    raise AssertionError(f"condition never met for {url}: {payload}")


# --------------------------------------------------------------------------- #
# Read endpoints
# --------------------------------------------------------------------------- #


async def test_config_exposes_no_secrets(client: AsyncClient) -> None:
    payload = (await client.get("/api/config")).json()
    serialized = str(payload).lower()
    assert "api_key" not in serialized
    assert "sk-" not in serialized
    assert payload["language"] == "zh-CN"


async def test_get_page_includes_backlinks_and_provenance(client: AsyncClient) -> None:
    payload = (await client.get("/api/pages/concept/knowledge-compilation")).json()
    assert payload["title"] == "知识编译"
    assert payload["links_in"], "backlinks are derived and must be served"
    assert all(source["resolves"] for source in payload["sources"])
    assert payload["history"], "page history comes from git"


async def test_get_missing_page_is_404(client: AsyncClient) -> None:
    assert (await client.get("/api/pages/concept/ghost")).status_code == 404


async def test_raw_endpoint_serves_a_citation_anchor(client: AsyncClient) -> None:
    """Clicking a provenance link must land on the actual source lines."""
    response = await client.get(
        "/api/raw/raw/docs/karpathy-llm-wiki.md", params={"start": 1, "end": 3}
    )
    assert response.status_code == 200
    assert "llm-wiki" in response.json()["text"]


async def test_raw_endpoint_refuses_escape(client: AsyncClient) -> None:
    """Percent-encoded so the traversal survives URL normalization.

    A plain ``../..`` is collapsed by the HTTP client before it is ever sent,
    which would make this test pass without exercising the check at all.
    """
    response = await client.get("/api/raw/..%2F..%2Fetc%2Fpasswd")
    assert response.status_code in {400, 404}
    assert "root:" not in response.text


async def test_graph_and_health(client: AsyncClient) -> None:
    graph = (await client.get("/api/graph")).json()
    assert graph["nodes"] and graph["edges"]

    health = (await client.get("/api/health")).json()
    assert health["targets"]["citation_coverage"]["ok"] is True


async def test_search_reports_semantic_availability(client: AsyncClient) -> None:
    payload = (await client.get("/api/search", params={"q": "知识编译"})).json()
    assert payload["hits"]
    assert "semantic_available" in payload


async def test_cost_panel_is_always_available(client: AsyncClient) -> None:
    payload = (await client.get("/api/cost")).json()
    assert "today" in payload
    assert payload["limits"]["per_day_usd"] > 0


# --------------------------------------------------------------------------- #
# Normalize preview — before any model call
# --------------------------------------------------------------------------- #


async def test_normalize_preview_costs_nothing(client: AsyncClient) -> None:
    """The workbench previews the conversion before spending a token (§7.3 ①)."""
    response = await client.post(
        "/api/sources/normalize", json={"source": "raw/docs/queue.md"}
    )
    payload = response.json()
    assert response.status_code == 200
    assert "单写者队列" in payload["markdown"]
    assert payload["lines"] > 0


async def test_upload_lands_in_raw(client: AsyncClient) -> None:
    response = await client.post(
        "/api/sources",
        files={"file": ("notes.md", b"# uploaded\n\ncontent\n", "text/markdown")},
    )
    assert response.json()["source_id"] == "raw/docs/notes.md"


async def test_upload_same_name_different_content_never_overwrites(client: AsyncClient) -> None:
    """A collision must not replace the old source.

    Overwriting would leave every citation anchored to raw/notes.md#L… still
    "resolving" while quoting different content — the corruption the citation
    check cannot catch.
    """
    await client.post(
        "/api/sources",
        files={"file": ("notes.md", b"first document\n", "text/markdown")},
    )
    second = await client.post(
        "/api/sources",
        files={"file": ("notes.md", b"a different document\n", "text/markdown")},
    )
    payload = second.json()
    assert payload["source_id"].startswith("raw/docs/src-")
    assert payload["source_id"].endswith(".md")
    assert payload["note"]

    original = await client.get("/api/raw/raw/docs/notes.md")
    assert original.json()["text"] == "first document\n"


async def test_upload_identical_content_is_idempotent(client: AsyncClient) -> None:
    body = b"# same\n\nbytes\n"
    first = await client.post(
        "/api/sources", files={"file": ("notes.md", body, "text/markdown")}
    )
    second = await client.post(
        "/api/sources", files={"file": ("notes.md", body, "text/markdown")}
    )
    assert second.json()["source_id"] == first.json()["source_id"] == "raw/docs/notes.md"
    assert second.json()["note"]


async def test_upload_cannot_escape_raw(client: AsyncClient) -> None:
    response = await client.post(
        "/api/sources",
        files={"file": ("../../escape.md", b"x", "text/markdown")},
    )
    # The filename is reduced to its basename, so it lands inside raw/.
    assert response.status_code == 200
    assert response.json()["source_id"].startswith("raw/")


# --------------------------------------------------------------------------- #
# Ingest with the approval gate
# --------------------------------------------------------------------------- #


async def test_ingest_runs_and_leaves_a_review_branch(client: AsyncClient, seeded) -> None:
    start = await client.post("/api/ingest", json={"source": "raw/docs/queue.md"})
    run_id = start.json()["run_id"]

    payload = await _wait_for(
        client, f"/api/ingest/{run_id}", lambda p: p["status"] != "running"
    )
    assert payload["status"] == "awaiting_review", payload
    assert "concept/single-writer-queue" in payload["outcome"]["created"]

    diff = (await client.get(f"/api/ingest/{run_id}/diff")).json()
    assert "wiki/concepts/single-writer-queue.md" in diff["files"]
    assert "+" in diff["diff"]


async def test_merge_lands_the_change_on_main(client: AsyncClient, seeded) -> None:
    start = await client.post("/api/ingest", json={"source": "raw/docs/queue.md"})
    run_id = start.json()["run_id"]
    await _wait_for(client, f"/api/ingest/{run_id}", lambda p: p["status"] != "running")

    merged = (await client.post(f"/api/ingest/{run_id}/merge")).json()
    assert merged["merged"] is True
    assert seeded.current_branch() == "main"
    assert seeded.page_exists("concept/single-writer-queue")


async def test_discard_throws_the_branch_away(client: AsyncClient, seeded) -> None:
    """Rejecting at review must leave main untouched."""
    start = await client.post("/api/ingest", json={"source": "raw/docs/queue.md"})
    run_id = start.json()["run_id"]
    await _wait_for(client, f"/api/ingest/{run_id}", lambda p: p["status"] != "running")

    assert (await client.post(f"/api/ingest/{run_id}/discard")).json()["discarded"] is True
    assert seeded.current_branch() == "main"
    assert not seeded.page_exists("concept/single-writer-queue")


async def test_approval_gate_blocks_then_resolves(client: AsyncClient, config) -> None:
    """The run pauses mid-flight until a separate HTTP call answers it.

    This is the mechanism that makes human-in-the-loop work over a
    request/response protocol, and the reason the gate is a first-class
    abstraction rather than a prompt.
    """
    config.approval.bulk_page_threshold = 1  # force the gate to open

    start = await client.post("/api/ingest", json={"source": "raw/docs/queue.md"})
    run_id = start.json()["run_id"]

    waiting = await _wait_for(
        client, f"/api/ingest/{run_id}", lambda p: p["awaiting_approval"]
    )
    assert waiting["status"] == "running"
    assert waiting["plan"]["concepts"][0]["slug"] == "concept/single-writer-queue"
    assert waiting["approval_reasons"]

    approve = await client.post(
        f"/api/ingest/{run_id}/approve", json={"approved": True, "note": "looks right"}
    )
    assert approve.status_code == 200

    done = await _wait_for(
        client, f"/api/ingest/{run_id}", lambda p: p["status"] != "running"
    )
    # The source page is written too: the pipeline synthesizes it, and the
    # editor for it is scripted. A run that wrote only the concept page was the
    # old behaviour this assertion used to bless.
    assert set(done["outcome"]["created"]) == {
        "source/queue",
        "concept/single-writer-queue",
    }


async def test_rejecting_at_the_gate_writes_nothing(client: AsyncClient, config, seeded) -> None:
    config.approval.bulk_page_threshold = 1
    before = set(seeded.list_slugs())

    start = await client.post("/api/ingest", json={"source": "raw/docs/queue.md"})
    run_id = start.json()["run_id"]
    await _wait_for(client, f"/api/ingest/{run_id}", lambda p: p["awaiting_approval"])
    await client.post(f"/api/ingest/{run_id}/approve", json={"approved": False})

    done = await _wait_for(
        client, f"/api/ingest/{run_id}", lambda p: p["status"] != "running"
    )
    assert done["status"] == "rejected"
    assert set(seeded.list_slugs()) == before


async def test_approving_a_run_that_is_not_waiting_is_a_conflict(client: AsyncClient) -> None:
    start = await client.post("/api/ingest", json={"source": "raw/docs/queue.md"})
    run_id = start.json()["run_id"]
    await _wait_for(client, f"/api/ingest/{run_id}", lambda p: p["status"] != "running")

    response = await client.post(f"/api/ingest/{run_id}/approve", json={"approved": True})
    assert response.status_code == 409


async def test_sse_stream_reports_the_stages(client: AsyncClient) -> None:
    start = await client.post("/api/ingest", json={"source": "raw/docs/queue.md"})
    run_id = start.json()["run_id"]
    await _wait_for(client, f"/api/ingest/{run_id}", lambda p: p["status"] != "running")

    async with client.stream("GET", f"/api/ingest/{run_id}/events") as response:
        body = ""
        async for chunk in response.aiter_text():
            body += chunk
            if "event: end" in body:
                break
    assert "normalize:done" in body
    assert "analyze:done" in body
    assert "edit:page:done" in body


async def test_unknown_run_is_404(client: AsyncClient) -> None:
    assert (await client.get("/api/ingest/nope")).status_code == 404


# --------------------------------------------------------------------------- #
# Query and archive
# --------------------------------------------------------------------------- #


async def test_query_returns_an_answer_with_citations(config, seeded, db) -> None:
    answer = {
        "text": "知识编译把综合结果当作正式产物保存。",
        "citations": [
            {
                "page": "concept/knowledge-compilation",
                "raw_anchor": "raw/docs/karpathy-llm-wiki.md#L3-L5",
                "quote": "把综合的结果本身当作正式产物保存",
            }
        ],
        "confidence": "high",
        "gaps": ["缺少大规模实践数据"],
        "worth_archiving": True,
        "pages_read": [],
    }
    provider = FakeModelProvider(
        {
            "hy4": [
                text_turn("这份材料讲的是知识编译,把综合结果当作正式产物保存。"),
                json_turn(answer),
            ]
        }
    )
    db.rebuild(seeded)
    app = create_app(config, run_config=fake_run_config(provider), cors=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        start = await http.post("/api/query", json={"question": "什么是知识编译?"})
        run_id = start.json()["run_id"]
        payload = await _wait_for(
            http, f"/api/query/{run_id}", lambda p: p["status"] != "running"
        )
        assert payload["answer"]["citations"][0]["page"] == "concept/knowledge-compilation"
        assert payload["answer"]["gaps"] == ["缺少大规模实践数据"]
        assert payload["answer"]["worth_archiving"] is True

        archived = await http.post(
            f"/api/query/{run_id}/archive",
            json={"slug": "synthesis/knowledge-compounding", "title": "知识复利"},
        )
        assert archived.json()["archived"] == "synthesis/knowledge-compounding"


# --------------------------------------------------------------------------- #
# Human editing — optimistic locking
# --------------------------------------------------------------------------- #


async def test_human_edit_applies(client: AsyncClient) -> None:
    page = (await client.get("/api/pages/concept/knowledge-compilation")).json()
    response = await client.patch(
        "/api/pages/concept/knowledge-compilation",
        json={
            "body": page["body"] + "\n人工补充的一句。\n",
            "frontmatter": {},
            "content_hash": page["content_hash"],
            "message": "human: add a line",
        },
    )
    assert response.status_code == 200
    updated = (await client.get("/api/pages/concept/knowledge-compilation")).json()
    assert "人工补充的一句。" in updated["body"]


async def test_stale_edit_is_refused_not_merged(client: AsyncClient) -> None:
    """Silently losing someone's edit is worse than making them reload."""
    page = (await client.get("/api/pages/concept/knowledge-compilation")).json()
    first = await client.patch(
        "/api/pages/concept/knowledge-compilation",
        json={"body": page["body"] + "\nA 的修改。\n", "frontmatter": {},
              "content_hash": page["content_hash"]},
    )
    assert first.status_code == 200

    second = await client.patch(
        "/api/pages/concept/knowledge-compilation",
        json={"body": page["body"] + "\nB 的修改。\n", "frontmatter": {},
              "content_hash": page["content_hash"]},  # the now-stale hash
    )
    assert second.status_code == 409
    current = (await client.get("/api/pages/concept/knowledge-compilation")).json()
    assert "A 的修改。" in current["body"]
    assert "B 的修改。" not in current["body"]


# --------------------------------------------------------------------------- #
# Lint and inbox
# --------------------------------------------------------------------------- #


async def test_lint_run_and_whitelisted_fix(client: AsyncClient, seeded, db) -> None:
    write_raw(seeded, "docs/orphan-src.md", "a\nb\n")
    seeded.write_page(
        "entity/lonely",
        {"title": "孤儿", "type": "entity", "sources": ["raw/docs/orphan-src.md#L1"]},
        "没人链接我。\n",
    )
    db.rebuild(seeded)

    started = await client.post("/api/lint/run", json={"semantic": False})
    assert started.json()["status"] == "running"
    report = await _wait_for(
        client, f"/api/lint/{started.json()['run_id']}", lambda p: p["status"] != "running"
    )
    orphan = [f for f in report["findings"] if f["check"] == "orphan_marker"]
    assert orphan and orphan[0]["auto_fixable"] is True

    fixed = (
        await client.post(
            "/api/lint/fix", json={"finding_ids": [orphan[0]["id"]], "mode": "auto"}
        )
    ).json()
    assert fixed["applied"] == 1
    assert seeded.read_page("entity/lonely").frontmatter.status == "draft"


async def test_lint_fix_before_a_run_is_a_conflict(client: AsyncClient) -> None:
    assert (await client.post("/api/lint/fix", json={})).status_code == 409


async def test_inbox_lists_pending_decisions(client: AsyncClient, seeded, db) -> None:
    seeded.write_inbox(
        "contradiction-2026-11-30-abc",
        "---\npage_a: concept/a\npage_b: concept/b\nclaim_a: 甲\nclaim_b: 乙\n"
        "status: open\ncreated: 2026-11-30\n---\n\n冲突。\n",
    )
    db.rebuild(seeded)

    payload = (await client.get("/api/inbox")).json()
    assert any(item["kind"] == "contradiction" for item in payload["items"])
    assert payload["contradictions"]

    identifier = payload["contradictions"][0]["id"]
    resolved = await client.post(f"/api/contradictions/{identifier}/resolve", json={})
    assert resolved.json()["status"] == "resolved"
    assert (await client.get("/api/health")).json()["metrics"]["open_contradictions"] == 0


async def test_trace_is_replayable(client: AsyncClient) -> None:
    start = await client.post("/api/ingest", json={"source": "raw/docs/queue.md"})
    run_id = start.json()["run_id"]
    await _wait_for(client, f"/api/ingest/{run_id}", lambda p: p["status"] != "running")

    runs = (await client.get("/api/runs")).json()
    assert runs["recorded"], "the run must be recorded for the cost panel"


async def test_normalize_preview_of_repo_returns_digest_and_indexes_graph(client, tmp_path) -> None:
    """A repository previews as the codegraph digest; the graph lands in the db."""
    origin = tmp_path / "webrepo"
    (origin / "pkg").mkdir(parents=True)
    (origin / "pkg" / "mod.py").write_text(
        '"""Web repo fixture."""\n\n\ndef thing() -> int:\n    return 1\n',
        encoding="utf-8",
    )
    (origin / ".git").mkdir()

    response = await client.post("/api/sources/normalize", json={"source": str(origin)})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["path"] == "raw/code/webrepo"
    assert payload["normalizer"] == "codegraph"
    assert "`thing`:function(L4)" in payload["markdown"]

    graph = client._transport.app.state.db.code_graph("raw/code/webrepo")
    assert any(node["name"] == "pkg/mod.py" for node in graph["nodes"])

    # Re-preview of the unchanged repo is cached, not re-snapshotted.
    again = await client.post("/api/sources/normalize", json={"source": str(origin)})
    assert again.json()["cached"] is True

    graph = (await client.get("/api/code-graph")).json()
    assert any(node["name"] == "pkg/mod.py" for node in graph["nodes"])
    assert any(node["name"] == "thing" for node in graph["nodes"])


async def test_web_ingest_of_repo_via_preview_path(config, seeded, db, tmp_path) -> None:
    """The workbench flow end to end: preview a repo, then start the ingest
    with the preview's path. The snapshot path is the origin now — it must
    register in place, never trip the name-collision refusal."""
    origin = tmp_path / "webrepo"
    (origin / "pkg").mkdir(parents=True)
    (origin / "pkg" / "mod.py").write_text(
        '"""Web repo."""\n\n\ndef thing() -> int:\n    return 1\n', encoding="utf-8"
    )
    (origin / ".git").mkdir()

    plan = {
        "source_slug": "source/webrepo",
        "source_title": "webrepo",
        "source_summary": "一个用于测试的 Python 包。",
        "entities": [
            {
                "slug": "source/webrepo",
                "type": "source",
                "action": "create",
                "rationale": "必建。",
                "target_sections": [],
                "evidence": ["raw/code/webrepo/pkg/mod.py#L4-L5"],
                "title": "webrepo",
                "merge_from": [],
            }
        ],
        "concepts": [],
        "syntheses": [],
        "links": [],
        "contradictions": [],
        "needs_human": [],
    }
    provider = FakeModelProvider(
        {
            "hy4": [
                text_turn("该仓库定义了 pkg.mod.thing,内容简单。"),
                json_turn(plan),
            ]
        },
        routes={
            "这一个页面:`source/webrepo`": [
                tool_turn(
                    (
                        "upsert_page",
                        {
                            "slug": "source/webrepo",
                            "title": "webrepo",
                            "body": "测试仓库源页,入口是 pkg.mod.thing。\n",
                            "sources": ["raw/code/webrepo/pkg/mod.py#L4-L5"],
                            "reason": "测试写入",
                        },
                    )
                ),
                text_turn("已写入 source/webrepo。"),
            ]
        },
    )
    app = create_app(config, run_config=fake_run_config(provider), cors=False)
    app.state.repo = seeded
    app.state.db = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
        preview = (
            await http.post("/api/sources/normalize", json={"source": str(origin)})
        ).json()
        assert preview["path"] == "raw/code/webrepo"

        started = await http.post("/api/ingest", json={"source": preview["path"]})
        assert started.status_code == 200, started.text
        run_id = started.json()["run_id"]
        payload = await _wait_for(http, f"/api/ingest/{run_id}", lambda p: p["status"] != "running")
        # auto_merge=False on the web: the run parks on a review branch.
        assert payload["status"] == "awaiting_review", payload.get("error")
        assert payload["outcome"]["created"] == ["source/webrepo"]

        merged = (await http.post(f"/api/ingest/{run_id}/merge")).json()
        assert merged["merged"] is True
        assert seeded.page_exists("source/webrepo")
        page = seeded.read_page("source/webrepo")
        assert page.frontmatter.sources == ["raw/code/webrepo/pkg/mod.py#L4-L5"]

        graph = db.code_graph("raw/code/webrepo")
        assert any(node["name"] == "thing" for node in graph["nodes"])
