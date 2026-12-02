"""Credentials in the system keychain, the sync folder reader, and the new commands.

The keychain is swapped for an in-memory store by a fixture in conftest.py, so
these tests never touch a real keychain.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from iwiki.cli import app
from iwiki.credentials import (
    CredentialError,
    delete_secret,
    get_secret,
    keychain_status,
    set_secret,
)
from iwiki.sync import is_partial_download, sync_directories

runner = CliRunner()


# --------------------------------------------------------------------------- #
# Credentials
# --------------------------------------------------------------------------- #


def test_keychain_value_wins_over_environment(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "from-env")
    set_secret("OPENAI_API_KEY", "from-keychain")
    assert get_secret("OPENAI_API_KEY") == "from-keychain"


def test_environment_is_a_fallback(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "from-env")
    assert get_secret("OPENAI_API_KEY") == "from-env"


def test_missing_everywhere_returns_none(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert get_secret("OPENAI_API_KEY") is None


def test_unknown_names_are_refused() -> None:
    """A typo must not create an entry that no code will ever read."""
    with pytest.raises(CredentialError, match="unknown credential"):
        set_secret("OPENAI_ENDPOINTT", "x")


def test_empty_values_are_refused() -> None:
    with pytest.raises(CredentialError, match="empty"):
        set_secret("OPENAI_API_KEY", "   ")


def test_delete_reports_whether_it_existed(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    set_secret("OPENAI_API_KEY", "k")
    assert delete_secret("OPENAI_API_KEY") is True
    assert delete_secret("OPENAI_API_KEY") is False


def test_status_names_the_source_without_the_value(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    set_secret("OPENAI_API_KEY", "the-secret-value")
    status = keychain_status()
    assert status["OPENAI_API_KEY"] == "keychain"
    assert "the-secret-value" not in str(status)


def test_config_reads_the_keychain(config, monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    set_secret("OPENAI_API_KEY", "via-keychain")
    assert config.api_key == "via-keychain"


def test_secrets_never_appear_in_the_config_file(config, monkeypatch) -> None:
    """The project config is committed to git; a secret there would leak."""
    set_secret("OPENAI_API_KEY", "must-not-leak")
    text = (config.root / "iwiki.toml").read_text(encoding="utf-8")
    assert "must-not-leak" not in text


# --------------------------------------------------------------------------- #
# CLI: auth
# --------------------------------------------------------------------------- #


def test_auth_set_reads_the_value_from_stdin_not_argv() -> None:
    """A value passed on the command line lands in shell history."""
    result = runner.invoke(app, ["auth", "set", "OPENAI_API_KEY"], input="typed-secret\n")
    assert result.exit_code == 0, result.output
    assert get_secret("OPENAI_API_KEY") == "typed-secret"


def test_auth_status_lists_each_known_secret() -> None:
    result = runner.invoke(app, ["auth", "status"])
    assert result.exit_code == 0
    assert "OPENAI_API_KEY" in result.output
    assert "OPENAI_BASE_URL" in result.output


def test_auth_delete_removes_the_entry() -> None:
    set_secret("OPENAI_BASE_URL", "https://example.invalid/v1")
    result = runner.invoke(app, ["auth", "delete", "OPENAI_BASE_URL"])
    assert result.exit_code == 0
    assert "已删除" in result.output


# --------------------------------------------------------------------------- #
# Sync folders
# --------------------------------------------------------------------------- #


@pytest.fixture
def cloud(tmp_path: Path) -> Path:
    """A folder standing in for one a cloud-drive client keeps in sync."""
    folder = tmp_path / "微盘同步"
    folder.mkdir()
    (folder / "论文笔记.md").write_text("# 论文笔记\n\n第一段内容。\n", encoding="utf-8")
    (folder / "会议纪要.txt").write_text("周会记录\n决定推进方案。\n", encoding="utf-8")
    return folder


def test_partial_downloads_are_recognised() -> None:
    assert is_partial_download(Path("报告.docx.part"))
    assert is_partial_download(Path("~$合同.docx"))
    assert is_partial_download(Path(".DS_Store"))
    assert not is_partial_download(Path("报告.docx"))


def test_sync_ingests_new_files_into_raw(config, cloud) -> None:
    report = sync_directories(config, [str(cloud)])
    assert report.scanned == 2
    assert len(report.new) == 2
    assert all(path.startswith("raw/") for path in report.new)
    assert (config.root / report.new[0]).is_file()


def test_sync_never_writes_into_the_sync_folder(config, cloud) -> None:
    before = sorted(p.name for p in cloud.iterdir())
    sync_directories(config, [str(cloud)])
    assert sorted(p.name for p in cloud.iterdir()) == before


def test_second_sync_is_a_no_op(config, cloud) -> None:
    sync_directories(config, [str(cloud)])
    second = sync_directories(config, [str(cloud)])
    assert second.new == [] and second.changed == []
    assert second.unchanged == 2


def test_edited_file_is_reported_as_changed(config, cloud) -> None:
    sync_directories(config, [str(cloud)])
    (cloud / "论文笔记.md").write_text("# 论文笔记\n\n改过的内容。\n", encoding="utf-8")
    report = sync_directories(config, [str(cloud)])
    assert len(report.changed) == 1
    assert report.new == []


def test_partial_download_is_not_ingested(config, cloud) -> None:
    (cloud / "下载中.pdf.part").write_bytes(b"truncated")
    report = sync_directories(config, [str(cloud)])
    assert report.skipped_partial == 1
    assert not any("下载中" in path for path in report.new)


def test_dry_run_writes_nothing(config, cloud) -> None:
    report = sync_directories(config, [str(cloud)], dry_run=True)
    assert len(report.new) == 2
    assert not list((config.root / "raw" / "docs").glob("*.md")), "dry run must not write"


def test_missing_folder_is_reported_not_fatal(config, tmp_path) -> None:
    report = sync_directories(config, [str(tmp_path / "不存在")])
    assert report.missing_dirs
    assert report.scanned == 0


def test_sync_command_needs_a_folder_configured(config, monkeypatch) -> None:
    monkeypatch.setenv("IWIKI_ROOT", str(config.root))
    result = runner.invoke(app, ["sync"])
    assert result.exit_code != 0
    assert "sync_dirs" in result.output or "同步目录" in result.output


def test_sync_command_with_explicit_folder(config, cloud, monkeypatch) -> None:
    monkeypatch.setenv("IWIKI_ROOT", str(config.root))
    result = runner.invoke(app, ["sync", "--folder", str(cloud)])
    assert result.exit_code == 0, result.output
    assert "新增 2" in result.output


def test_distinct_chinese_names_do_not_overwrite_each_other(config, tmp_path) -> None:
    """Regression: every Chinese name folded to 'source' and overwrote the last.

    Observed as two documents ending up in one raw file, with the first silently
    lost. Both must survive as separate sources.
    """
    folder = tmp_path / "笔记"
    folder.mkdir()
    (folder / "会议.md").write_text("# 会议\n\n第一份内容。\n", encoding="utf-8")
    (folder / "复盘.md").write_text("# 复盘\n\n第二份内容。\n", encoding="utf-8")

    report = sync_directories(config, [str(folder)])
    assert len(set(report.new)) == 2, report.new
    texts = [(config.root / path).read_text(encoding="utf-8") for path in report.new]
    assert any("第一份内容" in text for text in texts)
    assert any("第二份内容" in text for text in texts)


def test_manual_ingest_of_chinese_names_does_not_collide(config, tmp_path) -> None:
    """The same defect in the manual path: two Chinese names must not share a slot."""
    from iwiki.normalize import normalize_source

    first = tmp_path / "甲.md"
    second = tmp_path / "乙.md"
    first.write_text("# 甲\n\n甲的内容。\n", encoding="utf-8")
    second.write_text("# 乙\n\n乙的内容。\n", encoding="utf-8")

    a = normalize_source(first, config)
    b = normalize_source(second, config)
    assert a.record.path != b.record.path


def test_cli_delete_reports_the_canonical_name() -> None:
    """Deleting via a short form must name the entry actually touched."""
    set_secret("OPENAI_BASE_URL", "https://gw.example.invalid/v1")
    result = runner.invoke(app, ["auth", "delete", "BASE_URL"])
    assert result.exit_code == 0
    assert "已删除 OPENAI_BASE_URL" in result.output


def test_auth_delete_of_absent_entry_is_not_an_error() -> None:
    """Deleting something already gone is a no-op, not a failure, as in Unix tools."""
    result = runner.invoke(app, ["auth", "delete", "OPENAI_API_KEY"])
    assert result.exit_code == 0
    assert "未在钥匙串中" in result.output


# --------------------------------------------------------------------------- #
# Base URL: aliases and value checks
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("typed", ["BASE_URL", "base_url", "BASE-URL", "OPENAI_BASEURL"])
def test_base_url_aliases_map_to_the_canonical_name(typed: str) -> None:
    from iwiki.credentials import canonical_name

    assert canonical_name(typed) == "OPENAI_BASE_URL"


@pytest.mark.parametrize("typed", ["APIKEY", "API_KEY", "openai_apikey"])
def test_api_key_aliases_map_to_the_canonical_name(typed: str) -> None:
    from iwiki.credentials import canonical_name

    assert canonical_name(typed) == "OPENAI_API_KEY"


def test_unlisted_spellings_are_still_refused() -> None:
    """Aliases are an explicit table. Anything not in it is not guessed at."""
    from iwiki.credentials import canonical_name

    with pytest.raises(CredentialError, match="unknown credential"):
        canonical_name("ENDPOINT")


@pytest.mark.parametrize(
    "bad",
    ["api.openai.com/v1", "ftp://example.invalid/v1", "https://", "not a url"],
)
def test_base_url_must_be_a_full_http_url(bad: str) -> None:
    from iwiki.credentials import validate_value

    with pytest.raises(CredentialError):
        validate_value("OPENAI_BASE_URL", bad)


def test_base_url_trailing_slash_is_normalised() -> None:
    from iwiki.credentials import validate_value

    assert validate_value("OPENAI_BASE_URL", "https://gw.example.invalid/v1/") == (
        "https://gw.example.invalid/v1"
    )


def test_api_key_with_internal_space_is_refused() -> None:
    """A key pasted with a stray space or newline fails later as a 401; catch it now."""
    from iwiki.credentials import validate_value

    with pytest.raises(CredentialError, match="spaces or line breaks"):
        validate_value("OPENAI_API_KEY", "sk-abc def")


def test_api_key_is_not_forced_to_a_prefix() -> None:
    """Compatible gateways use many key formats; a prefix test would reject valid ones."""
    from iwiki.credentials import validate_value

    assert validate_value("OPENAI_API_KEY", "gw_live_0123456789") == "gw_live_0123456789"


def test_set_stores_the_cleaned_base_url(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    set_secret("BASE_URL", "  https://gw.example.invalid/v1/  ")
    assert get_secret("OPENAI_BASE_URL") == "https://gw.example.invalid/v1"


def test_cli_set_accepts_the_short_form() -> None:
    result = runner.invoke(
        app, ["auth", "set", "BASE_URL", "--value", "https://gw.example.invalid/v1"]
    )
    assert result.exit_code == 0, result.output
    assert "OPENAI_BASE_URL" in result.output


def test_cli_set_rejects_a_bare_host_with_a_clear_reason() -> None:
    result = runner.invoke(app, ["auth", "set", "BASE_URL", "--value", "api.openai.com/v1"])
    assert result.exit_code == 1
    assert "https://" in result.output
    assert get_secret("OPENAI_BASE_URL") != "api.openai.com/v1"
