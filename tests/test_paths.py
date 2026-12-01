"""Path confinement. These are the tests that stand between a model's
imagination and the rest of the filesystem, so they are deliberately mean."""

from __future__ import annotations

from pathlib import Path

import pytest

from iwiki.paths import PathViolation, is_within, relative_to_root, resolve_within


@pytest.fixture
def root(tmp_path: Path) -> Path:
    base = tmp_path / "kb" / "wiki"
    base.mkdir(parents=True)
    (base / "concepts").mkdir()
    (base / "concepts" / "x.md").write_text("ok", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("private", encoding="utf-8")
    return base


def test_accepts_relative_path_inside_root(root: Path) -> None:
    assert resolve_within(root, "concepts/x.md") == root / "concepts" / "x.md"


def test_accepts_path_that_does_not_exist_yet(root: Path) -> None:
    """Writers need to validate a destination before creating it."""
    resolved = resolve_within(root, "concepts/brand-new.md")
    assert resolved == root / "concepts" / "brand-new.md"
    assert not resolved.exists()


@pytest.mark.parametrize(
    "candidate",
    [
        "../secret.txt",
        "../../secret.txt",
        "concepts/../../secret.txt",
        "./../secret.txt",
        "concepts/../../../etc/passwd",
    ],
)
def test_rejects_dot_dot_traversal(root: Path, candidate: str) -> None:
    with pytest.raises(PathViolation, match=r"\.\."):
        resolve_within(root, candidate)


def test_rejects_absolute_path_outside_root(root: Path) -> None:
    with pytest.raises(PathViolation, match="escapes"):
        resolve_within(root, "/etc/passwd")


def test_rejects_symlink_escaping_root(root: Path) -> None:
    """A symlink planted *inside* the repo must not become a way out.

    This is the case a naive ``startswith`` check on the unresolved string
    would wave through, which is why resolution happens before comparison.
    """
    link = root / "escape"
    link.symlink_to(root.parent.parent / "secret.txt")
    with pytest.raises(PathViolation, match="escapes"):
        resolve_within(root, "escape")


def test_rejects_symlinked_directory_escaping_root(root: Path) -> None:
    outside = root.parent.parent / "outside"
    outside.mkdir()
    (outside / "planted.md").write_text("x", encoding="utf-8")
    (root / "linkdir").symlink_to(outside)
    with pytest.raises(PathViolation, match="escapes"):
        resolve_within(root, "linkdir/planted.md")


@pytest.mark.parametrize("candidate", ["", "   ", "\t"])
def test_rejects_empty(root: Path, candidate: str) -> None:
    with pytest.raises(PathViolation, match="empty"):
        resolve_within(root, candidate)


@pytest.mark.parametrize(
    "candidate",
    ["concepts/x\x00.md", "concepts/\nx.md", "a\rb.md"],
)
def test_rejects_control_characters(root: Path, candidate: str) -> None:
    """NUL truncation and newline injection into log lines."""
    with pytest.raises(PathViolation, match="forbidden"):
        resolve_within(root, candidate)


def test_must_exist_enforced(root: Path) -> None:
    with pytest.raises(PathViolation, match="does not exist"):
        resolve_within(root, "concepts/missing.md", must_exist=True)


def test_allow_dir_false_rejects_directory(root: Path) -> None:
    with pytest.raises(PathViolation, match="directory"):
        resolve_within(root, "concepts", allow_dir=False)


def test_rejects_nonexistent_root(tmp_path: Path) -> None:
    with pytest.raises(PathViolation, match="not an existing directory"):
        resolve_within(tmp_path / "nope", "x.md")


def test_is_within_excludes_siblings(tmp_path: Path) -> None:
    a = tmp_path / "a"
    b = tmp_path / "ab"
    a.mkdir()
    b.mkdir()
    # Guards against prefix-string confusion: /x/a must not contain /x/ab.
    assert not is_within(a, b / "f.md")
    assert is_within(a, a / "f.md")
    assert is_within(a, a)


def test_relative_to_root_is_posix(root: Path) -> None:
    assert relative_to_root(root, root / "concepts" / "x.md") == "concepts/x.md"


def test_relative_to_root_rejects_outsider(root: Path, tmp_path: Path) -> None:
    with pytest.raises(PathViolation):
        relative_to_root(root, tmp_path / "secret.txt")
