"""Markdown primitives: frontmatter, wikilinks, sections, provenance anchors.

Deliberately hand-rolled rather than delegating to a frontmatter library,
because two properties matter more here than convenience:

* **Stable serialization.** Frontmatter keys are written in a fixed canonical
  order (design §3.2) and never alphabetized. Git diffs are the review surface
  for every agent write, so a reordered key block would be noise that hides the
  one line that actually changed.
* **Exact-span section editing.** ``patch_page`` needs byte-accurate spans to
  rewrite one section without touching the rest of a page — the hedge against
  the knowledge base's most insidious failure mode, a whole-page rewrite that
  silently drops content the model never looked at (design §4.2 ④, §11).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import yaml

__all__ = [
    "CANONICAL_FM_KEYS",
    "DIR_TYPES",
    "TYPE_DIRS",
    "MarkdownError",
    "PatchError",
    "Section",
    "SourceRef",
    "WikiLink",
    "extract_wikilinks",
    "find_section",
    "is_valid_slug",
    "join_frontmatter",
    "parse_source_ref",
    "path_to_slug",
    "replace_section",
    "replace_unique",
    "slug_to_path",
    "split_frontmatter",
    "split_sections",
]

# Page type <-> directory name. Explicit because English plurals are not a
# string operation, and a wrong directory silently detaches a page from its type.
TYPE_DIRS: dict[str, str] = {
    "source": "sources",
    "entity": "entities",
    "concept": "concepts",
    "synthesis": "syntheses",
}
DIR_TYPES: dict[str, str] = {directory: kind for kind, directory in TYPE_DIRS.items()}

# Fixed write order (design §3.2). Keys outside this list keep their relative
# order and are appended after the known ones.
CANONICAL_FM_KEYS: tuple[str, ...] = (
    "slug",
    "title",
    "type",
    "aliases",
    "sources",
    "links_out",
    "updated",
    "confidence",
    "status",
    "ttl_days",
    "schema_version",
)

_FM_FENCE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_WIKILINK = re.compile(r"\[\[\s*([^\[\]|]+?)\s*(?:\|\s*([^\[\]]*?)\s*)?\]\]")
_ATX_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)
_FENCE_LINE = re.compile(r"^(?:```|~~~)")
# raw/docs/paper.pdf#L12-L40  |  raw/im/weekly.md#L88  |  raw/clips/post.md
_SOURCE_REF = re.compile(r"\A(?P<path>[^#]+?)(?:#L(?P<start>\d+)(?:-L?(?P<end>\d+))?)?\Z")
_SLUG = re.compile(r"\A(?P<type>source|entity|concept|synthesis)/(?P<name>[a-z0-9][a-z0-9._-]*)\Z")


class MarkdownError(ValueError):
    """Malformed page content."""


class PatchError(ValueError):
    """An exact-replacement edit could not be applied unambiguously."""


@dataclass(frozen=True)
class WikiLink:
    """One ``[[target|display]]`` occurrence in a page body."""

    target: str
    """Link target as written, without any ``#anchor`` part."""
    anchor: str | None
    """In-page anchor, if the link was ``[[slug#Section]]``."""
    display: str | None
    """Display text, if the link used the ``|`` form."""
    start: int
    end: int

    @property
    def raw(self) -> str:
        inner = self.target if self.anchor is None else f"{self.target}#{self.anchor}"
        return f"[[{inner}]]" if self.display is None else f"[[{inner}|{self.display}]]"


@dataclass(frozen=True)
class Section:
    """A heading and everything under it up to the next heading of equal or
    higher rank. Spans are character offsets into the body."""

    level: int
    title: str
    start: int
    """Offset of the ``#`` that opens the heading."""
    body_start: int
    """Offset just past the heading line — where the section's prose begins."""
    end: int
    """Offset of the next sibling-or-shallower heading, or end of body."""

    def text(self, body: str) -> str:
        return body[self.start : self.end]

    def content(self, body: str) -> str:
        return body[self.body_start : self.end]


@dataclass(frozen=True)
class SourceRef:
    """A parsed provenance pointer from frontmatter ``sources``."""

    path: str
    """Repo-relative raw path, e.g. ``raw/docs/paper.md``."""
    start_line: int | None
    end_line: int | None

    @property
    def anchor(self) -> str | None:
        if self.start_line is None:
            return None
        if self.end_line is None or self.end_line == self.start_line:
            return f"L{self.start_line}"
        return f"L{self.start_line}-L{self.end_line}"

    def __str__(self) -> str:
        return self.path if self.anchor is None else f"{self.path}#{self.anchor}"


# --------------------------------------------------------------------------- #
# Frontmatter
# --------------------------------------------------------------------------- #


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split a page into (frontmatter mapping, body).

    A page with no ``---`` block yields an empty mapping and the text
    unchanged; callers decide whether that is an error (``frontmatter_guard``
    does, for anything under ``wiki/``).
    """
    match = _FM_FENCE.match(text)
    if match is None:
        return {}, text
    try:
        loaded = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise MarkdownError(f"frontmatter is not valid YAML: {exc}") from exc
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise MarkdownError(f"frontmatter must be a mapping, got {type(loaded).__name__}")
    return loaded, text[match.end() :]


def join_frontmatter(frontmatter: dict[str, Any], body: str) -> str:
    """Render frontmatter + body back to a page, in canonical key order."""
    ordered: dict[str, Any] = {}
    for key in CANONICAL_FM_KEYS:
        if key in frontmatter:
            ordered[key] = frontmatter[key]
    for key, value in frontmatter.items():
        if key not in ordered:
            ordered[key] = value

    dumped = yaml.safe_dump(
        ordered,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=100,
    ).rstrip("\n")
    return f"---\n{dumped}\n---\n\n{body.lstrip('\n')}"


# --------------------------------------------------------------------------- #
# Links
# --------------------------------------------------------------------------- #


def extract_wikilinks(body: str, *, skip_code: bool = True) -> list[WikiLink]:
    """Find every ``[[...]]`` link in *body*.

    Links inside fenced code blocks are skipped by default — a page documenting
    the link syntax itself should not register a dead link to the example.
    """
    spans = _code_spans(body) if skip_code else ()
    links: list[WikiLink] = []
    for match in _WIKILINK.finditer(body):
        if any(lo <= match.start() < hi for lo, hi in spans):
            continue
        target, anchor = _split_anchor(match.group(1).strip())
        if not target:
            continue
        display = match.group(2)
        links.append(
            WikiLink(
                target=target,
                anchor=anchor,
                display=display.strip() if display else None,
                start=match.start(),
                end=match.end(),
            )
        )
    return links


def _split_anchor(target: str) -> tuple[str, str | None]:
    head, sep, tail = target.partition("#")
    return head.strip(), tail.strip() if sep else None


def _code_spans(body: str) -> tuple[tuple[int, int], ...]:
    """Character spans covered by fenced code blocks."""
    spans: list[tuple[int, int]] = []
    offset = 0
    open_at: int | None = None
    for line in body.splitlines(keepends=True):
        if _FENCE_LINE.match(line):
            if open_at is None:
                open_at = offset
            else:
                spans.append((open_at, offset + len(line)))
                open_at = None
        offset += len(line)
    if open_at is not None:  # unterminated fence — treat the rest as code
        spans.append((open_at, len(body)))
    return tuple(spans)


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #


def split_sections(body: str) -> list[Section]:
    """All ATX headings in *body* with their spans, outermost order preserved.

    Headings inside fenced code blocks are ignored.
    """
    spans = _code_spans(body)
    raw: list[tuple[int, str, int, int]] = []  # level, title, start, body_start
    for match in _ATX_HEADING.finditer(body):
        if any(lo <= match.start() < hi for lo, hi in spans):
            continue
        raw.append((len(match.group(1)), match.group(2).strip(), match.start(), match.end() + 1))

    sections: list[Section] = []
    for index, (level, title, start, body_start) in enumerate(raw):
        end = len(body)
        for following_level, _, following_start, _ in raw[index + 1 :]:
            if following_level <= level:
                end = following_start
                break
        sections.append(
            Section(
                level=level,
                title=title,
                start=start,
                body_start=min(body_start, len(body)),
                end=end,
            )
        )
    return sections


def find_section(body: str, title: str) -> Section | None:
    """Locate a section by heading text, tolerating ``##``/``§`` decoration.

    Models reference sections loosely ("§架构", "## 架构", "架构"), so matching
    normalizes the needle before comparing. Exact matches win over prefix
    matches; ambiguity resolves to the first heading in document order.
    """
    needle = _normalize_heading(title)
    if not needle:
        return None
    sections = split_sections(body)
    for section in sections:
        if _normalize_heading(section.title) == needle:
            return section
    for section in sections:
        if _normalize_heading(section.title).startswith(needle):
            return section
    return None


def _normalize_heading(title: str) -> str:
    return title.strip().lstrip("#").lstrip("§").strip().casefold()


def replace_section(body: str, title: str, new_text: str) -> str:
    """Replace one whole section (heading included) with *new_text*."""
    section = find_section(body, title)
    if section is None:
        raise PatchError(f"section not found: {title!r}")
    replacement = new_text.rstrip("\n") + "\n\n"
    return body[: section.start] + replacement + body[section.end :]


def replace_unique(text: str, old: str, new: str) -> str:
    """Replace *old* with *new*, requiring exactly one occurrence.

    This is the whole point of ``patch_page``: an edit that cannot be located
    unambiguously is refused, so a model's vague "replace this bit" can never
    land on the wrong paragraph (design §4.5).
    """
    if not old:
        raise PatchError("`old` must not be empty")
    count = text.count(old)
    if count == 0:
        raise PatchError(
            "`old` text not found in page. It must match the current content exactly, "
            "including indentation and punctuation."
        )
    if count > 1:
        raise PatchError(
            f"`old` text appears {count} times and is ambiguous. "
            "Include surrounding lines to make it unique."
        )
    return text.replace(old, new, 1)


# --------------------------------------------------------------------------- #
# Provenance anchors and slugs
# --------------------------------------------------------------------------- #


def parse_source_ref(ref: str) -> SourceRef:
    """Parse ``raw/docs/paper.md#L12-L40`` into its parts."""
    match = _SOURCE_REF.match(ref.strip())
    if match is None:
        raise MarkdownError(f"malformed source reference: {ref!r}")
    start = match.group("start")
    end = match.group("end")
    start_line = int(start) if start else None
    end_line = int(end) if end else None
    if start_line is not None and end_line is not None and end_line < start_line:
        raise MarkdownError(f"source anchor ends before it starts: {ref!r}")
    return SourceRef(path=match.group("path").strip(), start_line=start_line, end_line=end_line)


def is_valid_slug(slug: str) -> bool:
    """Slugs are ``<type>/<kebab-name>`` and nothing else (design §3.1)."""
    return _SLUG.match(slug) is not None


def slug_to_path(slug: str) -> str:
    """``concept/knowledge-compilation`` -> ``concepts/knowledge-compilation.md``.

    The directory is the type's plural, which keeps page type and filesystem
    location in agreement — a property ``frontmatter_guard`` checks. The map is
    explicit because English plurals are not a string operation: ``entity`` ->
    ``entities`` and ``synthesis`` -> ``syntheses``.
    """
    match = _SLUG.match(slug)
    if match is None:
        raise MarkdownError(
            f"invalid slug {slug!r}: expected <source|entity|concept|synthesis>/<kebab-name>"
        )
    return f"{TYPE_DIRS[match.group('type')]}/{match.group('name')}.md"


def path_to_slug(wiki_relative: str) -> str:
    """``concepts/knowledge-compilation.md`` -> ``concept/knowledge-compilation``."""
    cleaned = wiki_relative.removeprefix("wiki/").removesuffix(".md")
    directory, sep, name = cleaned.partition("/")
    page_type = DIR_TYPES.get(directory)
    if not sep or page_type is None:
        raise MarkdownError(f"not a page path: {wiki_relative!r}")
    return f"{page_type}/{name}"
