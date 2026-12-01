"""Path confinement — the security floor under every tool (design §4.5, §6.4).

Every path an agent supplies passes through :func:`resolve_within`. The rule is
simple and absolute: a resolved path that is not inside the declared root is a
hard error, never a silently-clamped fallback. Symlinks are resolved *before*
the prefix comparison, so a symlink planted inside the repo that points outside
it is rejected rather than followed.

Two layers in the knowledge base are never writable by any agent:
``raw/`` (human-owned, the provenance root of trust) and ``schema/`` (the
agent's own rulebook). Only humans change those.
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    "PathViolation",
    "is_within",
    "relative_to_root",
    "resolve_within",
]

# Characters that have no business in a repo-relative path and are classic
# smuggling vectors (NUL truncation, newline injection into log lines).
_FORBIDDEN_CHARS = frozenset({"\x00", "\n", "\r"})


class PathViolation(ValueError):
    """A supplied path escaped its allowed root, or was malformed.

    Raised rather than returning a sanitized path on purpose: a tool call that
    tried to leave its sandbox is a signal worth surfacing, not smoothing over.
    """


def _resolved_root(root: Path) -> Path:
    resolved = Path(root).expanduser().resolve()
    if not resolved.is_dir():
        raise PathViolation(f"root is not an existing directory: {root}")
    return resolved


def resolve_within(
    root: Path,
    candidate: str | Path,
    *,
    must_exist: bool = False,
    allow_dir: bool = True,
) -> Path:
    """Resolve *candidate* inside *root*, or raise :class:`PathViolation`.

    Args:
        root: The only directory tree *candidate* may land in. Must exist.
        candidate: Repo-relative (preferred) or absolute path, as supplied by a
            model, an API request, or a config file.
        must_exist: Require the resolved path to exist already.
        allow_dir: When false, reject a path that resolves to a directory.

    Returns:
        The fully resolved absolute path, guaranteed to be *root* itself or a
        descendant of it.
    """
    raw = str(candidate)
    if not raw.strip():
        raise PathViolation("empty path")

    bad = _FORBIDDEN_CHARS.intersection(raw)
    if bad:
        names = ", ".join(repr(c) for c in sorted(bad))
        raise PathViolation(f"path contains forbidden characters ({names}): {raw!r}")

    base = _resolved_root(root)
    target = Path(raw).expanduser()
    # `..` is rejected up front rather than left to the prefix check. The check
    # alone would catch it, but an explicit error names the actual problem.
    if ".." in target.parts:
        raise PathViolation(f"path may not contain '..': {raw!r}")

    joined = target if target.is_absolute() else base / target
    # strict=False so we can validate destinations that do not exist yet
    # (upsert_page writing a new page); existing ancestors still get their
    # symlinks resolved, which is what closes the escape-via-symlink hole.
    resolved = joined.resolve()

    if not is_within(base, resolved):
        raise PathViolation(f"path escapes {base}: {raw!r} -> {resolved}")

    if must_exist and not resolved.exists():
        raise PathViolation(f"path does not exist: {raw!r}")
    if not allow_dir and resolved.is_dir():
        raise PathViolation(f"path is a directory, expected a file: {raw!r}")

    return resolved


def is_within(root: Path, path: Path) -> bool:
    """True if *path* is *root* or below it. Both must already be resolved."""
    return path == root or root in path.parents


def relative_to_root(root: Path, path: Path) -> str:
    """Render *path* as a POSIX repo-relative string for storage and display.

    Everything persisted — frontmatter ``sources``, ``.manifest.jsonl``,
    ``derived.db`` rows, ``log.md`` lines — uses this form, so the knowledge
    base stays portable across machines and clones.
    """
    base = _resolved_root(root)
    resolved = Path(path).resolve()
    if not is_within(base, resolved):
        raise PathViolation(f"path is outside {base}: {path}")
    return resolved.relative_to(base).as_posix()
