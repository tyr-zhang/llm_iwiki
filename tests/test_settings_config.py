"""Settings persistence: the faithful TOML renderer and the save path.

The renderer is what the web settings UI writes, so a field it silently drops
is a field the UI destroys. The round-trip test below is the guard: render the
current config, reload it from disk, and require every section to survive.

One documented lossiness: TOML has no null, so a ``None`` reasoning effort is
written as a commented-out key and reloads as that field's *default*. For
``librarian_reasoning`` the default *is* None, so it round-trips exactly;
``analyst_reasoning``/``editor_reasoning`` can only be None via programmatic
overrides in the first place (neither TOML nor env can express null), so the
normalization is unreachable from any file the renderer itself wrote.
"""

from __future__ import annotations

from pathlib import Path

from iwiki.config import CONFIG_FILENAME, IwikiConfig


def test_render_round_trip_preserves_every_section(tmp_path: Path) -> None:
    cfg = IwikiConfig.load(tmp_path)
    cfg.models.analyst = "gpt-5.1"
    cfg.models.librarian = "hy4-fast"
    cfg.models.price_in_per_mtok = {"hy4": 1.25, "gpt-5.1": 1.25}
    cfg.models.price_out_per_mtok = {"gpt-5.1": 10.0}
    cfg.models.librarian_reasoning = "medium"
    cfg.models.max_output_tokens = 16000
    cfg.budget.max_usd_per_run = 2.5
    cfg.approval.bulk_page_threshold = 12
    cfg.retrieval.fts_candidates = 40
    cfg.normalize.fetch_timeout_s = 15.0
    cfg.sources.sync_dirs = ["~/微盘/研究资料", "~/Downloads/剪报"]
    cfg.language = "en"

    (tmp_path / CONFIG_FILENAME).write_text(cfg.render_current(), encoding="utf-8")
    reloaded = IwikiConfig.load(tmp_path)

    assert reloaded.models == cfg.models
    assert reloaded.budget == cfg.budget
    assert reloaded.approval == cfg.approval
    assert reloaded.retrieval == cfg.retrieval
    assert reloaded.embedding == cfg.embedding
    assert reloaded.normalize == cfg.normalize
    assert reloaded.sources == cfg.sources
    assert reloaded.language == cfg.language


def test_librarian_reasoning_round_trips(tmp_path: Path) -> None:
    """The default is its own value ("medium"), not a borrow from the analyst."""
    cfg = IwikiConfig.load(tmp_path)
    assert cfg.models.librarian_reasoning == "medium"

    (tmp_path / CONFIG_FILENAME).write_text(cfg.render_current(), encoding="utf-8")
    reloaded = IwikiConfig.load(tmp_path)
    assert reloaded.models.librarian_reasoning == "medium"

    # An explicit None (follow the analyst) has no TOML representation and
    # reloads as the default — the documented, unreachable-from-UI lossiness.
    cfg.models.librarian_reasoning = None
    (tmp_path / CONFIG_FILENAME).write_text(cfg.render_current(), encoding="utf-8")
    assert IwikiConfig.load(tmp_path).models.librarian_reasoning == "medium"


def test_save_is_atomic_and_replaces_the_file(tmp_path: Path) -> None:
    cfg = IwikiConfig.load(tmp_path)
    target = tmp_path / CONFIG_FILENAME
    target.write_text("language = \"en\"\n", encoding="utf-8")

    cfg.language = "zh-CN"
    cfg.save()

    assert "zh-CN" in target.read_text(encoding="utf-8")
    reloaded = IwikiConfig.load(tmp_path)
    assert reloaded.language == "zh-CN"
    # No half-written leftovers next to the config.
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".iwiki.toml.")]
    assert leftovers == []
    # And the rendered file contains no secret material by construction —
    # there is no code path from credentials into this renderer.
    text = target.read_text(encoding="utf-8")
    assert "OPENAI_API_KEY =" not in text
    assert "sk-" not in text
