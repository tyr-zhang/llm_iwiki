"""Prompt assembly from the L3 schema layer.

Agent instructions are **not** Python string literals. They live in
``schema/prompts/*.md`` inside the knowledge base, composed from
``AGENTS.md``, ``taxonomy.md`` and ``style.md`` via ``{{include: ...}}``
directives. That indirection is the point of L3 (design §2.1): the rules that
govern page style, granularity and citation format are versioned in git,
editable by a human without touching code, and visible in a diff when they
change.

A knowledge base with no ``schema/`` directory falls back to the packaged seed,
so the library stays usable before ``iwiki init`` has run.
"""

from __future__ import annotations

import re
from functools import lru_cache
from importlib import resources
from pathlib import Path

from iwiki.config import IwikiConfig

__all__ = [
    "SEED_FILES",
    "iter_seed_files",
    "load_schema_prompt",
    "render_includes",
    "seed_text",
]

_INCLUDE = re.compile(r"^\{\{\s*include:\s*(?P<target>[^}]+?)\s*\}\}[ \t]*$", re.MULTILINE)
_MAX_INCLUDE_DEPTH = 4

SEED_FILES: tuple[str, ...] = (
    "AGENTS.md",
    "taxonomy.md",
    "style.md",
    "version.txt",
    "templates/source.md",
    "templates/entity.md",
    "templates/concept.md",
    "templates/synthesis.md",
    "prompts/analyst.md",
    "prompts/editor.md",
    "prompts/query.md",
    "prompts/lint.md",
    "prompts/injection.md",
)


@lru_cache(maxsize=32)
def seed_text(relative: str) -> str:
    """Read one packaged seed file (the default L3 contents)."""
    root = resources.files("iwiki") / "schema_seed"
    return (root / relative).read_text(encoding="utf-8")


def iter_seed_files():
    """Yield ``(relative_path, contents)`` for every packaged seed file."""
    for relative in SEED_FILES:
        yield relative, seed_text(relative)


def _read(schema_dir: Path | None, relative: str) -> str:
    """Prefer the knowledge base's own L3 file; fall back to the packaged seed."""
    if schema_dir is not None:
        candidate = schema_dir / relative
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    try:
        return seed_text(relative)
    except (FileNotFoundError, OSError):
        return ""


def render_includes(text: str, schema_dir: Path | None, *, depth: int = 0) -> str:
    """Expand ``{{include: file.md}}`` directives against the schema layer."""
    if depth >= _MAX_INCLUDE_DEPTH:
        return text

    def substitute(match: re.Match[str]) -> str:
        target = match.group("target").strip()
        # Includes are schema-relative names only. A path that tries to walk
        # out of schema/ is dropped rather than resolved.
        if target.startswith("/") or ".." in Path(target).parts:
            return ""
        body = _read(schema_dir, target)
        return render_includes(body, schema_dir, depth=depth + 1).strip()

    return _INCLUDE.sub(substitute, text)


def load_schema_prompt(
    name: str,
    config: IwikiConfig | None = None,
    *,
    extra: dict[str, str] | None = None,
) -> str:
    """Assemble the instruction text for one agent role.

    Args:
        name: Role name — ``analyst``, ``editor``, ``query``, ``lint`` or
            ``injection``.
        config: Knowledge base config, used to locate ``schema/``. When None,
            the packaged seed is used verbatim.
        extra: Runtime facts appended as a final section. Use this only for
            values that genuinely vary per run (today's date, the active
            language, the page a given editor owns) — anything that is a
            *rule* belongs in L3, not here.
    """
    schema_dir = config.layout.schema if config is not None else None
    if schema_dir is not None and not schema_dir.is_dir():
        schema_dir = None

    body = render_includes(_read(schema_dir, f"prompts/{name}.md"), schema_dir).strip()

    runtime: dict[str, str] = {}
    if config is not None:
        runtime["正文语言 / language"] = config.language
        runtime["schema_version"] = str(config.schema_version)
    if extra:
        runtime.update(extra)

    if not runtime:
        return body

    lines = "\n".join(f"- **{key}**: {value}" for key, value in runtime.items())
    return f"{body}\n\n---\n\n# 本次运行的参数\n\n{lines}\n"
