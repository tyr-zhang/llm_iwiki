"""The codegraph: snapshots, deterministic extraction, derived.db integration.

Everything here is offline and exact: the graph comes from ``ast.parse`` over
a hand-written fixture repo, and the assertions name real nodes and edges —
a test of the extractor must not itself depend on a parser behaving vaguely.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from helpers import write_page, write_raw
from iwiki.agentlib.provider import (
    FakeModelProvider,
    fake_run_config,
    json_turn,
    text_turn,
    tool_turn,
)
from iwiki.codegraph import CodeGraph, extract_codegraph, snapshot_repo
from iwiki.context import AutoApproveGate
from iwiki.normalize import locate_repo, normalize_repo
from iwiki.pipelines.ingest import IngestPipeline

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


# --------------------------------------------------------------------------- #
# normalize_repo: snapshot, manifest, digest, cache semantics
# --------------------------------------------------------------------------- #


def test_normalize_repo_snapshot_manifest_and_digest(tmp_path, config):
    origin = _make_repo(tmp_path, name="cacherepo")
    result, graph = normalize_repo(origin, config)

    assert result.raw_rel == "raw/code/cacherepo"
    assert result.record.media_type == "code"
    assert result.record.category == "code"
    assert result.cached is False
    assert result.record.original_path == str(origin.resolve())

    # The digest is the codegraph in prose: files, symbols with real lines,
    # and the resolved import edges.
    assert "pkg/core.py" in result.digest
    assert "`Engine`:class(L9)" in result.digest
    assert "pkg/core.py` → `pkg/util.py" in result.digest
    assert len(graph.nodes) > 6

    # Unchanged origin re-normalizes at zero cost, digest still rendered.
    again, _ = normalize_repo(origin, config)
    assert again.cached is True
    assert again.digest is not None

    # Changed content at the same origin: snapshot replaced, like a PDF.
    (origin / "pkg" / "extra.py").write_text("x = 1\n", encoding="utf-8")
    changed, _ = normalize_repo(origin, config)
    assert changed.cached is False
    assert (config.layout.raw / "code" / "cacherepo" / "pkg" / "extra.py").is_file()

    # A different origin under the same snapshot name is refused without force.
    other = _make_repo(tmp_path / "elsewhere", name="cacherepo")
    with pytest.raises(FileExistsError):
        normalize_repo(other, config)
    forced, _ = normalize_repo(other, config, force=True)
    assert forced.record.original_path == str(other.resolve())


def test_locate_repo_needs_git_marker_or_code_files(tmp_path, config):
    git_repo = _make_repo(tmp_path, name="marked")  # _make_repo already adds .git/
    assert locate_repo(str(git_repo), config) == git_repo

    bare_code = tmp_path / "barecode"
    bare_code.mkdir()
    (bare_code / "main.py").write_text("x = 1\n", encoding="utf-8")
    assert locate_repo(str(bare_code), config) == bare_code

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "paper.pdf").write_bytes(b"%PDF fake")
    assert locate_repo(str(docs), config) is None

    assert locate_repo(str(tmp_path / "missing"), config) is None


# --------------------------------------------------------------------------- #
# Ingest wiring: a repository goes through the real pipeline
# --------------------------------------------------------------------------- #

REPO_RESEARCH = """## 调研记录

读了 raw/code/fixture 的 codegraph 摘要,并用 read_raw 核对了 pkg/core.py 全文。

- 该源是一个 Python 包:core.Engine 是核心执行器,util.helper 是共享助手,
  依赖方向 core → util → base(codegraph import 边给出)。
- 需要新建 source/fixture 与 entity/pkg-core。
- 证据:Engine 定义于 pkg/core.py L9-L13;run 定义于 L16-L17。
"""


def _repo_plan(name="fixture"):
    return {
        "source_slug": f"source/{name}",
        "source_title": name,
        "source_summary": "一个用于测试的 Python 包。",
        "entities": [
            {
                "slug": "entity/pkg-core",
                "type": "entity",
                "action": "create",
                "rationale": "核心模块。",
                "target_sections": [],
                "evidence": [f"raw/code/{name}/pkg/core.py#L9-L13"],
                "title": "pkg.core",
                "merge_from": [],
            }
        ],
        "concepts": [],
        "syntheses": [],
        "links": [{"src": f"source/{name}", "dst": "entity/pkg-core", "kind": "mentions"}],
        "contradictions": [],
        "needs_human": [],
    }


SOURCE_BODY = (
    "一个用于测试的 Python 包:core 依赖 util,util 依赖 base。\n\n"
    "## 核心内容\n\n"
    "入口是 [[entity/pkg-core|pkg.core]] 的 Engine。\n"
)
ENTITY_BODY = (
    "`pkg.core` 定义了 Engine 与 run。\n\n"
    "## 职责\n\n"
    "Engine 启动流水线(证据 pkg/core.py L9-L13,出自 [[source/fixture|fixture]])。\n"
)


def _repo_script(name="fixture"):
    source_body = SOURCE_BODY.replace("source/fixture", f"source/{name}")
    entity_body = ENTITY_BODY.replace("[[source/fixture|fixture]]", f"[[source/{name}|{name}]]")
    plan = _repo_plan(name)
    scripts = {
        "hy4": [
            tool_turn(("read_raw", {"path": "raw/code/fixture/pkg/core.py"})),
            text_turn(REPO_RESEARCH),
            json_turn(plan),
        ]
    }
    routes = {
        f"这一个页面:`source/{name}`": [
            tool_turn(_repo_upsert(f"source/{name}", name, source_body, name=name)),
            text_turn(f"source/{name}: 已写入。"),
        ],
        "这一个页面:`entity/pkg-core`": [
            tool_turn(_repo_upsert("entity/pkg-core", "pkg.core", entity_body, name=name)),
            text_turn("entity/pkg-core: 已写入。"),
        ],
    }
    return scripts, routes


def _repo_upsert(slug, title, body, name="fixture"):
    return (
        "upsert_page",
        {
            "slug": slug,
            "title": title,
            "body": body,
            "sources": [f"raw/code/{name}/pkg/core.py#L9-L13"],
            "reason": "测试写入",
        },
    )


async def test_ingest_repo_end_to_end(config, seeded, db, tmp_path):
    origin = _make_repo(tmp_path, name="fixture")
    scripts, routes = _repo_script("fixture")
    provider = FakeModelProvider(scripts, routes=routes)
    pipeline = IngestPipeline(config, repo=seeded, db=db, run_config=fake_run_config(provider))

    outcome = await pipeline.run(str(origin), approval=AutoApproveGate())

    assert outcome.status == "merged", outcome.notes
    assert set(outcome.created) == {"source/fixture", "entity/pkg-core"}

    # The snapshot landed in L1 and the graph is indexed in the derived db.
    assert (config.layout.raw / "code" / "fixture" / "pkg" / "core.py").is_file()
    graph = db.code_graph("raw/code/fixture")
    assert any(node["name"] == "Engine" for node in graph["nodes"])

    # Code anchors are mechanically verified like any other source.
    page = seeded.read_page("entity/pkg-core")
    assert page.frontmatter.sources == ["raw/code/fixture/pkg/core.py#L9-L13"]

    # The analyst's task carried the digest, not a file body.
    task = pipeline._analyze_task(outcome_digest_stub(config, origin))
    assert "代码仓库摘要" in task
    assert "Engine" in task


def outcome_digest_stub(config, origin):
    """A NormalizeResult as the pipeline would hold it mid-run."""
    from iwiki.normalize import normalize_repo

    normalized, _ = normalize_repo(origin, config)
    return normalized


async def test_ingest_unchanged_repo_is_skipped(config, seeded, db, tmp_path):
    origin = _make_repo(tmp_path, name="skiprepo")
    scripts, routes = _repo_script("skiprepo")
    first_provider = FakeModelProvider(scripts, routes=routes)
    pipeline = IngestPipeline(
        config, repo=seeded, db=db, run_config=fake_run_config(first_provider)
    )
    first = await pipeline.run(str(origin), approval=AutoApproveGate())
    assert first.status == "merged", first.notes

    empty = IngestPipeline(
        config, repo=seeded, db=db, run_config=fake_run_config(FakeModelProvider({}, routes={}))
    )
    second = await empty.run(str(origin), approval=AutoApproveGate())
    assert second.status == "skipped"
    assert any("source unchanged since last ingest" in note for note in second.notes)


# --------------------------------------------------------------------------- #
# Query wiring: the librarian navigates the codegraph
# --------------------------------------------------------------------------- #

REPO_QUERY_NOTES = """## 答案

Engine 是 fixture 包的核心执行器,由 pkg/core.py 定义,entry.py 引用它。

## 引用

- page: source/qrepo
  raw_anchor: raw/code/qrepo/pkg/core.py#L9-L13
  quote: class Engine:

## 置信度

high

## 缺口

(无)

## 值得归档

no
"""


async def test_query_navigates_codegraph_and_cites_code(config, seeded, db, tmp_path):
    origin = _make_repo(tmp_path, name="qrepo")
    snapshot_repo(origin, seeded.layout.raw / "code")
    write_page(
        seeded,
        "source/qrepo",
        title="qrepo",
        body="测试仓库的源页。\n",
        sources=["raw/code/qrepo/pkg/core.py#L9-L13"],
    )
    db.rebuild(seeded)

    provider = FakeModelProvider(
        {
            "hy4": [
                tool_turn(("code_graph", {"target": "Engine"})),
                text_turn(REPO_QUERY_NOTES),
            ]
        }
    )
    from iwiki.pipelines.query import QueryPipeline

    pipeline = QueryPipeline(config, repo=seeded, db=db, run_config=fake_run_config(provider))
    outcome = await pipeline.run("Engine 是做什么的?")

    assert outcome.ok, outcome.error
    assert outcome.answer.citations[0].page == "source/qrepo"
    assert outcome.answer.citations[0].raw_anchor == "raw/code/qrepo/pkg/core.py#L9-L13"

    # The librarian was offered the tool; the scripted call executed the real
    # one against the rebuilt graph (a raise would have failed the run).
    assert "code_graph" in provider.model("hy4").all_offered_tools()

    # db-level checks of what the tool reads.
    hits = db.code_symbol("Engine")
    assert hits and hits[0]["kind"] == "class"
    neighbors = db.code_neighbors("raw/code/qrepo/pkg/core.py")
    kinds = {(n["src"], n["dst"], n["kind"]) for n in neighbors}
    assert any(kind == "imports" for _, _, kind in kinds)
    children = db.code_children("raw/code/qrepo/pkg/core.py")
    assert {child["name"] for child in children} >= {"Engine", "Engine.start", "run"}


# --------------------------------------------------------------------------- #
# Withdrawal and the source library treat a snapshot as one unit
# --------------------------------------------------------------------------- #

async def test_repo_withdrawal_drafts_sole_pages_and_gates_reingest(config, seeded, db, tmp_path):
    origin = _make_repo(tmp_path, name="wdrepo")
    normalize_repo(origin, config)  # real flow: snapshot + manifest record
    write_page(
        seeded,
        "source/wdrepo",
        title="wdrepo",
        body="只引用这个仓库。\n",
        sources=["raw/code/wdrepo/pkg/core.py#L9-L13"],
    )
    write_page(
        seeded,
        "concept/shared-page",
        title="共享页",
        body="同时引用文件源和仓库。\n",
        sources=["raw/code/wdrepo/pkg/core.py#L9-L13", "raw/docs/shared.md#L1"],
    )
    write_raw(seeded, "docs/shared.md", "共享支撑\n")
    db.rebuild(seeded)

    # The source library folds the snapshot's files into one entry.
    from iwiki.web.app import create_app

    app = create_app(config, cors=False)
    app.state.repo = seeded
    app.state.db = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
        library = (await http.get("/api/sources")).json()["sources"]
        repo_entries = [entry for entry in library if entry["path"] == "raw/code/wdrepo"]
        assert len(repo_entries) == 1
        file_entries = [entry for entry in library if "/pkg/" in entry["path"]]
        assert file_entries == []

        preview = (
            await http.post("/api/sources/withdraw/preview", json={"path": "raw/code/wdrepo"})
        ).json()
        assert {page["slug"] for page in preview["sole_pages"]} == {"source/wdrepo"}
        assert {page["slug"] for page in preview["shared_pages"]} == {"concept/shared-page"}

        withdrawn = (
            await http.post("/api/sources/withdraw", json={"path": "raw/code/wdrepo"})
        ).json()
        assert withdrawn["affected"] == ["source/wdrepo"]

    # The snapshot's files stay on disk — withdrawal is a status record.
    assert (seeded.layout.raw / "code" / "wdrepo" / "pkg" / "core.py").is_file()
    assert seeded.read_page("source/wdrepo").frontmatter.status == "draft"
    assert seeded.read_page("concept/shared-page").frontmatter.status == "active"

    # Re-ingest of the withdrawn repository is refused without --force.
    scripts, routes = _repo_script("wdrepo")
    pipeline = IngestPipeline(
        config, repo=seeded, db=db,
        run_config=fake_run_config(FakeModelProvider(scripts, routes=routes)),
    )
    outcome = await pipeline.run(str(origin), approval=AutoApproveGate())
    assert outcome.status == "skipped"
    assert any("withdrawn" in note for note in outcome.notes)


def test_renormalize_via_snapshot_path_registers_in_place(tmp_path, config):
    """The workbench flow: preview returns the snapshot path, ingest re-runs
    normalize_repo with it. The snapshot is the final home — no re-copy, no
    name-collision refusal."""
    origin = _make_repo(tmp_path, name="inplace")
    first, _ = normalize_repo(origin, config)
    assert first.raw_rel == "raw/code/inplace"

    snapshot = config.root / "raw/code/inplace"
    again, _ = normalize_repo(snapshot, config)
    assert again.cached is True
    assert again.raw_rel == "raw/code/inplace"
    assert again.record.original_path == str(origin.resolve())

    # A human edits the snapshot in place (raw/ is theirs): the record must
    # tell the truth about the new bytes, and the origin stays recorded.
    (snapshot / "pkg" / "extra.py").write_text("x = 1\n", encoding="utf-8")
    edited, _ = normalize_repo(snapshot, config)
    assert edited.cached is False
    assert edited.record.original_path == str(origin.resolve())
    assert (snapshot / "pkg" / "extra.py").is_file()
    import json

    manifest_lines = config.layout.manifest.read_text(encoding="utf-8").splitlines()
    manifest = {r["path"]: r for r in (json.loads(line) for line in manifest_lines if line.strip())}
    assert manifest["raw/code/inplace"]["notes"][-1] == \
        "registered in place (snapshot already under raw/code/)"
