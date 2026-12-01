"""WikiRepo: page CRUD, provenance verification, and git as the rollback story."""

from __future__ import annotations

import pytest

from helpers import write_page, write_raw
from iwiki.config import IwikiConfig
from iwiki.markdown import PatchError
from iwiki.paths import PathViolation
from iwiki.repo import WikiRepo
from iwiki.scaffold import init_knowledge_base


def test_init_is_idempotent(tmp_path) -> None:
    """Re-running init must never clobber a human's edits to their own rulebook."""
    first = init_knowledge_base(tmp_path / "kb")
    custom = first.root / "schema" / "taxonomy.md"
    custom.write_text("# my own rules\n", encoding="utf-8")

    second = init_knowledge_base(tmp_path / "kb")
    assert custom.read_text(encoding="utf-8") == "# my own rules\n"
    assert "schema/taxonomy.md" not in second.created


def test_init_overwrite_schema_restores_defaults(tmp_path) -> None:
    result = init_knowledge_base(tmp_path / "kb")
    (result.root / "schema" / "taxonomy.md").write_text("gone", encoding="utf-8")
    init_knowledge_base(tmp_path / "kb", overwrite_schema=True)
    assert "粒度规则" in (result.root / "schema" / "taxonomy.md").read_text(encoding="utf-8")


def test_init_creates_commit_and_clean_tree(kb_root) -> None:
    repo = WikiRepo(IwikiConfig.load(kb_root))
    assert repo.has_commits()
    assert not repo.is_dirty(), "a fresh init must leave no untracked files"


def test_derived_dir_is_gitignored(kb_root) -> None:
    """Derived state must never enter history, or 'disposable' becomes a lie."""
    repo = WikiRepo(IwikiConfig.load(kb_root))
    (kb_root / ".iwiki").mkdir(exist_ok=True)
    (kb_root / ".iwiki" / "derived.db").write_text("x", encoding="utf-8")
    assert not repo.is_dirty()


# --------------------------------------------------------------------------- #
# Page reads / writes
# --------------------------------------------------------------------------- #


def test_write_then_read_page(repo: WikiRepo) -> None:
    raw = write_raw(repo, "docs/a.md", "line1\nline2\nline3\n")
    page = write_page(
        repo, "concept/x", title="X", body="定义。\n", sources=[f"{raw}#L1-L2"]
    )
    assert page.path.relative_to(repo.layout.wiki).as_posix() == "concepts/x.md"

    loaded = repo.read_page("concept/x")
    assert loaded.title == "X"
    assert loaded.type == "concept"
    assert loaded.frontmatter.sources == [f"{raw}#L1-L2"]


def test_read_missing_page_raises(repo: WikiRepo) -> None:
    with pytest.raises(FileNotFoundError):
        repo.read_page("concept/nope")
    assert repo.try_read_page("concept/nope") is None


def test_page_path_rejects_traversal_slug(repo: WikiRepo) -> None:
    """A slug is the only thing a model supplies here, so it must not be a path."""
    for bad in ["../../etc/passwd", "concept/../../../x", "/etc/passwd"]:
        assert not repo.page_exists(bad)


def test_write_page_sets_identity_fields(repo: WikiRepo) -> None:
    raw = write_raw(repo, "docs/a.md", "x\n")
    page = repo.write_page("entity/y", {"title": "Y", "sources": [raw]}, "正文。\n")
    assert page.frontmatter.slug == "entity/y"
    assert page.frontmatter.type == "entity"
    assert page.frontmatter.schema_version == 1
    assert page.frontmatter.updated is not None


def test_patch_page_preserves_untouched_content(repo: WikiRepo) -> None:
    """The anti-silent-data-loss guarantee, at the repo level."""
    raw = write_raw(repo, "docs/a.md", "x\n")
    body = "开头保留。\n\n## 甲\n\n要改。\n\n## 乙\n\n也保留。\n"
    write_page(repo, "concept/x", title="X", body=body, sources=[raw])

    patched = repo.patch_page("concept/x", "要改。", "改好了。")
    assert "改好了。" in patched.body
    assert "开头保留。" in patched.body
    assert "也保留。" in patched.body
    assert "## 乙" in patched.body


def test_patch_page_refuses_ambiguous_old(repo: WikiRepo) -> None:
    raw = write_raw(repo, "docs/a.md", "x\n")
    write_page(repo, "concept/x", title="X", body="同\n同\n", sources=[raw])
    with pytest.raises(PatchError, match="ambiguous"):
        repo.patch_page("concept/x", "同", "改")


def test_rename_page_updates_slug(seeded: WikiRepo) -> None:
    renamed = seeded.rename_page("concept/three-layer-ownership", "concept/ownership-layers")
    assert renamed.frontmatter.slug == "concept/ownership-layers"
    assert not seeded.page_exists("concept/three-layer-ownership")


def test_list_slugs_covers_all_types(seeded: WikiRepo) -> None:
    slugs = set(seeded.list_slugs())
    assert "concept/knowledge-compilation" in slugs
    assert "entity/andrej-karpathy" in slugs
    assert "source/karpathy-llm-wiki" in slugs
    assert len(slugs) == 6


# --------------------------------------------------------------------------- #
# Raw layer: read-only, mechanically verified
# --------------------------------------------------------------------------- #


def test_repo_exposes_no_raw_writer() -> None:
    """raw/ is human-owned. The absence of a writer is the guarantee.

    Stronger than a permission check: there is no code path through this class
    that can modify a source document, so provenance cannot be rewritten even
    by a bug.
    """
    writers = [
        name
        for name in dir(WikiRepo)
        if any(verb in name for verb in ("write", "patch", "delete", "set_", "append"))
    ]
    assert not [name for name in writers if "raw" in name]
    assert not [name for name in writers if "schema" in name]


def test_read_raw_line_range(repo: WikiRepo) -> None:
    write_raw(repo, "docs/a.md", "l1\nl2\nl3\nl4\nl5\n")
    assert repo.read_raw("raw/docs/a.md", 2, 4) == "l2\nl3\nl4"
    assert repo.read_raw("docs/a.md", 2, 4) == "l2\nl3\nl4"


def test_read_raw_rejects_escape(repo: WikiRepo) -> None:
    (repo.root / "outside.md").write_text("secret", encoding="utf-8")
    with pytest.raises(PathViolation):
        repo.read_raw("../outside.md")


@pytest.mark.parametrize(
    "anchor,expected",
    [
        ("L1", True),
        ("L1-L3", True),
        ("L3", True),
        ("L4", False),  # file has 3 lines
        ("L1-L99", False),
        ("L0", False),
        ("Lxyz", False),
        (None, True),
    ],
)
def test_anchor_resolves_is_mechanical(repo: WikiRepo, anchor, expected) -> None:
    """A model can invent a citation; it cannot make the lines exist."""
    write_raw(repo, "docs/a.md", "l1\nl2\nl3\n")
    assert repo.anchor_resolves("raw/docs/a.md", anchor) is expected


def test_anchor_resolves_false_for_missing_file(repo: WikiRepo) -> None:
    assert repo.anchor_resolves("raw/docs/ghost.md", "L1") is False
    assert repo.anchor_resolves("../../etc/passwd", None) is False


# --------------------------------------------------------------------------- #
# Inbox, log, manifest
# --------------------------------------------------------------------------- #


def test_write_inbox_sanitizes_name(repo: WikiRepo) -> None:
    path = repo.write_inbox("../../escape", "content")
    assert path.parent == repo.layout.inbox
    assert path.name.endswith(".md")
    assert ".." not in path.name


def test_append_log_is_append_only(repo: WikiRepo) -> None:
    repo.append_log("## [2026-11-30] ingest | A\n- pages: 3")
    repo.append_log("## [2026-11-30] ingest | B\n- pages: 5")
    text = repo.read_log()
    assert text.index("ingest | A") < text.index("ingest | B")
    assert "pages: 3" in text and "pages: 5" in text


def test_manifest_later_lines_win(repo: WikiRepo) -> None:
    repo.append_manifest({"path": "raw/docs/a.md", "status": "pending", "sha256": "aa"})
    repo.append_manifest({"path": "raw/docs/a.md", "status": "ingested", "sha256": "aa"})
    repo.append_manifest({"path": "raw/docs/b.md", "status": "pending"})
    entries = repo.read_manifest()
    assert entries["raw/docs/a.md"]["status"] == "ingested"
    assert len(entries) == 2


def test_manifest_tolerates_corrupt_line(repo: WikiRepo) -> None:
    repo.layout.manifest.write_text(
        '{"path":"raw/a.md","status":"ok"}\nnot json\n\n', encoding="utf-8"
    )
    assert set(repo.read_manifest()) == {"raw/a.md"}


# --------------------------------------------------------------------------- #
# Git: the rollback story
# --------------------------------------------------------------------------- #


def test_commit_returns_none_when_nothing_changed(seeded: WikiRepo) -> None:
    assert seeded.commit("no-op") is None


def test_revert_undoes_an_agent_write(seeded: WikiRepo) -> None:
    """'The agent wrote something wrong' must be a one-command recovery."""
    raw = write_raw(seeded, "docs/a.md", "x\n")
    seeded.commit("test: add raw")
    write_page(seeded, "concept/bad", title="Bad", body="污染内容。\n", sources=[raw])
    bad_sha = seeded.commit("agent: write concept/bad")
    assert bad_sha is not None
    assert seeded.page_exists("concept/bad")

    seeded.revert(bad_sha)
    assert not seeded.page_exists("concept/bad")
    assert seeded.page_exists("concept/knowledge-compilation"), "revert must be surgical"


def test_ingest_branch_merges_back(seeded: WikiRepo) -> None:
    """One ingest = one branch = one reviewable 'knowledge PR' (design §5.1)."""
    raw = write_raw(seeded, "docs/new.md", "新内容\n")
    seeded.commit("test: add raw")
    base = seeded.current_branch()

    seeded.create_branch("ingest/new-source")
    write_page(seeded, "concept/new", title="New", body="新概念。\n", sources=[raw])
    seeded.commit("ingest: new-source")

    changed = seeded.diff_between(base, "ingest/new-source", name_only=True)
    assert "wiki/concepts/new.md" in changed

    seeded.merge("ingest/new-source", into=base)
    assert seeded.current_branch() == base
    assert seeded.page_exists("concept/new")


def test_file_history_tracks_page_changes(seeded: WikiRepo) -> None:
    seeded.patch_page("concept/knowledge-compilation", "知识不沉淀", "知识无法累积")
    seeded.commit("agent: refine wording")
    history = seeded.file_history("wiki/concepts/knowledge-compilation.md")
    assert len(history) >= 2
    assert history[0]["subject"] == "agent: refine wording"


def test_blame_attributes_a_claim_to_a_commit(seeded: WikiRepo) -> None:
    """'Which ingest wrote this sentence, from which source?' (design §5.1)."""
    info = seeded.blame_line("wiki/concepts/knowledge-compilation.md", 2)
    assert info is not None
    assert info["subject"] == "test: seed pages"
