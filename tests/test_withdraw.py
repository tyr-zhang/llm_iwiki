"""Withdrawing a source: scope, reversibility, and re-ingest gating."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from helpers import write_page, write_raw
from iwiki.context import AutoApproveGate
from iwiki.pipelines.ingest import IngestPipeline
from iwiki.web.app import create_app


@pytest.fixture
async def http(config, seeded, db):
    db.rebuild(seeded)
    app = create_app(config, cors=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        yield client


async def test_preview_writes_nothing(http, seeded) -> None:
    before = seeded.head_sha()
    response = await http.post(
        "/api/sources/withdraw/preview",
        json={"path": "raw/docs/karpathy-llm-wiki.md"},
    )
    assert response.status_code == 200
    assert seeded.head_sha() == before


async def test_withdraw_drafts_only_sole_pages(http, seeded) -> None:
    raw_b = write_raw(seeded, "docs/other.md", "另一份\n")
    write_page(
        seeded,
        "concept/shared2",
        title="共享",
        body="两份都支持。\n",
        sources=["raw/docs/karpathy-llm-wiki.md#L1", f"{raw_b}#L1"],
    )
    seeded.commit("test: shared page")
    response = await http.post(
        "/api/sources/withdraw",
        json={"path": "raw/docs/karpathy-llm-wiki.md", "action": "draft"},
    )
    body = response.json()
    assert "concept/shared2" not in body["affected"]
    assert seeded.read_page("concept/shared2").frontmatter.status != "draft"
    assert seeded.read_page(body["affected"][0]).frontmatter.status == "draft"


async def test_withdraw_is_one_reversible_commit(http, seeded) -> None:
    before = seeded.head_sha()
    response = await http.post(
        "/api/sources/withdraw",
        json={"path": "raw/docs/karpathy-llm-wiki.md", "action": "draft"},
    )
    commit = response.json()["commit"]
    assert commit and commit != before
    seeded.revert(commit)
    assert seeded.read_page("concept/knowledge-compilation").frontmatter.status != "draft"


async def test_keep_changes_no_pages(http) -> None:
    response = await http.post(
        "/api/sources/withdraw",
        json={"path": "raw/docs/karpathy-llm-wiki.md", "action": "keep"},
    )
    assert response.json()["affected"] == []


async def test_unknown_action_is_refused(http) -> None:
    response = await http.post(
        "/api/sources/withdraw",
        json={"path": "raw/docs/karpathy-llm-wiki.md", "action": "nuke"},
    )
    assert response.status_code == 400


async def test_source_library_lists_support(http) -> None:
    payload = (await http.get("/api/sources")).json()
    entry = next(s for s in payload["sources"] if s["path"] == "raw/docs/karpathy-llm-wiki.md")
    assert entry["pages"] >= 1


async def test_withdrawn_source_does_not_silently_return(config, seeded, db) -> None:
    """A withdrawn source must stop before any model is called."""
    from iwiki.agentlib.provider import FakeModelProvider, fake_run_config, text_turn

    seeded.append_manifest({"path": "raw/docs/karpathy-llm-wiki.md", "status": "withdrawn"})
    provider = FakeModelProvider({"hy4": [text_turn("不应被调用")]})
    pipeline = IngestPipeline(
        config, repo=seeded, db=db, run_config=fake_run_config(provider)
    )
    outcome = await pipeline.run(
        "raw/docs/karpathy-llm-wiki.md", approval=AutoApproveGate()
    )
    assert outcome.status == "skipped"
    assert any("--force" in note for note in outcome.notes)
    assert provider.total_calls == 0, "a withdrawn source must not reach any model"
