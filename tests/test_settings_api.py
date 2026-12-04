"""The settings endpoints: what the settings page reads and writes.

Contract under test:

* PUT applies to the live config (next run picks it up), persists to
  ``iwiki.toml``, and reloads to the same values.
* Unknown keys are 422s, not silently ignored settings.
* Credential values go to the keychain and never appear in any response.
* ``models.api``/credential changes re-configure the client only when no run
  is active — otherwise the response says a restart is required.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from iwiki.agentlib.provider import FakeModelProvider, fake_run_config, text_turn
from iwiki.web.app import create_app


@pytest.fixture
async def http(config, seeded, db):
    app = create_app(
        config, run_config=fake_run_config(FakeModelProvider({"hy4": [text_turn("…")]})), cors=False
    )
    app.state.repo = seeded
    app.state.db = db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_settings_get_returns_sources_not_values(http: AsyncClient) -> None:
    payload = (await http.get("/api/settings")).json()
    assert payload["models"]["analyst"] == "hy4"
    assert payload["models"]["price_in_per_mtok"] == {}
    assert payload["language"] == "zh-CN"
    # Credentials are reported by *source*, never by value.
    assert set(payload["credentials"]) == {"OPENAI_API_KEY", "OPENAI_BASE_URL"}
    assert payload["credentials"]["OPENAI_API_KEY"] in {"keychain", "environment", "missing"}


async def test_settings_put_applies_live_and_persists(http: AsyncClient, config) -> None:
    response = await http.put(
        "/api/settings",
        json={
            "models": {
                "analyst": "gpt-5.1",
                "librarian_reasoning": "medium",
                "price_in_per_mtok": {"gpt-5.1": 1.25},
                "price_out_per_mtok": {"gpt-5.1": 10.0},
            },
            "retrieval": {"max_pages_per_query": 8, "answer_style": "thorough"},
            "language": "en",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["saved"] is True
    assert payload["applied"]["models"] == [
        "analyst", "librarian_reasoning", "price_in_per_mtok", "price_out_per_mtok",
    ]

    # Live object mutated: the next run picks this up without a restart.
    assert config.models.analyst == "gpt-5.1"
    assert config.models.librarian_reasoning == "medium"
    assert config.retrieval.max_pages_per_query == 8
    assert config.retrieval.answer_style == "thorough"
    assert config.language == "en"

    # Persisted and faithful.
    on_disk = (config.root / "iwiki.toml").read_text(encoding="utf-8")
    assert 'analyst   = "gpt-5.1"' in on_disk
    assert "OPENAI_API_KEY" not in on_disk
    assert "sk-" not in on_disk

    # And GET reflects it.
    after = (await http.get("/api/settings")).json()
    assert after["models"]["analyst"] == "gpt-5.1"
    assert after["models"]["price_in_per_mtok"] == {"gpt-5.1": 1.25}


async def test_settings_put_replaces_prices_wholesale(http: AsyncClient, config) -> None:
    await http.put(
        "/api/settings",
        json={"models": {"price_in_per_mtok": {"a": 1.0, "b": 2.0}}},
    )
    await http.put("/api/settings", json={"models": {"price_in_per_mtok": {"c": 3.0}}})
    assert config.models.price_in_per_mtok == {"c": 3.0}


@pytest.mark.parametrize(
    "body",
    [
        {"models": {"analyst": "x", "typo": 1}},
        {"retrieval": {"max_pages": 5}},
        {"models": {"analyst": "x", "api": "gopher"}},
        {"unexpected": True},
    ],
)
async def test_settings_put_rejects_unknown_or_invalid_keys(
    http: AsyncClient, body: dict
) -> None:
    response = await http.put("/api/settings", json=body)
    assert response.status_code == 422


async def test_credential_round_trip_never_echoes_values(http: AsyncClient) -> None:
    set_response = await http.post(
        "/api/settings/credentials",
        json={"name": "OPENAI_API_KEY", "value": "sk-test-do-not-echo"},
    )
    assert set_response.status_code == 200
    payload = set_response.json()
    assert payload["credentials"]["OPENAI_API_KEY"] == "keychain"
    assert "sk-test" not in set_response.text

    delete_response = await http.delete("/api/settings/credentials/OPENAI_API_KEY")
    assert delete_response.status_code == 200
    assert delete_response.json()["deleted"] is True

    status = (await http.get("/api/settings")).json()["credentials"]
    assert status["OPENAI_API_KEY"] != "keychain"


async def test_credential_rejects_bad_names_and_shapes(http: AsyncClient) -> None:
    unknown = await http.post(
        "/api/settings/credentials", json={"name": "AWS_SECRET", "value": "x"}
    )
    assert unknown.status_code == 400

    bad_url = await http.post(
        "/api/settings/credentials",
        json={"name": "OPENAI_BASE_URL", "value": "not a url"},
    )
    assert bad_url.status_code == 400


async def test_api_change_requires_restart_when_a_run_is_active(
    http: AsyncClient, config
) -> None:
    registry = http._transport.app.state.registry  # type: ignore[attr-defined]
    state = registry.create("fake-running", "ingest")  # status defaults to "running"

    response = await http.put("/api/settings", json={"models": {"api": "responses"}})
    payload = response.json()
    assert payload["restart_required"] is True
    assert payload["reconfigured"] is False

    # Once the run finishes, the same change applies without a restart.
    state.finish(status="completed")
    response = await http.put("/api/settings", json={"models": {"api": "chat_completions"}})
    payload = response.json()
    assert payload["restart_required"] is False


async def test_no_secrets_in_any_settings_response(http: AsyncClient) -> None:
    await http.post(
        "/api/settings/credentials", json={"name": "OPENAI_API_KEY", "value": "sk-canary"}
    )
    for url in ("/api/settings", "/api/config", "/api/cost"):
        response = await http.get(url)
        assert "sk-canary" not in response.text, url
