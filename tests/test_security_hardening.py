"""Security hardening for the web surface and the bundled frontend."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from typer.testing import CliRunner

from iwiki.web.app import create_app


@pytest.fixture
async def guarded(config, seeded, db):
    db.rebuild(seeded)
    app = create_app(config, cors=False, token="s3cret-token")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
        yield http


async def test_api_rejects_missing_token(guarded) -> None:
    assert (await guarded.get("/api/pages")).status_code == 401


async def test_api_rejects_wrong_token(guarded) -> None:
    response = await guarded.get("/api/pages", headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401


async def test_api_accepts_correct_token(guarded) -> None:
    response = await guarded.get("/api/pages", headers={"Authorization": "Bearer s3cret-token"})
    assert response.status_code == 200


async def test_raw_source_is_guarded_too(guarded) -> None:
    """Raw source text is the most sensitive content; it must not bypass the guard."""
    response = await guarded.get("/api/raw/raw/docs/karpathy-llm-wiki.md")
    assert response.status_code == 401


def test_serve_refuses_non_loopback_without_a_token(config, monkeypatch) -> None:
    from iwiki.cli import app

    monkeypatch.setenv("IWIKI_ROOT", str(config.root))
    monkeypatch.delenv("IWIKI_TOKEN", raising=False)
    result = CliRunner().invoke(app, ["serve", "--host", "0.0.0.0"])
    assert result.exit_code != 0
    assert "--token" in result.output


def test_bundled_frontend_makes_no_external_requests() -> None:
    """Private material must not leak to a third-party CDN via asset loading."""
    static = Path(__file__).resolve().parents[1] / "src" / "iwiki" / "web" / "static"
    if not static.is_dir():
        pytest.skip("frontend not built")
    offenders = [
        path.name
        for path in static.rglob("*")
        if path.is_file() and path.suffix in {".js", ".css", ".html"}
        and "https://cdn." in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == []
