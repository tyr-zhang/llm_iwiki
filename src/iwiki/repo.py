"""The knowledge base repository: git as the single source of truth (design §5.1).

Every write goes through this class, and every write is a git commit. That is
not bookkeeping — it is the recovery story. An agent that writes something
wrong is undone with ``git revert``; a claim of dubious origin is traced with
``git blame``; human edits and agent edits share one history, so no separate
conflict mechanism is needed; and the whole knowledge base can be cloned away
with no vendor lock-in.

Markdown is the truth. ``derived.db`` is an index that can be deleted at any
moment and rebuilt from these files (design §5.2), and nothing in this module
depends on it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from iwiki.config import IwikiConfig, RepoLayout
from iwiki.markdown import (
    MarkdownError,
    PatchError,
    SourceRef,
    extract_wikilinks,
    join_frontmatter,
    parse_source_ref,
    path_to_slug,
    replace_unique,
    slug_to_path,
    split_frontmatter,
)
from iwiki.models import Frontmatter, PageType
from iwiki.paths import PathViolation, relative_to_root, resolve_within

__all__ = ["GitError", "Page", "WikiRepo"]

_GIT_ENV = {
    # Keep agent commits reproducible and free of interactive prompts.
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}

_LOG_HEADER = """# 日志 / Activity log

Append-only。每次 ingest / query / lint 追加一条。统一前缀便于用 Unix 工具解析。
这是人类理解「智能体最近干了什么」的入口,也是 Web 端时间线视图的数据源。
"""


class GitError(RuntimeError):
    """A git command failed. Carries stderr so the cause is visible."""


@dataclass(frozen=True)
class Page:
    """A wiki page as it exists on disk."""

    slug: str
    frontmatter: Frontmatter
    body: str
    path: Path
    raw_frontmatter: dict

    @property
    def type(self) -> PageType:
        return self.frontmatter.type

    @property
    def title(self) -> str:
        return self.frontmatter.title

    @property
    def content_hash(self) -> str:
        digest = hashlib.sha256()
        digest.update(json.dumps(self.raw_frontmatter, sort_keys=True, default=str).encode())
        digest.update(self.body.encode("utf-8"))
        return digest.hexdigest()

    def source_refs(self) -> list[SourceRef]:
        refs: list[SourceRef] = []
        for entry in self.frontmatter.sources:
            try:
                refs.append(parse_source_ref(str(entry)))
            except MarkdownError:
                continue
        return refs

    def links_out(self) -> list[str]:
        """Outgoing link targets, deduplicated, document order preserved."""
        seen: dict[str, None] = {}
        for link in extract_wikilinks(self.body):
            seen.setdefault(link.target, None)
        return list(seen)

    def render(self) -> str:
        return join_frontmatter(self.raw_frontmatter, self.body)


class WikiRepo:
    """Filesystem + git access to one knowledge base.

    Path handling is uniformly paranoid: wiki writes resolve through
    :func:`iwiki.paths.resolve_within` against ``wiki/`` and nothing else, and
    there is deliberately **no method anywhere in this class that writes to
    ``raw/`` or ``schema/``** — those layers are human-owned (design §2.1), and
    the absence of a writer is a stronger guarantee than a permission check.
    """

    def __init__(self, config: IwikiConfig) -> None:
        self.config = config
        self.layout: RepoLayout = config.layout
        self.root: Path = config.root

    # ------------------------------------------------------------------ #
    # Slug / path mapping
    # ------------------------------------------------------------------ #

    def page_path(self, slug: str) -> Path:
        """Absolute path for *slug*, confined to ``wiki/``."""
        return resolve_within(self.layout.wiki, slug_to_path(slug), allow_dir=False)

    def page_exists(self, slug: str) -> bool:
        try:
            return self.page_path(slug).is_file()
        except (MarkdownError, PathViolation):
            return False

    def iter_page_paths(self):
        """Every page file under the four typed directories, sorted."""
        for directory in self.layout.page_dirs():
            if directory.is_dir():
                yield from sorted(directory.glob("*.md"))

    def list_slugs(self) -> list[str]:
        slugs: list[str] = []
        for path in self.iter_page_paths():
            try:
                slugs.append(path_to_slug(relative_to_root(self.layout.wiki, path)))
            except MarkdownError:
                continue
        return slugs

    # ------------------------------------------------------------------ #
    # Page reads
    # ------------------------------------------------------------------ #

    def read_page(self, slug: str) -> Page:
        path = self.page_path(slug)
        if not path.is_file():
            raise FileNotFoundError(f"page does not exist: {slug}")
        return self._load_page(path, slug)

    def try_read_page(self, slug: str) -> Page | None:
        try:
            return self.read_page(slug)
        except (FileNotFoundError, MarkdownError, PathViolation):
            return None

    def load_page_file(self, path: Path) -> Page:
        slug = path_to_slug(relative_to_root(self.layout.wiki, path))
        return self._load_page(path, slug)

    def _load_page(self, path: Path, slug: str) -> Page:
        text = path.read_text(encoding="utf-8")
        raw_fm, body = split_frontmatter(text)
        # Fall back to the on-disk location for identity fields so a page with a
        # damaged header still loads; lint reports the damage rather than the
        # whole repo failing to index.
        merged = {
            "slug": slug,
            "title": raw_fm.get("title") or slug.split("/", 1)[-1],
            "type": raw_fm.get("type") or slug.split("/", 1)[0],
            **{k: v for k, v in raw_fm.items() if v is not None},
        }
        merged["slug"] = slug
        try:
            frontmatter = Frontmatter.model_validate(merged)
        except Exception as exc:
            raise MarkdownError(f"{slug}: invalid frontmatter: {exc}") from exc
        return Page(
            slug=slug, frontmatter=frontmatter, body=body, path=path, raw_frontmatter=raw_fm
        )

    # ------------------------------------------------------------------ #
    # Page writes
    # ------------------------------------------------------------------ #

    def write_page(
        self,
        slug: str,
        frontmatter: dict,
        body: str,
        *,
        touch_updated: bool = True,
    ) -> Page:
        """Create or fully replace a page.

        Prefer :meth:`patch_page` for edits to an existing page — a full
        replacement is how content the model never read gets silently dropped
        (design §4.2 ④). The pipeline only permits this path for new pages or
        after explicit human approval.
        """
        path = self.page_path(slug)
        header = dict(frontmatter)
        header["slug"] = slug
        header.setdefault("type", slug.split("/", 1)[0])
        header.setdefault("schema_version", self.config.schema_version)
        if touch_updated:
            header["updated"] = date.today().isoformat()

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(join_frontmatter(header, body), encoding="utf-8")
        return self._load_page(path, slug)

    def patch_page(self, slug: str, old: str, new: str) -> Page:
        """Replace one exact, unique span in a page body.

        Refuses when *old* is absent or appears more than once, so an edit can
        never land on the wrong paragraph.
        """
        page = self.read_page(slug)
        patched_body = replace_unique(page.body, old, new)
        header = dict(page.raw_frontmatter)
        header["updated"] = date.today().isoformat()
        page.path.write_text(join_frontmatter(header, patched_body), encoding="utf-8")
        return self._load_page(page.path, slug)

    def set_frontmatter(self, slug: str, updates: dict) -> Page:
        """Merge *updates* into a page header, leaving the body untouched."""
        page = self.read_page(slug)
        header = {**page.raw_frontmatter, **updates}
        header["slug"] = slug
        page.path.write_text(join_frontmatter(header, page.body), encoding="utf-8")
        return self._load_page(page.path, slug)

    def delete_page(self, slug: str) -> bool:
        path = self.page_path(slug)
        if not path.is_file():
            return False
        path.unlink()
        return True

    def rename_page(self, old_slug: str, new_slug: str) -> Page:
        """Move a page, keeping git history via ``git mv``.

        The old slug is recorded as an alias. Links elsewhere in the wiki still
        point at it, and without the alias every one of them becomes a dead
        link that lint can report but not repair — with it, the redirect is
        mechanical and lands in the auto-fix whitelist.
        """
        source = self.page_path(old_slug)
        target = self.page_path(new_slug)
        if not source.is_file():
            raise FileNotFoundError(f"page does not exist: {old_slug}")
        if target.exists():
            raise PatchError(f"target page already exists: {new_slug}")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.git("mv", str(source), str(target))
        except GitError:
            source.rename(target)  # not yet tracked by git

        page = self._load_page(target, new_slug)
        aliases = [str(item) for item in (page.raw_frontmatter.get("aliases") or [])]
        if old_slug not in aliases:
            aliases.append(old_slug)
        return self.set_frontmatter(new_slug, {"slug": new_slug, "aliases": aliases})

    # ------------------------------------------------------------------ #
    # Raw layer — read only, always
    # ------------------------------------------------------------------ #

    def raw_path(self, rel: str) -> Path:
        """Resolve a raw path. Confined to ``raw/`` and never opened for writing."""
        cleaned = str(rel).strip()
        if cleaned.startswith("raw/"):
            cleaned = cleaned[len("raw/") :]
        return resolve_within(self.layout.raw, cleaned, allow_dir=False)

    def raw_exists(self, rel: str) -> bool:
        try:
            return self.raw_path(rel).is_file()
        except PathViolation:
            return False

    def read_raw(self, rel: str, start_line: int | None = None, end_line: int | None = None) -> str:
        path = self.raw_path(rel)
        if not path.is_file():
            raise FileNotFoundError(f"raw source does not exist: {rel}")
        text = path.read_text(encoding="utf-8", errors="replace")
        if start_line is None:
            return text
        lines = text.splitlines()
        lo = max(start_line, 1) - 1
        hi = len(lines) if end_line is None else min(end_line, len(lines))
        return "\n".join(lines[lo:hi])

    def anchor_resolves(self, rel: str, anchor: str | None) -> bool:
        """Whether a provenance anchor points at lines that actually exist.

        ``citation_guard`` calls this. It is a mechanical file check, not a
        model's self-assessment — which is exactly why it cannot be talked
        around: a model can invent a citation, but not make the lines exist.
        """
        if anchor is None:
            return self.raw_exists(rel)
        try:
            path = self.raw_path(rel)
        except PathViolation:
            return False
        if not path.is_file():
            return False
        digits = anchor.lstrip("L").split("-")
        try:
            start = int(digits[0])
            end = int(digits[-1].lstrip("L")) if len(digits) > 1 else start
        except ValueError:
            return False
        if start < 1 or end < start:
            return False
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            total = sum(1 for _ in handle)
        return end <= total

    def raw_sources(self) -> list[str]:
        """Every normalized source file under ``raw/``, repo-relative."""
        found: list[str] = []
        if not self.layout.raw.is_dir():
            return found
        for path in sorted(self.layout.raw.rglob("*")):
            if path.is_file() and not path.name.startswith("."):
                found.append(relative_to_root(self.root, path))
        return found

    # ------------------------------------------------------------------ #
    # Schema layer (L3) — read only for agents
    # ------------------------------------------------------------------ #

    def read_schema(self, rel: str) -> str:
        path = resolve_within(self.layout.schema, rel, allow_dir=False)
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8")

    # ------------------------------------------------------------------ #
    # Inbox — the one place an agent may create a non-page file
    # ------------------------------------------------------------------ #

    def write_inbox(self, name: str, content: str) -> Path:
        """Record something for human adjudication in ``wiki/_inbox/``.

        The name is reduced to a flat slug rather than merely path-checked:
        ``resolve_within`` would already refuse an escape, but a filename that
        still reads ``..-..-escape.md`` is confusing in a directory a human is
        expected to open every day.
        """
        stem = str(name).removesuffix(".md")
        safe = re.sub(r"-{2,}", "-", re.sub(r"[^0-9A-Za-z_-]+", "-", stem)).strip("-_")
        path = resolve_within(self.layout.inbox, f"{safe or 'item'}.md", allow_dir=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def list_inbox(self) -> list[Path]:
        if not self.layout.inbox.is_dir():
            return []
        return sorted(self.layout.inbox.glob("*.md"))

    # ------------------------------------------------------------------ #
    # log.md — append-only
    # ------------------------------------------------------------------ #

    def append_log(self, entry: str) -> None:
        """Append one block to ``log.md`` (design §2.3).

        This file is how a human finds out what the agent has been doing, so it
        is append-only and never rewritten by any code path here.
        """
        path = self.layout.log_md
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_text(encoding="utf-8") if path.is_file() else _LOG_HEADER
        body = existing.rstrip("\n")
        path.write_text(f"{body}\n\n{entry.strip()}\n", encoding="utf-8")

    def read_log(self, limit: int | None = None) -> str:
        path = self.layout.log_md
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8")
        if limit is None:
            return text
        blocks = text.split("\n## ")
        if len(blocks) <= 1:
            return text
        tail = blocks[-limit:]
        return "## " + "\n## ".join(block.lstrip("# ").lstrip() for block in tail)

    # ------------------------------------------------------------------ #
    # Manifest
    # ------------------------------------------------------------------ #

    def read_manifest(self) -> dict[str, dict]:
        """``.manifest.jsonl`` keyed by repo-relative raw path.

        Later lines win, so the file stays append-friendly while reads see the
        current state of each source.
        """
        path = self.layout.manifest
        if not path.is_file():
            return {}
        entries: dict[str, dict] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = record.get("path")
            if key:
                entries[key] = record
        return entries

    def append_manifest(self, record: dict) -> None:
        path = self.layout.manifest
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    # ------------------------------------------------------------------ #
    # Git
    # ------------------------------------------------------------------ #

    def git(self, *args: str, check: bool = True) -> str:
        env = {**os.environ, **_GIT_ENV}
        result = subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if check and result.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
        return result.stdout

    @property
    def is_git_repo(self) -> bool:
        return (self.root / ".git").exists()

    def git_init(self) -> None:
        if self.is_git_repo:
            return
        self.git("init", "-b", "main")

    def current_branch(self) -> str:
        return self.git("rev-parse", "--abbrev-ref", "HEAD", check=False).strip() or "main"

    def head_sha(self) -> str | None:
        sha = self.git("rev-parse", "HEAD", check=False).strip()
        return sha or None

    def has_commits(self) -> bool:
        return self.head_sha() is not None

    def is_dirty(self) -> bool:
        return bool(self.git("status", "--porcelain").strip())

    def create_branch(self, name: str) -> str:
        """Start a working branch for one ingest — a 'knowledge PR' (design §5.1)."""
        if not self.has_commits():
            return self.current_branch()
        self.git("checkout", "-B", name)
        return name

    def checkout(self, ref: str) -> None:
        self.git("checkout", ref)

    def commit(self, message: str, *, paths: list[str] | None = None, allow_empty: bool = False):
        """Stage and commit. Returns the new SHA, or None when nothing changed."""
        if paths:
            self.git("add", "--", *paths)
        else:
            self.git("add", "-A")
        if not allow_empty and not self.git("diff", "--cached", "--name-only").strip():
            return None
        args = ["commit", "-m", message]
        if allow_empty:
            args.append("--allow-empty")
        self.git(*args)
        return self.head_sha()

    def diff(self, ref: str = "HEAD", *, name_only: bool = False, staged: bool = False) -> str:
        args = ["diff"]
        if staged:
            args.append("--cached")
        if name_only:
            args.append("--name-only")
        args.append(ref)
        return self.git(*args, check=False)

    def diff_between(self, base: str, head: str, *, name_only: bool = False) -> str:
        args = ["diff"]
        if name_only:
            args.append("--name-only")
        args.extend([f"{base}...{head}"])
        return self.git(*args, check=False)

    def merge(self, branch: str, *, into: str = "main", message: str | None = None) -> str | None:
        """Fast-forward-or-merge *branch* into *into*, then return to *into*."""
        self.git("checkout", into)
        args = ["merge", "--no-ff", branch]
        if message:
            args.extend(["-m", message])
        self.git(*args)
        return self.head_sha()

    def revert(self, sha: str) -> str | None:
        self.git("revert", "--no-edit", sha)
        return self.head_sha()

    def delete_branch(self, name: str, *, force: bool = True) -> None:
        self.git("branch", "-D" if force else "-d", name, check=False)

    def file_history(self, rel_path: str, limit: int = 20) -> list[dict]:
        """``git log`` for one file, for the page's change-history panel."""
        fmt = "%H%x1f%an%x1f%aI%x1f%s"
        output = self.git(
            "log", f"-{limit}", f"--format={fmt}", "--", rel_path, check=False
        )
        history: list[dict] = []
        for line in output.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                history.append(
                    {"sha": parts[0], "author": parts[1], "date": parts[2], "subject": parts[3]}
                )
        return history

    def show_file_at(self, ref: str, rel_path: str) -> str | None:
        output = self.git("show", f"{ref}:{rel_path}", check=False)
        return output or None

    def blame_line(self, rel_path: str, line: int) -> dict | None:
        """Which commit introduced a given line — the 'where did this claim come
        from' lookup that makes the wiki auditable (design §5.1)."""
        output = self.git(
            "blame", "-L", f"{line},{line}", "--porcelain", "--", rel_path, check=False
        )
        if not output:
            return None
        lines = output.splitlines()
        info: dict = {"sha": lines[0].split()[0] if lines else ""}
        for item in lines[1:]:
            if item.startswith("author "):
                info["author"] = item[len("author ") :]
            elif item.startswith("author-time "):
                info["date"] = datetime.fromtimestamp(int(item.split()[1]), UTC).isoformat()
            elif item.startswith("summary "):
                info["subject"] = item[len("summary ") :]
        return info
