"""FastAPI application — the endpoints of design §7.5.

The web app is a thin shell over the same pipelines the CLI drives. Nothing
here knows how to ingest or lint; it starts a pipeline, streams its events, and
resolves its approval gate. That keeps one implementation of the rules: a
guardrail cannot be true on the command line and false in the browser.

Writes serialize on the repo lock, so the web app and a CLI session running at
the same time cannot interleave commits (design §5.3).
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Body, FastAPI, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from iwiki.agentlib.tracing import install_tracing, list_traces, read_trace
from iwiki.config import IwikiConfig
from iwiki.context import ApprovalDecision
from iwiki.db.embed import build_embedder
from iwiki.db.index import DerivedDB
from iwiki.markdown import MarkdownError
from iwiki.paths import PathViolation, relative_to_root
from iwiki.pipelines.ingest import IngestPipeline
from iwiki.pipelines.lint import LintPipeline
from iwiki.pipelines.query import QueryPipeline, archive_answer
from iwiki.repo import GitError, WikiRepo
from iwiki.taskqueue import LockTimeout, RepoLock, StaleWriteError
from iwiki.web.runs import RunRegistry
from iwiki.web.sse import sse_response

__all__ = ["create_app"]


# --------------------------------------------------------------------------- #
# Request bodies
# --------------------------------------------------------------------------- #


class IngestRequest(BaseModel):
    source: str = Field(description="Repo-relative raw path, or an http(s) URL.")
    is_url: bool = False
    category: str | None = None
    force: bool = False
    skip_screen: bool = False
    auto_merge: bool = False
    """Defaults to False in the web app: the whole point of the diff review
    screen is that a human sees the change before it reaches main."""


class ApproveRequest(BaseModel):
    approved: bool = True
    approved_pages: list[str] | None = None
    rejected_pages: list[str] = Field(default_factory=list)
    note: str = ""


class QueryRequest(BaseModel):
    question: str
    session_id: str | None = None


class ArchiveRequest(BaseModel):
    slug: str
    title: str


class LintRequest(BaseModel):
    semantic: bool = True
    categories: list[str] | None = None


class FixRequest(BaseModel):
    finding_ids: list[str] = Field(default_factory=list)
    mode: str = "auto"


class PageEdit(BaseModel):
    body: str
    frontmatter: dict[str, Any] = Field(default_factory=dict)
    content_hash: str = Field(description="The hash the edit was based on (optimistic lock).")
    message: str = ""


class ContradictionResolution(BaseModel):
    status: str = "resolved"
    note: str = ""


class SettingsModelsBody(BaseModel):
    """The models section of a settings update.

    ``extra="forbid"`` everywhere in the settings request chain: a typo'd key
    must be a 422, not a silently ignored setting the user believes is applied.
    """

    model_config = ConfigDict(extra="forbid")

    analyst: str | None = Field(default=None, min_length=1)
    editor: str | None = Field(default=None, min_length=1)
    linter: str | None = Field(default=None, min_length=1)
    librarian: str | None = Field(default=None, min_length=1)
    injection: str | None = Field(default=None, min_length=1)
    api: Literal["auto", "responses", "chat_completions"] | None = None
    analyst_reasoning: Literal["minimal", "low", "medium", "high"] | None = None
    editor_reasoning: Literal["minimal", "low", "medium", "high"] | None = None
    librarian_reasoning: Literal["minimal", "low", "medium", "high"] | None = None
    max_output_tokens: int | None = Field(default=None, gt=0)
    price_in_per_mtok: dict[str, float] | None = None
    price_out_per_mtok: dict[str, float] | None = None


class SettingsRetrievalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_pages_per_query: int | None = Field(default=None, gt=0)
    max_hops: int | None = Field(default=None, ge=0)
    fts_candidates: int | None = Field(default=None, gt=0)
    semantic_candidates: int | None = Field(default=None, ge=0)
    hierarchical_index_threshold: int | None = Field(default=None, gt=0)
    answer_style: Literal["concise", "thorough"] | None = None


class SettingsUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: SettingsModelsBody | None = None
    retrieval: SettingsRetrievalBody | None = None
    language: str | None = Field(default=None, min_length=1)


class CredentialSetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    value: str = Field(min_length=1)


# --------------------------------------------------------------------------- #
# Application
# --------------------------------------------------------------------------- #


def create_app(
    config: IwikiConfig,
    *,
    run_config: Any = None,
    cors: bool = True,
    token: str | None = None,
) -> FastAPI:
    """Build the app for one knowledge base.

    ``token`` is required whenever the server is reachable beyond loopback.
    Source material and traces are the user's private content; exposing them
    to the local network without a credential is not a default we ship.
    """
    app = FastAPI(
        title="iwiki",
        description="由智能体持续编译和维护的知识库",
        version="0.1.0",
    )
    if token:
        _install_token_guard(app, token)
    if cors:
        # The Vite dev server runs on another port during development.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    repo = WikiRepo(config)
    db = DerivedDB(
        config,
        embedder=build_embedder(
            config.embedding, api_key=config.api_key, base_url=config.base_url
        ),
    )
    registry = RunRegistry()
    lock = RepoLock(config)
    install_tracing(config.layout.runs)

    app.state.config = config
    app.state.repo = repo
    app.state.db = db
    app.state.registry = registry

    # ------------------------------------------------------------------ #
    # Sources and ingest
    # ------------------------------------------------------------------ #

    @app.post("/api/sources")
    async def upload_source(file: UploadFile) -> dict[str, Any]:
        """Accept an uploaded file into ``raw/`` without converting it yet.

        Normalization is deliberately a separate step so the Ingest workbench
        can preview the converted Markdown *before* any model call — the point
        where a human can still fix a bad extraction for free (design §7.3 ①).

        An upload never overwrites a different source under the same name:
        every citation anchored to ``raw/<name>#L…`` would keep "resolving"
        while silently quoting different content — the one corruption the
        mechanical check cannot catch. Identical bytes are a no-op; different
        bytes land under the content-hash name ``src-<hash>``, the same
        convention ``_base_name`` uses for unreadable filenames.
        """
        name = Path(file.filename or "upload").name
        try:
            target = _safe_raw_path(config, name)
        except PathViolation as exc:
            raise HTTPException(400, str(exc)) from exc

        from iwiki.normalize.manifest import sha256_file

        def write() -> dict[str, Any]:
            # Hash while streaming: one pass, whatever the file size. Stage in
            # a temp file so a failed upload never leaves a partial source.
            digest = hashlib.sha256()
            with tempfile.NamedTemporaryFile(delete=False) as staging:
                staging_path = Path(staging.name)
                while chunk := file.file.read(1024 * 1024):
                    digest.update(chunk)
                    staging.write(chunk)

            destination = target
            note: str | None = None
            if target.exists():
                if sha256_file(target) == digest.hexdigest():
                    return {
                        "source_id": relative_to_root(config.root, target),
                        "bytes": target.stat().st_size,
                        "note": "内容与已有素材完全相同，未重复写入。",
                    }
                destination = target.with_name(f"src-{digest.hexdigest()[:10]}{target.suffix}")
                note = (
                    f"raw/ 中已有同名但内容不同的素材 —— 为保护它的引用锚点，"
                    f"本次上传保存为 {destination.name}。"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.move(staging_path, destination)
            finally:
                # After the move the staging path is gone; before it, this is
                # what keeps a failed upload from littering the temp directory.
                staging_path.unlink(missing_ok=True)

            return {
                "source_id": relative_to_root(config.root, destination),
                "bytes": destination.stat().st_size,
                "note": note,
            }

        # Copy and hash off the event loop: a large upload must not stall
        # every other connected client's SSE stream while bytes are moving.
        return await run_in_threadpool(write)

    @app.post("/api/sources/normalize")
    async def normalize_preview(
        source: Annotated[str, Body(embed=True)],
        is_url: Annotated[bool, Body(embed=True)] = False,
    ) -> dict[str, Any]:
        """Convert a source and return the Markdown for review. No LLM involved."""
        from iwiki.normalize import (
    ConversionError,
    locate_repo,
    normalize_repo,
    normalize_source,
    normalize_url,
)

        try:
            if not is_url and (repo_path := locate_repo(source, config)) is not None:
                # Snapshot + AST parse are seconds of synchronous work — off
                # the event loop, or every SSE stream the server holds stalls
                # until the graph is built. The sqlite write stays on the
                # calling thread.
                result, graph = await run_in_threadpool(normalize_repo, repo_path, config)
                db.index_codegraph(result.raw_rel, graph)
            elif is_url:
                # PDF/HTML extraction is seconds of synchronous CPU —
                # pymupdf4llm reads the whole document. Same reasoning.
                result = await run_in_threadpool(normalize_url, source, config)
            else:
                result = await run_in_threadpool(normalize_source, source, config)
        except ConversionError as exc:
            raise HTTPException(400, str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(409, str(exc)) from exc
        text = (
            result.digest
            if result.digest is not None
            else result.markdown_path.read_text(encoding="utf-8")
        )
        return {
            "path": result.raw_rel,
            "title": result.record.title,
            "lines": result.record.lines,
            "cached": result.cached,
            "normalizer": result.record.normalizer,
            "notes": result.notes,
            "markdown": text[:200_000],
        }

    @app.post("/api/ingest")
    async def start_ingest(request: IngestRequest) -> dict[str, Any]:
        """Start an ingest. Returns immediately; follow progress over SSE."""
        run_id = f"ingest-{datetime.now(UTC):%Y%m%d-%H%M%S}-{len(registry.list()):03d}"
        state = registry.create(run_id, "ingest")
        pipeline = IngestPipeline(config, repo=repo, db=db, run_config=run_config)

        async def execute() -> None:
            try:
                with lock.held(timeout_s=600):
                    outcome = await pipeline.run(
                        request.source,
                        approval=state.gate,
                        run_id=run_id,
                        force=request.force,
                        category=request.category,
                        is_url=request.is_url,
                        auto_merge=request.auto_merge,
                        skip_screen=request.skip_screen,
                        on_event=state.stream.emit,
                    )
            except LockTimeout as exc:
                state.finish(status="failed", error=f"another writer holds the repo: {exc}")
            except Exception as exc:
                state.finish(status="failed", error=f"{type(exc).__name__}: {exc}")
            else:
                state.finish(status=outcome.status, result=outcome)

        state.task = asyncio.create_task(execute())
        return {"run_id": run_id, "status": "running"}

    @app.get("/api/ingest/{run_id}/events")
    async def ingest_events(run_id: str) -> StreamingResponse:
        state = _require_run(registry, run_id)
        return StreamingResponse(
            sse_response(state.stream),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/ingest/{run_id}")
    async def ingest_status(run_id: str) -> dict[str, Any]:
        state = _require_run(registry, run_id)
        payload = state.summary()
        if state.gate.plan is not None:
            payload["plan"] = state.gate.plan.model_dump()
            payload["approval_reasons"] = state.gate.reasons
        if state.result is not None:
            payload["outcome"] = _outcome_json(state.result)
        return payload

    @app.post("/api/ingest/{run_id}/approve")
    async def approve_ingest(run_id: str, request: ApproveRequest) -> dict[str, Any]:
        """Resolve a plan waiting at the approval gate."""
        state = _require_run(registry, run_id)
        if not state.awaiting_approval:
            raise HTTPException(409, "this run is not waiting for approval")
        decision = ApprovalDecision(
            approved=request.approved,
            approved_slugs=(
                frozenset(request.approved_pages) if request.approved_pages is not None else None
            ),
            rejected_slugs=frozenset(request.rejected_pages),
            note=request.note,
            decided_by="web",
        )
        state.gate.resolve(decision)
        return {"run_id": run_id, "approved": request.approved}

    @app.get("/api/ingest/{run_id}/diff")
    async def ingest_diff(run_id: str) -> dict[str, Any]:
        """Unified diff of an ingest branch against main — the review surface."""
        state = _require_run(registry, run_id)
        branch = getattr(state.result, "branch", None)
        if not branch:
            raise HTTPException(404, "this run has no review branch")
        return {
            "branch": branch,
            "base": "main",
            "files": [
                line
                for line in repo.diff_between("main", branch, name_only=True).splitlines()
                if line
            ],
            "diff": repo.diff_between("main", branch),
        }

    @app.post("/api/ingest/{run_id}/merge")
    async def merge_ingest(run_id: str) -> dict[str, Any]:
        state = _require_run(registry, run_id)
        branch = getattr(state.result, "branch", None)
        if not branch:
            raise HTTPException(404, "this run has no review branch")
        try:
            with lock.held():
                sha = repo.merge(branch, into="main", message=f"merge {branch}")
                repo.delete_branch(branch)
        except (GitError, LockTimeout) as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"merged": True, "commit": sha}

    @app.post("/api/ingest/{run_id}/discard")
    async def discard_ingest(run_id: str) -> dict[str, Any]:
        """Throw away an ingest branch. Nothing reaches main."""
        state = _require_run(registry, run_id)
        branch = getattr(state.result, "branch", None)
        if not branch:
            raise HTTPException(404, "this run has no review branch")
        with lock.held():
            repo.checkout("main")
            repo.delete_branch(branch)
            db.rebuild(repo)
        return {"discarded": True, "branch": branch}

    # ------------------------------------------------------------------ #
    # Query
    # ------------------------------------------------------------------ #

    @app.post("/api/query")
    async def start_query(request: QueryRequest) -> dict[str, Any]:
        run_id = f"query-{datetime.now(UTC):%Y%m%d-%H%M%S}-{len(registry.list()):03d}"
        state = registry.create(run_id, "query")
        pipeline = QueryPipeline(config, repo=repo, db=db, run_config=run_config)

        async def execute() -> None:
            try:
                # Queries do not write, so they do not take the repo lock.
                outcome = await pipeline.run(
                    request.question, run_id=run_id, on_event=state.stream.emit
                )
            except Exception as exc:
                state.finish(status="failed", error=f"{type(exc).__name__}: {exc}")
            else:
                state.stream.emit("answer", _answer_json(outcome))
                state.finish(status=outcome.status, result=outcome)

        state.task = asyncio.create_task(execute())
        return {"run_id": run_id, "status": "running"}

    @app.get("/api/query/{run_id}/events")
    async def query_events(run_id: str) -> StreamingResponse:
        state = _require_run(registry, run_id)
        return StreamingResponse(
            sse_response(state.stream),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/query/{run_id}")
    async def query_status(run_id: str) -> dict[str, Any]:
        state = _require_run(registry, run_id)
        payload = state.summary()
        if state.result is not None:
            payload.update(_answer_json(state.result))
        return payload

    @app.post("/api/query/{run_id}/archive")
    async def archive_query(run_id: str, request: ArchiveRequest) -> dict[str, Any]:
        """Write an answer back as a synthesis page. Human-triggered only."""
        state = _require_run(registry, run_id)
        if state.result is None:
            raise HTTPException(409, "this query has no answer yet")
        try:
            with lock.held():
                slug = archive_answer(
                    state.result,
                    config,
                    slug=request.slug,
                    title=request.title,
                    repo=repo,
                    db=db,
                    decided_by="web",
                )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"archived": slug}

    # ------------------------------------------------------------------ #
    # Lint
    # ------------------------------------------------------------------ #

    @app.post("/api/lint/run")
    async def start_lint(request: LintRequest) -> dict[str, Any]:
        """Start a lint pass. Returns immediately; follow progress over SSE.

        The semantic pass is one agent run per category — minutes on a real
        base — so it belongs in the run registry like ingest and query, not in
        a request the browser has to hold open blind.
        """
        run_id = f"lint-{datetime.now(UTC):%Y%m%d-%H%M%S}-{len(registry.list()):03d}"
        state = registry.create(run_id, "lint")
        pipeline = LintPipeline(config, repo=repo, db=db, run_config=run_config)

        async def execute() -> None:
            try:
                outcome = await pipeline.run(
                    semantic=request.semantic,
                    categories=request.categories,
                    run_id=run_id,
                    on_event=state.stream.emit,
                )
            except Exception as exc:
                state.finish(status="failed", error=f"{type(exc).__name__}: {exc}")
            else:
                # Whitelisted fixes apply to the last completed pass.
                app.state.last_lint = outcome
                state.finish(status=outcome.status, result=outcome)

        state.task = asyncio.create_task(execute())
        return {"run_id": run_id, "status": "running"}

    @app.get("/api/lint/{run_id}/events")
    async def lint_events(run_id: str) -> StreamingResponse:
        state = _require_run(registry, run_id)
        return StreamingResponse(
            sse_response(state.stream),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/lint/{run_id}")
    async def lint_status(run_id: str) -> dict[str, Any]:
        state = _require_run(registry, run_id)
        payload = state.summary()
        if state.result is not None:
            outcome = state.result
            payload.update(
                {
                    "findings": [
                        {**finding.model_dump(), "id": finding.finding_id}
                        for finding in outcome.findings
                    ],
                    "health": outcome.health.model_dump(),
                    "recompile_queue": outcome.recompile_queue,
                    "cost_usd": outcome.cost_usd,
                    "duration_s": outcome.duration_s,
                }
            )
        return payload

    @app.post("/api/lint/fix")
    async def fix_lint(request: FixRequest) -> dict[str, Any]:
        outcome = getattr(app.state, "last_lint", None)
        if outcome is None:
            raise HTTPException(409, "run a lint pass first")
        wanted = set(request.finding_ids)
        selected = [
            finding
            for finding in outcome.findings
            if not wanted or finding.finding_id in wanted
        ]
        pipeline = LintPipeline(config, repo=repo, db=db, run_config=run_config)
        with lock.held():
            results = pipeline.apply_fixes(selected, mode=request.mode, decided_by="web")
        return {
            "results": [
                {
                    "check": result.check,
                    "slug": result.slug,
                    "applied": result.applied,
                    "detail": result.detail,
                }
                for result in results
            ],
            "applied": sum(1 for result in results if result.applied),
        }

    # ------------------------------------------------------------------ #
    # Pages
    # ------------------------------------------------------------------ #

    @app.get("/api/pages")
    async def list_pages(
        type: str | None = None, status: str | None = None, limit: int = 500
    ) -> dict[str, Any]:
        rows = db.list_pages(type=type, status=status, limit=limit)
        return {"pages": [dict(row) for row in rows], "total": db.page_count()}

    @app.get("/api/pages/{slug:path}")
    async def get_page(slug: str) -> dict[str, Any]:
        page = repo.try_read_page(slug)
        if page is None:
            raise HTTPException(404, f"no such page: {slug}")
        relative = relative_to_root(repo.root, page.path)
        return {
            "slug": page.slug,
            "title": page.title,
            "type": page.type,
            "frontmatter": page.raw_frontmatter,
            "body": page.body,
            "content_hash": page.content_hash,
            "links_out": [dict(row) for row in db.links_out(slug)],
            "links_in": [dict(row) for row in db.links_in(slug)],
            "sources": [
                {
                    "ref": str(ref),
                    "path": ref.path,
                    "anchor": ref.anchor,
                    "resolves": repo.anchor_resolves(ref.path, ref.anchor),
                }
                for ref in page.source_refs()
            ],
            "history": repo.file_history(relative),
            "path": relative,
        }

    @app.patch("/api/pages/{slug:path}")
    async def edit_page(slug: str, edit: PageEdit) -> dict[str, Any]:
        """Human edit, guarded by an optimistic lock on ``content_hash``.

        A stale write is refused rather than merged: silently losing someone's
        edit is worse than making them reload (design §5.3).
        """
        page = repo.try_read_page(slug)
        if page is None:
            raise HTTPException(404, f"no such page: {slug}")
        if page.content_hash != edit.content_hash:
            raise HTTPException(
                409,
                "this page changed since you loaded it. Reload and reapply your edit.",
            )
        try:
            with lock.held():
                updated = repo.write_page(
                    slug, {**page.raw_frontmatter, **edit.frontmatter}, edit.body
                )
                db.index_page(repo, updated)
                repo.commit(edit.message or f"human edit: {slug}")
        except (StaleWriteError, LockTimeout) as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"slug": slug, "content_hash": updated.content_hash}

    @app.get("/api/raw/{path:path}")
    async def read_raw_file(
        path: str, start: int | None = None, end: int | None = None
    ) -> dict[str, Any]:
        """Serve a raw source so a citation anchor can be clicked through to it."""
        try:
            text = repo.read_raw(path, start, end)
        except PathViolation as exc:
            raise HTTPException(400, str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"path": path, "start": start, "end": end, "text": text}

    # ------------------------------------------------------------------ #
    # Graph, inbox, health, cost, traces
    # ------------------------------------------------------------------ #

    @app.get("/api/sources")
    async def list_sources() -> dict[str, Any]:
        """The source library: every raw source, its ingest state, and what it supports.

        A code snapshot is one source, not one entry per file: every file
        under an active snapshot root is folded into the root's entry, since
        the manifest records (and citations treat) the repository as a unit.
        """
        manifest = repo.read_manifest()
        snapshot_roots = {
            path
            for path, record in manifest.items()
            if record.get("media_type") == "code" and (config.root / path).is_dir()
        }

        def under_root(raw_path: str) -> str | None:
            for root in snapshot_roots:
                if raw_path.startswith(root + "/"):
                    return root
            return None

        items: list[dict[str, Any]] = []
        emitted_roots: set[str] = set()
        for raw_path in repo.raw_sources():
            root = under_root(raw_path)
            if root is not None:
                if root in emitted_roots:
                    continue
                emitted_roots.add(root)
                record = manifest.get(root, {})
                supported = [dict(row) for row in db.pages_for_source_under(root)]
                path, title = root, record.get("title") or root.rsplit("/", 1)[-1]
            else:
                record = manifest.get(raw_path, {})
                supported = [dict(row) for row in db.pages_for_source(raw_path)]
                path, title = raw_path, record.get("title") or Path(raw_path).stem
            items.append(
                {
                    "path": path,
                    "title": title,
                    "status": record.get("status", "untracked"),
                    "sha256": record.get("sha256", ""),
                    "ingested_at": record.get("ingested_at"),
                    "pages": len(supported),
                    "supported_pages": supported,
                    "quarantine_reason": record.get("quarantine_reason"),
                }
            )
        return {"sources": items}

    def _withdraw_target(raw_path: str) -> tuple[str, bool]:
        """Resolve a withdraw target to (manifest_key, is_snapshot_root).

        A code repository is withdrawn as one unit: the manifest record is the
        snapshot root and the affected pages cite files *under* it. The files
        themselves stay on disk in both cases — raw/ is human-owned and the
        withdrawal is a status record, not a deletion.
        """
        if repo.raw_exists(raw_path):
            return raw_path, False
        manifest = repo.read_manifest()
        if manifest.get(raw_path, {}).get("media_type") == "code" and (
            config.root / raw_path
        ).is_dir():
            return raw_path, True
        raise HTTPException(404, f"no such source: {raw_path}")

    @app.post("/api/sources/withdraw/preview")
    async def withdraw_preview(body: dict[str, str] = Body(...)) -> dict[str, Any]:
        """What withdrawing a source would change. Writes nothing."""
        raw_path, is_root = _withdraw_target(body.get("path", ""))
        if is_root:
            sole = [dict(row) for row in db.sole_sources_under(raw_path)]
            shared = [
                dict(row)
                for row in db.pages_for_source_under(raw_path)
                if row["slug"] not in {page["slug"] for page in sole}
            ]
        else:
            sole = [dict(row) for row in db.sole_sources(raw_path)]
            shared = [
                dict(row)
                for row in db.pages_for_source(raw_path)
                if row["slug"] not in {page["slug"] for page in sole}
            ]
        return {
            "path": raw_path,
            "sole_pages": sole,
            "shared_pages": shared,
            "default_action": "draft",
            "options": ["draft", "delete", "keep"],
        }

    @app.post("/api/sources/withdraw")
    async def withdraw_source(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Withdraw a source. One commit, reversible with git revert.

        Pages supported *only* by this source are handled per ``action``:
        ``draft`` (default) marks them so readers can see they are unsupported;
        ``delete`` removes them; ``keep`` changes nothing about them. Pages with
        other support are never touched. The raw file itself is removed from
        the manifest's active set by a status record, not by deleting history.
        """
        raw_path, is_root = _withdraw_target(str(body.get("path", "")))
        action = str(body.get("action", "draft"))
        if action not in {"draft", "delete", "keep"}:
            raise HTTPException(400, f"unknown action: {action}")

        sole = (
            db.sole_sources_under(raw_path) if is_root else db.sole_sources(raw_path)
        )
        affected: list[str] = []
        with lock.held():
            for row in sole:
                slug = row["slug"]
                if action == "keep":
                    continue
                if action == "delete":
                    repo.delete_page(slug)
                    db.remove_page(slug)
                else:
                    updated = repo.set_frontmatter(slug, {"status": "draft"})
                    db.index_page(repo, updated)
                affected.append(slug)

            repo.append_manifest(
                {"path": raw_path, "status": "withdrawn", "run_id": "web-withdraw"}
            )
            repo.append_log(
                f"## [{datetime.now(UTC):%Y-%m-%d}] withdraw | {raw_path}\n"
                f"- action: {action}\n"
                f"- affected: {', '.join(affected) or '(无)'}"
            )
            sha = repo.commit(f"withdraw: {raw_path} ({action})")
        return {"withdrawn": raw_path, "action": action, "affected": affected, "commit": sha}

    @app.get("/api/graph")
    async def graph(limit: int = 3000) -> dict[str, Any]:
        data = db.graph(limit=limit)
        return {"nodes": data.nodes, "edges": data.edges}

    @app.get("/api/code-graph")
    async def code_graph(limit: int = 3000) -> dict[str, Any]:
        """The codegraphs of every raw/code/ snapshot, for the graph view's code mode.

        Deterministic derived data (never a model): files, Python symbols, and
        exact defines/imports edges. A snapshot with no parseable code shows up
        as its file nodes only.
        """
        return db.code_graph(limit=limit)

    @app.get("/api/inbox")
    async def inbox() -> dict[str, Any]:
        """Everything waiting on a human decision (design §7.3 ③)."""
        items = []
        for path in repo.list_inbox():
            if path.name == "README.md":
                continue
            text = path.read_text(encoding="utf-8")
            from iwiki.markdown import split_frontmatter

            try:
                frontmatter, body = split_frontmatter(text)
            except MarkdownError:
                frontmatter, body = {}, text
            items.append(
                {
                    "name": path.name,
                    "kind": path.name.split("-", 1)[0],
                    "frontmatter": frontmatter,
                    "body": body,
                    "path": relative_to_root(repo.root, path),
                }
            )
        return {
            "items": items,
            "contradictions": [dict(row) for row in db.list_contradictions(status="open")],
        }

    @app.delete("/api/inbox/{name}")
    async def resolve_inbox_item(name: str) -> dict[str, Any]:
        """Clear an inbox item once a human has dealt with it."""
        try:
            path = _safe_inbox_path(config, name)
        except PathViolation as exc:
            raise HTTPException(400, str(exc)) from exc
        if not path.is_file():
            raise HTTPException(404, f"no such inbox item: {name}")
        with lock.held():
            path.unlink()
            db.rebuild(repo)
            repo.commit(f"inbox: resolve {name}")
        return {"resolved": name}

    @app.post("/api/contradictions/{identifier}/resolve")
    async def resolve_contradiction(
        identifier: str, request: ContradictionResolution
    ) -> dict[str, Any]:
        if not db.resolve_contradiction(identifier, by="web", status=request.status):
            raise HTTPException(404, f"no such contradiction: {identifier}")
        return {"resolved": identifier, "status": request.status}

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        metrics = db.health()
        return {
            "metrics": metrics.model_dump(),
            "targets": {
                key: {"value": value, "ok": ok} for key, (value, ok) in metrics.targets().items()
            },
            "history": db.health_history(),
            "schema_version": config.schema_version,
        }

    @app.get("/api/cost")
    async def cost() -> dict[str, Any]:
        """The cost panel (design §7.3 ⑥). Spend must always be visible."""
        today_cost, today_tokens = db.spend_today()
        return {
            "today": {"cost_usd": today_cost, "tokens": today_tokens},
            # A budget in dollars is decorative while prices are unset: every
            # run reports $0.00 and the gate never trips. Say so explicitly.
            "pricing_configured": bool(config.models.price_in_per_mtok),
            "unpriced_models": [
                model
                for model in {config.models.analyst, config.models.editor,
                              config.models.injection, config.models.linter,
                              config.models.librarian}
                if model not in config.models.price_in_per_mtok
            ],
            "limits": {
                "per_run_usd": config.budget.max_usd_per_run,
                "per_day_usd": config.budget.max_usd_per_day,
            },
            "breakdown": db.cost_breakdown(),
            "runs": [dict(row) for row in db.list_runs(limit=50)],
        }

    @app.get("/api/log")
    async def activity_log(limit: int = 40) -> dict[str, Any]:
        return {"log": repo.read_log(limit=limit)}

    @app.get("/api/runs")
    async def runs(op: str | None = None) -> dict[str, Any]:
        return {
            "live": [state.summary() for state in registry.list(op=op)],
            "recorded": [dict(row) for row in db.list_runs(limit=50, op=op)],
            "traces": list_traces(config.layout.runs)[:50],
        }

    @app.get("/api/runs/{run_id}/trace")
    async def trace(run_id: str) -> dict[str, Any]:
        """Replay one run's spans — the only effective way to debug L3."""
        spans = read_trace(config.layout.runs, run_id)
        if not spans:
            raise HTTPException(404, f"no trace for {run_id}")
        return {"run_id": run_id, "spans": spans}

    @app.get("/api/index")
    async def wiki_index(category: str | None = None) -> dict[str, Any]:
        path = config.layout.index_md
        if category:
            candidate = config.layout.wiki / f"index-{category}.md"
            if candidate.is_file():
                path = candidate
        return {
            "markdown": path.read_text(encoding="utf-8") if path.is_file() else "",
            "hierarchical": db.page_count() >= config.retrieval.hierarchical_index_threshold,
        }

    @app.get("/api/search")
    async def search(
        q: Annotated[str, Query(min_length=1)], mode: str = "keyword", limit: int = 20
    ) -> dict[str, Any]:
        hits = (
            db.search_semantic(q, limit=limit)
            if mode == "semantic" and db.embedder.enabled
            else db.search_fts(q, limit=limit)
        )
        return {
            "hits": [
                {"slug": hit.slug, "title": hit.title, "score": hit.score,
                 "snippet": hit.snippet, "mode": hit.mode}
                for hit in hits
            ],
            "semantic_available": db.embedder.enabled,
        }

    @app.get("/api/config")
    async def read_config() -> dict[str, Any]:
        """Non-secret configuration, for the UI to show what it is running on."""
        return {
            "root": str(config.root),
            "language": config.language,
            "schema_version": config.schema_version,
            "models": config.models.model_dump(exclude={"price_in_per_mtok",
                                                        "price_out_per_mtok"}),
            "approval": config.approval.model_dump(),
            "retrieval": config.retrieval.model_dump(),
            "embedding_backend": config.embedding.backend,
            "pages": db.page_count(),
        }

    # ------------------------------------------------------------------ #
    # Settings — what the settings page reads and writes
    # ------------------------------------------------------------------ #

    def _runs_active() -> bool:
        return any(state.status == "running" for state in registry.list())

    def _reconfigure_models() -> bool:
        """Re-point the SDK at the (possibly changed) credentials, if safe.

        ``configure_models`` swaps the process-global client, which is read at
        serve start and otherwise never again. Re-calling it is the only way a
        credential or ``models.api`` change takes effect without a restart —
        but swapping a client underneath a run in flight is a race we do not
        take: when anything is running, we report restart-required instead.
        """
        if _runs_active():
            return False
        from iwiki.agentlib.provider import configure_models

        try:
            configure_models(config)
        except RuntimeError:
            # No usable credentials right now (e.g. the key was just deleted).
            # The previously installed client keeps working; a restart will
            # surface the problem loudly.
            return False
        return True

    def _persist_config() -> bool:
        """Save iwiki.toml and commit it — best-effort, only on main.

        Committing is skipped on any other branch (an ingest in review, say)
        so the settings change cannot smuggle itself into that diff; the file
        on disk is still saved, and the next commit anywhere picks it up.
        """
        config.save()
        try:
            if repo.current_branch() != "main":
                return False
            with lock.held(timeout_s=5):
                repo.commit("settings: update iwiki.toml", paths=["iwiki.toml"])
            return True
        except (GitError, LockTimeout, OSError):
            return False

    @app.get("/api/settings")
    async def read_settings() -> dict[str, Any]:
        """Everything the settings page shows. Sources only — never values."""
        from iwiki.credentials import keychain_status

        return {
            "root": str(config.root),
            "language": config.language,
            "models": config.models.model_dump(),
            "retrieval": config.retrieval.model_dump(),
            "credentials": keychain_status(),
            "schema_version": config.schema_version,
        }

    @app.put("/api/settings")
    async def update_settings(update: SettingsUpdateBody) -> dict[str, Any]:
        """Apply a settings update to the live config and persist it.

        Model names, reasoning levels, prices, retrieval limits and language
        take effect on the next run — agents are built per run from this
        object, nothing is cached. ``models.api`` needs the client swapped,
        which happens immediately unless a run is active.
        """
        applied: dict[str, list[str]] = {}
        api_before = config.models.api

        if update.models is not None:
            body = update.models.model_dump(exclude_none=True)
            if "price_in_per_mtok" in body or "price_out_per_mtok" in body:
                body.setdefault("price_in_per_mtok", config.models.price_in_per_mtok)
                body.setdefault("price_out_per_mtok", config.models.price_out_per_mtok)
            config.models = config.models.model_copy(update=body)
            applied["models"] = sorted(body)
        if update.retrieval is not None:
            body = update.retrieval.model_dump(exclude_none=True)
            config.retrieval = config.retrieval.model_copy(update=body)
            applied["retrieval"] = sorted(body)
        if update.language is not None:
            config.language = update.language
            applied["language"] = ["language"]

        api_changed = (
            update.models is not None
            and update.models.api is not None
            and update.models.api != api_before
        )
        reconfigured = _reconfigure_models() if api_changed else None
        committed = _persist_config()

        return {
            "applied": applied,
            "saved": True,
            "committed": committed,
            "reconfigured": reconfigured,
            "restart_required": api_changed and reconfigured is False,
            "settings": {
                "models": config.models.model_dump(),
                "retrieval": config.retrieval.model_dump(),
                "language": config.language,
            },
        }

    @app.post("/api/settings/credentials")
    async def set_credential(body: CredentialSetBody) -> dict[str, Any]:
        """Store a credential in the system keychain. The value never returns."""
        from iwiki.credentials import CredentialError, canonical_name, keychain_status, set_secret

        try:
            name = canonical_name(body.name)
            set_secret(name, body.value)
        except CredentialError as exc:
            raise HTTPException(400, str(exc)) from exc

        reconfigured = _reconfigure_models()
        return {
            "name": name,
            "credentials": keychain_status(),
            "reconfigured": reconfigured,
            "restart_required": reconfigured is False,
        }

    @app.delete("/api/settings/credentials/{name}")
    async def delete_credential(name: str) -> dict[str, Any]:
        from iwiki.credentials import (
            CredentialError,
            canonical_name,
            delete_secret,
            keychain_status,
        )

        try:
            canonical = canonical_name(name)
        except CredentialError as exc:
            raise HTTPException(404, str(exc)) from exc
        delete_secret(canonical)

        reconfigured = _reconfigure_models()
        return {
            "name": canonical,
            "deleted": True,
            "credentials": keychain_status(),
            "reconfigured": reconfigured,
            "restart_required": reconfigured is False,
        }

    # ------------------------------------------------------------------ #
    # Static frontend
    # ------------------------------------------------------------------ #

    static_dir = Path(__file__).parent / "static"
    if static_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")

        @app.get("/{full_path:path}")
        async def spa(full_path: str) -> FileResponse:
            """Serve the SPA, letting client-side routing own unknown paths."""
            candidate = static_dir / full_path
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(static_dir / "index.html")

    return app


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _install_token_guard(app: FastAPI, token: str) -> None:
    """Require ``Authorization: Bearer <token>`` on every /api route.

    The static SPA shell stays public: it contains no knowledge base content,
    and the browser has to load it before it can ask for the token.
    """
    import hmac

    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    class TokenGuard(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if request.url.path.startswith("/api/"):
                supplied = request.headers.get("authorization", "")
                expected = f"Bearer {token}"
                if not hmac.compare_digest(supplied, expected):
                    return JSONResponse({"detail": "unauthorized"}, status_code=401)
            return await call_next(request)

    app.add_middleware(TokenGuard)


def _require_run(registry: RunRegistry, run_id: str):
    state = registry.get(run_id)
    if state is None:
        raise HTTPException(404, f"no such run: {run_id}")
    return state


def _safe_raw_path(config: IwikiConfig, name: str) -> Path:
    from iwiki.normalize import category_for
    from iwiki.paths import resolve_within

    return resolve_within(
        config.layout.raw, f"{category_for(name)}/{name}", allow_dir=False
    )


def _safe_inbox_path(config: IwikiConfig, name: str) -> Path:
    from iwiki.paths import resolve_within

    return resolve_within(config.layout.inbox, name, allow_dir=False)


def _outcome_json(outcome: Any) -> dict[str, Any]:
    return {
        "status": outcome.status,
        "created": outcome.created,
        "updated": outcome.updated,
        "branch": outcome.branch,
        "commit": outcome.commit,
        "cost_usd": outcome.cost_usd,
        "tokens_in": outcome.tokens_in,
        "tokens_out": outcome.tokens_out,
        "duration_s": outcome.duration_s,
        "quarantined": outcome.quarantined,
        "notes": outcome.notes,
        "research_notes": outcome.research_notes,
        "log_entry": outcome.log_entry,
        "pages": [
            {
                "slug": result.slug,
                "action": result.action,
                "status": result.status,
                "error": result.error,
                "problems": result.problems,
            }
            for result in outcome.pages
        ],
    }


def _answer_json(outcome: Any) -> dict[str, Any]:
    answer = outcome.answer
    return {
        "status": outcome.status,
        "question": outcome.question,
        "error": outcome.error,
        "problems": outcome.problems,
        "pages_read": outcome.pages_read,
        "cost_usd": outcome.cost_usd,
        "duration_s": outcome.duration_s,
        "answer": (
            {
                "text": answer.text,
                "confidence": answer.confidence,
                "gaps": answer.gaps,
                "worth_archiving": answer.worth_archiving,
                "citations": [
                    {
                        "page": citation.page,
                        "raw_anchor": citation.raw_anchor,
                        "quote": citation.quote,
                    }
                    for citation in answer.citations
                ],
            }
            if answer is not None
            else None
        ),
    }
