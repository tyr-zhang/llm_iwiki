"""Code-repository snapshots and their codegraph (design §2 P3).

A code repository is a *source kind*, not a page type: it lands in L1
``raw/code/<name>/`` as a byte-for-byte snapshot the human owns, exactly like
a PDF lands in ``raw/docs/``. Pages cite it with the same ``file#L12-L40``
anchors every other source uses, so the citation machinery — mechanical,
line-based, unforgeable — needs no changes.

The codegraph is derived data: files, Python symbols, and the imports between
them, parsed deterministically and never by a model. Only *exact* relations
are recorded. Cross-file call graphs and dynamic imports are heuristics in
disguise; a wrong edge is worse than a missing one, so neither is extracted.

Everything here is pure or writes only into ``raw/``. The derived index
(``db/schema.sql`` code tables) is filled by :mod:`iwiki.db` from these
results, keeping the "no state may exist only in derived.db" invariant.
"""

from __future__ import annotations

import ast
import hashlib
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from iwiki.normalize.converters import slugify

__all__ = [
    "CodeEdge",
    "CodeGraph",
    "CodeNode",
    "RepoSnapshot",
    "extract_codegraph",
    "snapshot_repo",
]

#: Directories never copied into a snapshot nor parsed from one. Deterministic
#: and conservative: dependencies and build output are not the user's code.
IGNORED_DIRS = frozenset(
    {
        ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
        ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
        "target", ".idea", ".vscode", ".next", ".turbo", "coverage",
    }
)

#: Extensions that mark a directory as a code repository when ``locate_repo``
#: checks whether an ingest target should be snapshotted whole. Deliberately
#: narrower than the parse languages below: it decides *intent*, not ability.
CODE_SUFFIXES = frozenset(
    {
        ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs",
        ".java", ".c", ".h", ".cpp", ".rb", ".swift", ".kt",
    }
)

#: Extensions treated as binary — copied into the snapshot, but never parsed
#: for symbols and never offered to the model as text.
BINARY_SUFFIXES = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
        ".tar", ".bz2", ".7z", ".rar", ".woff", ".woff2", ".ttf", ".eot", ".otf",
        ".mp4", ".mov", ".mp3", ".wav", ".sqlite", ".db", ".pyc", ".class",
        ".so", ".dylib", ".dll", ".exe", ".bin", ".parquet", ".pkl",
    }
)

#: A single file over this size is copied but never parsed — a 5MB minified
#: bundle is not knowledge anyone will cite by line.
MAX_PARSE_BYTES = 512 * 1024

#: Hard bounds so a giant repo cannot push unbounded rows into a disposable
#: index. Exceeding one sets ``CodeGraph.truncated`` and is reported.
MAX_SNAPSHOT_FILES = 5_000
MAX_SYMBOLS = 50_000


@dataclass
class RepoSnapshot:
    """The result of copying a repository into ``raw/code/<name>/``."""

    root_rel: str
    """Repo-relative snapshot root, e.g. ``raw/code/iwiki`` — the anchor prefix."""

    root_path: Path
    files: list[str] = field(default_factory=list)
    """Snapshot-relative paths of every copied file, sorted."""

    skipped_dirs: list[str] = field(default_factory=list)
    skipped_oversize: list[str] = field(default_factory=list)
    bytes_total: int = 0


@dataclass
class CodeNode:
    id: str
    kind: str  # file | class | function
    name: str
    lang: str = ""
    line: int | None = None
    doc: str = ""


@dataclass
class CodeEdge:
    src: str
    dst: str
    kind: str  # defines | imports


@dataclass
class CodeGraph:
    nodes: list[CodeNode] = field(default_factory=list)
    edges: list[CodeEdge] = field(default_factory=list)
    truncated: bool = False


def _ignored_dir(name: str) -> bool:
    return name in IGNORED_DIRS or name.startswith(".")


def _iter_snapshot_files(root: Path) -> list[Path]:
    """Every file worth copying, deterministic order, ignore rules applied."""
    found: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(_ignored_dir(part) for part in path.relative_to(root).parts[:-1]):
            continue
        if path.name.startswith("."):
            continue
        found.append(path)
        if len(found) >= MAX_SNAPSHOT_FILES:
            break
    return found


def _top_ignored_dirs(origin: Path) -> Iterator[Path]:
    """Ignored directories, top-most only (not everything nested beneath)."""
    for path in sorted(origin.iterdir()):
        if path.is_dir() and _ignored_dir(path.name):
            yield path


def snapshot_repo(
    origin: Path, raw_code_dir: Path, *, name: str | None = None, force: bool = False
) -> RepoSnapshot:
    """Copy a repository into ``raw/code/<name>/`` as a read-only L1 snapshot.

    The snapshot is byte-for-byte: raw/ is human-owned, and reformatting
    anything would shift the line numbers every citation anchor points at.
    ``force`` replaces an existing snapshot of the same name; without it,
    re-snapshotting the same name is refused so a stale copy can never be
    silently mixed with a new one.
    """
    if not origin.is_dir():
        raise NotADirectoryError(f"not a directory: {origin}")

    readable = slugify(name or origin.name, fallback="")
    if not readable:
        digest = hashlib.sha256(str(origin.resolve()).encode()).hexdigest()[:8]
        snapshot_name = f"repo-{digest}"
    else:
        snapshot_name = readable
    dest = raw_code_dir / snapshot_name
    if dest.exists():
        if not force:
            raise FileExistsError(
                f"snapshot raw/code/{snapshot_name} already exists; "
                "pass force=True (or --force) to replace it"
            )
        shutil.rmtree(dest)
    dest.mkdir(parents=True)

    snapshot = RepoSnapshot(root_rel=f"raw/code/{snapshot_name}", root_path=dest)
    for source_file in _iter_snapshot_files(origin):
        relative = source_file.relative_to(origin)
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_file, target)
        snapshot.files.append(relative.as_posix())
        size = source_file.stat().st_size
        snapshot.bytes_total += size
        if size > MAX_PARSE_BYTES:
            snapshot.skipped_oversize.append(relative.as_posix())
    snapshot.skipped_dirs = [p.relative_to(origin).as_posix() for p in _top_ignored_dirs(origin)]
    snapshot.files.sort()
    return snapshot


def _language(suffix: str) -> str:
    return {
        ".py": "python", ".ts": "typescript", ".tsx": "typescript",
        ".js": "javascript", ".jsx": "javascript", ".go": "go", ".rs": "rust",
        ".java": "java", ".c": "c", ".h": "c", ".cpp": "cpp", ".sh": "shell",
        ".sql": "sql", ".css": "css", ".html": "html", ".md": "markdown",
        ".toml": "toml", ".yaml": "yaml", ".yml": "yaml", ".json": "json",
    }.get(suffix, "")


def _doc_of(node: ast.AST) -> str:
    docstring = ast.get_docstring(node)
    if not docstring:
        return ""
    return docstring.strip().splitlines()[0][:200]


def _walk_definitions(tree: ast.Module, prefix: str = "") -> Iterator[tuple[ast.AST, str]]:
    """Every class/function with its dotted qualified name, innermost last."""
    for child in tree.body:
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            qualified = f"{prefix}{child.name}"
            yield child, qualified
            yield from _walk_definitions(child, f"{qualified}.")


def _module_map(files: list[Path], snapshot_root: Path) -> dict[str, str]:
    """Dotted module name -> snapshot-relative stem, for import resolution.

    ``pkg/mod.py`` maps to ``pkg.mod``; ``pkg/__init__.py`` to ``pkg`` (PEP
    420 namespace packages need no ``__init__.py``). Dotted-component suffix
    matching at resolve time also handles src-layout repos, where files live
    under ``src/`` but imports use the package name alone.
    """
    modules: dict[str, str] = {}
    for path in files:
        if path.suffix != ".py":
            continue
        stem = path.relative_to(snapshot_root).with_suffix("").as_posix()
        modules[stem.replace("/", ".")] = stem
    return modules


def _resolve_module(module: str, modules: dict[str, str]) -> str | None:
    """Exact dotted-name match, then component-boundary suffix match.

    The suffix step is the src-layout convention, not a heuristic: only whole
    dotted components match (``iwiki.paths`` matches ``src.iwiki.paths``), and
    the longest match wins so ``pkg.mod`` never resolves through ``mod``.
    """
    if not module:
        return None
    stem = modules.get(module)
    if stem:
        return stem
    suffixes = [key for key in modules if key.endswith("." + module)]
    if suffixes:
        return modules[max(suffixes, key=len)]
    return None


def _import_candidates(node: ast.AST, package_parts: list[str]) -> list[tuple[str, str]]:
    """(absolute module, imported name) pairs for one import statement."""
    pairs: list[tuple[str, str]] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            # A plain `import a.b` names the module exactly once — "*" means
            # "no secondary candidate" to _resolve_import.
            pairs.append((alias.name, "*"))
    elif isinstance(node, ast.ImportFrom):
        if node.level:
            base_parts = (
                package_parts[: len(package_parts) - (node.level - 1)]
                if node.level > 1
                else package_parts
            )
            base = ".".join(base_parts)
        else:
            base = ""
        module = f"{base}.{node.module}" if base and node.module else (node.module or base)
        for alias in node.names:
            pairs.append((module, alias.name))
    return pairs


def _resolve_import(module: str, name: str, modules: dict[str, str]) -> str | None:
    """The snapshot file an import resolves to, or None (external/unknown).

    ``from pkg.mod import thing`` resolves to ``pkg/mod.py`` when ``thing`` is
    itself a module (``pkg/mod/thing.py``), otherwise to ``pkg/mod.py`` — the
    file that *provides* what is imported. A plain ``import pkg.mod`` always
    means ``pkg/mod.py``.
    """
    for candidate in ([f"{module}.{name}"] if name and name != "*" else []) + [module]:
        stem = _resolve_module(candidate, modules)
        if stem:
            return stem
    return None


def extract_codegraph(snapshot_root: Path, root_rel: str) -> CodeGraph:
    """Parse one snapshot into nodes and edges. Deterministic; exact edges only.

    Node ids: files are the repo-relative path (``raw/code/<name>/src/x.py``);
    symbols are ``<file>#<qualified name>`` — the same ``#`` separator anchors
    use, so an id doubles as the citation target for its definition line.
    """
    graph = CodeGraph()
    files = _iter_snapshot_files(snapshot_root)
    modules = _module_map(files, snapshot_root)

    for path in files:
        relative = path.relative_to(snapshot_root).as_posix()
        file_id = f"{root_rel}/{relative}"
        suffix = path.suffix
        if suffix in BINARY_SUFFIXES or path.stat().st_size > MAX_PARSE_BYTES:
            continue  # copied, citable by line, but never parsed

        graph.nodes.append(CodeNode(
            id=file_id, kind="file", name=relative, lang=_language(suffix)
        ))
        if suffix != ".py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue  # a broken file still gets its file node, no symbols

        graph.nodes[-1].doc = _doc_of(tree)
        for count, (definition, qualified) in enumerate(
            _walk_definitions(tree), start=1
        ):
            if count > MAX_SYMBOLS:
                graph.truncated = True
                break
            graph.nodes.append(CodeNode(
                id=f"{file_id}#{qualified}",
                kind="class" if isinstance(definition, ast.ClassDef) else "function",
                name=qualified,
                lang="python",
                line=definition.lineno,
                doc=_doc_of(definition),
            ))
            graph.edges.append(
                CodeEdge(src=file_id, dst=f"{file_id}#{qualified}", kind="defines")
            )

        package_parts = relative.removesuffix(".py").split("/")[:-1]
        for statement in ast.walk(tree):
            for module, name in _import_candidates(statement, package_parts):
                stem = _resolve_import(module, name, modules)
                if stem and f"{root_rel}/{stem}.py" != file_id:
                    graph.edges.append(
                        CodeEdge(src=file_id, dst=f"{root_rel}/{stem}.py", kind="imports")
                    )

    seen: set[tuple[str, str, str]] = set()
    unique: list[CodeEdge] = []
    for edge in graph.edges:
        key = (edge.src, edge.dst, edge.kind)
        if key not in seen:
            seen.add(key)
            unique.append(edge)
    graph.edges = unique
    graph.nodes.sort(key=lambda n: (n.kind != "file", n.id))
    return graph
