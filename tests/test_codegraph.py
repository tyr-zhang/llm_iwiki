"""The codegraph: snapshots, deterministic extraction, derived.db integration.

Everything here is offline and exact: the graph comes from ``ast.parse`` over
a hand-written fixture repo, and the assertions name real nodes and edges —
a test of the extractor must not itself depend on a parser behaving vaguely.
"""

from __future__ import annotations

import pytest

from helpers import write_page
from iwiki.codegraph import CodeGraph, extract_codegraph, snapshot_repo

PY_INIT = '"""Fixture package."""\n'
PY_CORE = '''"""Core logic used by the CLI."""

import json
import os

from .util import helper


class Engine:
    """Runs the pipeline."""

    def start(self) -> None:
        pass


def run(path: str) -> dict:
    return json.loads(helper(path))
'''
PY_UTIL = '''"""Small shared helpers."""

from .base import ROOT


def helper(path: str) -> str:
    return path
'''
PY_BASE = '"""Constants."""\n\nROOT = "/tmp"\n'
PY_BROKEN = "def broken(:\n"
PY_ENTRY = '''from pkg.core import Engine, run


def main() -> None:
    run("x")
'''
README = "# fixture repo\n"


def _make_repo(tmp_path, name="fixture"):
    """A small Python repo: pkg/{__init__,base,util,core}.py + entry + noise."""
    origin = tmp_path / name
    (origin / "pkg").mkdir(parents=True)
    (origin / "pkg" / "__init__.py").write_text(PY_INIT, encoding="utf-8")
    (origin / "pkg" / "base.py").write_text(PY_BASE, encoding="utf-8")
    (origin / "pkg" / "util.py").write_text(PY_UTIL, encoding="utf-8")
    (origin / "pkg" / "core.py").write_text(PY_CORE, encoding="utf-8")
    (origin / "entry.py").write_text(PY_ENTRY, encoding="utf-8")
    (origin / "broken.py").write_text(PY_BROKEN, encoding="utf-8")
    (origin / "README.md").write_text(README, encoding="utf-8")
    (origin / "logo.png").write_bytes(b"\x89PNG fake")
    (origin / "node_modules").mkdir()
    (origin / "node_modules" / "dep.js").write_text("x", encoding="utf-8")
    (origin / ".git").mkdir()
    (origin / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    (origin / ".hidden.py").write_text("x = 1\n", encoding="utf-8")
    return origin


def node_by_id(graph: CodeGraph, fragment: str):
    return [n for n in graph.nodes if fragment in n.id]


def test_snapshot_copies_code_and_skips_noise(tmp_path):
    origin = _make_repo(tmp_path)
    raw = tmp_path / "raw" / "code"
    snapshot = snapshot_repo(origin, raw)

    assert snapshot.root_rel == "raw/code/fixture"
    assert "pkg/core.py" in snapshot.files
    assert "README.md" in snapshot.files
    assert "logo.png" in snapshot.files  # binary files are copied, not parsed later
    assert not any(f.startswith("node_modules") for f in snapshot.files)
    assert not any(".git" in f for f in snapshot.files)
    assert ".hidden.py" not in snapshot.files
    assert "node_modules" in snapshot.skipped_dirs
    assert (raw / "fixture" / "pkg" / "core.py").read_text(encoding="utf-8") == PY_CORE


def test_snapshot_refuses_to_mix_with_stale_copy(tmp_path):
    origin = _make_repo(tmp_path)
    raw = tmp_path / "raw" / "code"
    snapshot_repo(origin, raw)

    with pytest.raises(FileExistsError):
        snapshot_repo(origin, raw)
    again = snapshot_repo(origin, raw, force=True)
    assert "pkg/core.py" in again.files


def test_graph_nodes_and_symbols_are_exact(tmp_path):
    origin = _make_repo(tmp_path)
    graph = extract_codegraph(origin, "raw/code/fixture")

    files = {n.id for n in graph.nodes if n.kind == "file"}
    assert "raw/code/fixture/pkg/core.py" in files
    assert "raw/code/fixture/logo.png" not in files  # binary: never a node
    assert "raw/code/fixture/broken.py" in files  # unparseable: still a file

    engine = next(n for n in graph.nodes if n.id.endswith("pkg/core.py#Engine"))
    assert (engine.kind, engine.lang, engine.line) == ("class", "python", 9)
    assert engine.doc == "Runs the pipeline."

    start = next(n for n in graph.nodes if n.id.endswith("pkg/core.py#Engine.start"))
    assert (start.kind, start.line) == ("function", 12)

    run_fn = next(n for n in graph.nodes if n.id.endswith("pkg/core.py#run"))
    assert run_fn.kind == "function"

    core_file = node_by_id(graph, "pkg/core.py")[0]
    assert core_file.doc == "Core logic used by the CLI."
    assert any(n.id.endswith("pkg/core.py#Engine") for n in graph.nodes)


def test_edges_are_exact_imports_and_defines(tmp_path):
    origin = _make_repo(tmp_path)
    graph = extract_codegraph(origin, "raw/code/fixture")
    edges = {(e.src, e.dst, e.kind) for e in graph.edges}

    core = "raw/code/fixture/pkg/core.py"
    util = "raw/code/fixture/pkg/util.py"
    base = "raw/code/fixture/pkg/base.py"
    entry = "raw/code/fixture/entry.py"

    # defines: file -> its own symbols
    assert (core, f"{core}#Engine", "defines") in edges
    assert (core, f"{core}#run", "defines") in edges

    # imports: relative-import chain resolved through the module map
    assert (core, util, "imports") in edges  # from .util import helper
    assert (util, base, "imports") in edges  # from .base import ROOT
    assert (entry, core, "imports") in edges  # from pkg.core import Engine, run

    # stdlib imports are external: no edge, not a guess
    cross = [e for e in edges if e[2] == "imports"]
    assert not any("json" in e[1] or "os" in e[1] for e in cross)
    # entry.py imports Engine AND run in one statement: exactly one edge
    assert len([e for e in cross if e[0] == entry]) == 1


def test_src_layout_resolves_through_package_suffix(tmp_path):
    origin = tmp_path / "slrepo"
    (origin / "src" / "app").mkdir(parents=True)
    (origin / "src" / "app" / "main.py").write_text(
        "from app.lib import thing\n", encoding="utf-8"
    )
    (origin / "src" / "app" / "lib.py").write_text("thing = 1\n", encoding="utf-8")
    graph = extract_codegraph(origin, "raw/code/slrepo")
    edges = {(e.src, e.dst) for e in graph.edges if e.kind == "imports"}
    assert ("raw/code/slrepo/src/app/main.py", "raw/code/slrepo/src/app/lib.py") in edges


def test_rebuild_fills_code_tables_from_raw(repo, db):

    origin = _make_repo(repo.root.parent, name="snaprepo")
    snapshot_repo(origin, repo.layout.raw / "code")
    db.rebuild(repo)

    graph = db.code_graph("raw/code/snaprepo")
    assert any(n["name"] == "pkg/core.py" for n in graph["nodes"])
    assert any(n["name"] == "Engine" for n in graph["nodes"] if n["kind"] == "class")
    imported = {e["dst"] for e in graph["edges"] if e["kind"] == "imports"}
    assert "raw/code/snaprepo/pkg/util.py" in imported

    # Rebuild is destructive and total: no duplicate rows accumulate.
    db.rebuild(repo)
    again = db.code_graph("raw/code/snaprepo")
    assert len(again["nodes"]) == len(graph["nodes"])
    assert len(again["edges"]) == len(graph["edges"])


def test_code_symbol_lookup(repo, db):
    origin = _make_repo(repo.root.parent, name="symrepo")
    snapshot_repo(origin, repo.layout.raw / "code")
    db.rebuild(repo)

    hits = db.code_symbol("Engine")
    assert [h for h in hits if h["name"] == "Engine" and h["kind"] == "class"]

    # Pages and the codegraph are independent: a rebuild with wiki pages still
    # keeps code rows, and indexing pages never touches code tables.
    write_page(
        repo,
        "concept/x",
        title="X",
        body="See [[entity/y]].\n",
        sources=["raw/code/symrepo/pkg/core.py#L1"],
    )
    db.index_page(repo, repo.read_page("concept/x"))
    assert db.code_symbol("Engine")


def test_index_codegraph_replaces_previous_rows(repo, db):
    from iwiki.codegraph import CodeNode

    origin = _make_repo(repo.root.parent, name="replrepo")
    snapshot_repo(origin, repo.layout.raw / "code")
    db.rebuild(repo)
    before = len(db.code_graph("raw/code/replrepo")["nodes"])

    replacement = CodeGraph(
        nodes=[CodeNode(id="raw/code/replrepo/only.py", kind="file", name="only.py")],
        edges=[],
    )
    db.index_codegraph("raw/code/replrepo", replacement)
    graph = db.code_graph("raw/code/replrepo")
    assert [n["name"] for n in graph["nodes"]] == ["only.py"]
    assert before > 1
