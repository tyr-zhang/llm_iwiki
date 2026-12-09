"""``iwiki`` command line — the P0 surface (design §10).

Everything the web app does is available here first, because a knowledge base
you can only operate through a GUI is one you cannot script, cron, or debug.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from iwiki.config import CONFIG_FILENAME, IwikiConfig

app = typer.Typer(
    name="iwiki",
    help="由智能体持续编译和维护的知识库。",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()
err_console = Console(stderr=True)

RootOption = Annotated[
    Path | None,
    typer.Option(
        "--root",
        "-C",
        help="知识库根目录。默认:$IWIKI_ROOT,或从当前目录向上查找 iwiki.toml。",
    ),
]


def find_root(explicit: Path | None = None) -> Path:
    """Locate the knowledge base: explicit flag, then env, then upward search."""
    if explicit is not None:
        return explicit.expanduser().resolve()
    env_root = os.environ.get("IWIKI_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    cursor = Path.cwd().resolve()
    for candidate in (cursor, *cursor.parents):
        if (candidate / CONFIG_FILENAME).is_file():
            return candidate
    raise typer.BadParameter(
        f"找不到知识库。在知识库目录内运行,或用 --root 指定,或先执行 `iwiki init <dir>`。"
        f"(向上查找 {CONFIG_FILENAME} 失败,起点 {cursor})"
    )


def load_config(explicit: Path | None = None) -> IwikiConfig:
    return IwikiConfig.load(find_root(explicit))


@app.command()
def init(
    directory: Annotated[Path, typer.Argument(help="要创建的知识库目录。")],
    name: Annotated[str | None, typer.Option("--name", help="知识库显示名。")] = None,
    no_git: Annotated[bool, typer.Option("--no-git", help="不初始化 git 仓库。")] = False,
    overwrite_schema: Annotated[
        bool, typer.Option("--overwrite-schema", help="用打包的默认值覆盖已有 schema 文件。")
    ] = False,
) -> None:
    """创建一个新的知识库仓库(三层结构 + schema v1 + 首个 commit)。"""
    from iwiki.scaffold import init_knowledge_base

    result = init_knowledge_base(
        directory, name=name, git=not no_git, overwrite_schema=overwrite_schema
    )

    console.print(f"[bold green]✓[/] 知识库已就绪:[cyan]{result.root}[/]")
    if result.created:
        console.print(f"  新建 {len(result.created)} 个文件")
        for item in result.created[:6]:
            console.print(f"    [dim]+ {item}[/]")
        if len(result.created) > 6:
            console.print(f"    [dim]… 另有 {len(result.created) - 6} 个[/]")
    if result.skipped:
        console.print(f"  [dim]保留已存在的 {len(result.skipped)} 个文件[/]")
    if result.commit:
        console.print(f"  git commit [yellow]{result.commit[:8]}[/]")

    console.print("\n下一步:")
    console.print(f"  [dim]cd {result.root}[/]")
    console.print("  [dim]把源文件放进 raw/docs/,然后:[/]")
    console.print("  [dim]iwiki ingest raw/docs/<your-file>.pdf[/]")


@app.command()
def info(root: RootOption = None) -> None:
    """显示当前知识库的配置与规模。"""
    config = load_config(root)
    from iwiki.repo import WikiRepo

    repo = WikiRepo(config)
    layout = config.layout

    table = Table(show_header=False, box=None, padding=(0, 2, 0, 0))
    table.add_row("root", str(config.root))
    table.add_row("schema_version", str(config.schema_version))
    table.add_row("language", config.language)
    table.add_row("pages", str(len(repo.list_slugs())))
    table.add_row("raw sources", str(len(repo.raw_sources())))
    table.add_row("inbox", str(len(repo.list_inbox())))
    table.add_row(
        "models",
        f"analyst={config.models.analyst} editor={config.models.editor} "
        f"injection={config.models.injection}",
    )
    table.add_row("embedding", config.embedding.backend)
    table.add_row("git branch", repo.current_branch() if repo.is_git_repo else "[dim]no git[/]")
    table.add_row(
        "derived.db",
        "present" if layout.derived_db.is_file() else "[dim]absent (run `iwiki rebuild`)[/]",
    )
    from iwiki.credentials import keychain_status

    for name, where in keychain_status().items():
        shown = {
            "keychain": "[green]system keychain[/]",
            "environment": "[yellow]environment (fallback)[/]",
            "missing": "[red]missing[/]",
        }[where]
        table.add_row(name, shown)
    console.print(table)


@app.command()
def rebuild(
    root: RootOption = None,
    no_embed: Annotated[
        bool, typer.Option("--no-embed", help="跳过向量重算(仅重建结构索引)。")
    ] = False,
    fresh: Annotated[
        bool, typer.Option("--fresh", help="先删掉 derived.db,证明它确实可丢弃。")
    ] = False,
) -> None:
    """从 Markdown 全量重建 derived.db。这个文件随时可删 —— 真相在 Markdown 和 git 里。"""
    from iwiki.db.embed import build_embedder
    from iwiki.db.index import DerivedDB
    from iwiki.repo import WikiRepo

    config = load_config(root)
    if fresh and config.layout.derived_db.exists():
        config.layout.derived_db.unlink()
        for suffix in ("-wal", "-shm"):
            sidecar = config.layout.derived_db.with_name(config.layout.derived_db.name + suffix)
            sidecar.unlink(missing_ok=True)
        console.print("[dim]已删除 derived.db,从 Markdown 重建…[/]")

    repo = WikiRepo(config)
    embedder = build_embedder(
        config.embedding, api_key=config.api_key, base_url=config.base_url
    )
    with DerivedDB(config, embedder=embedder) as db:
        stats = db.rebuild(repo, embed=not no_embed)

    console.print(
        f"[bold green]✓[/] 索引重建完成:{stats.pages} 页,{stats.links} 条链接,"
        f"{stats.sources} 条溯源,{stats.contradictions} 个矛盾"
    )
    if stats.embedded_chunks or stats.reused_chunks:
        console.print(
            f"  向量:新算 {stats.embedded_chunks},命中缓存 {stats.reused_chunks}"
        )
    for error in stats.errors:
        err_console.print(f"  [yellow]⚠[/] {error}")


@app.command()
def health(
    root: RootOption = None,
    snapshot: Annotated[
        bool, typer.Option("--snapshot", help="把本次结果记入趋势历史。")
    ] = False,
) -> None:
    """知识库健康度(设计 §9)。全部由 SQL 计算,零 token。"""
    from iwiki.db.index import DerivedDB

    config = load_config(root)
    with DerivedDB(config) as db:
        metrics = db.snapshot_health() if snapshot else db.health()

    if metrics.total_pages == 0:
        console.print("[yellow]知识库还没有页面。[/] 先跑一次 `iwiki ingest`,或 `iwiki rebuild`。")
        return

    labels = {
        "citation_coverage": ("引用覆盖率", "100%", "{:.1%}"),
        "orphan_rate": ("孤儿率", "<5%", "{:.1%}"),
        "link_density": ("链接密度", "4–8", "{:.2f}"),
        "open_contradictions": ("未决矛盾", "0", "{:.0f}"),
        "stale_rate": ("过期页占比", "<10%", "{:.1%}"),
    }
    table = Table(title=f"知识库健康度 · {metrics.total_pages} 页")
    table.add_column("指标")
    table.add_column("当前", justify="right")
    table.add_column("目标", justify="right")
    table.add_column("", justify="center")
    for key, (value, ok) in metrics.targets().items():
        label, target, fmt = labels[key]
        table.add_row(
            label,
            fmt.format(value),
            target,
            "[green]✓[/]" if ok else "[red]✗[/]",
        )
    console.print(table)

    composition = "  ".join(f"{name} {count}" for name, count in sorted(metrics.by_type.items()))
    console.print(f"[dim]构成:{composition or '—'}[/]")
    if metrics.schema_lag_pages:
        console.print(
            f"[yellow]⚠[/] {metrics.schema_lag_pages} 页的 schema_version 落后于 "
            f"{config.schema_version},可排入增量重编译。"
        )


@app.command()
def ingest(
    sources: Annotated[
        list[str], typer.Argument(help="要摄入的文件、目录或 URL。可给多个。")
    ],
    root: RootOption = None,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="自动通过审批。只用于你信任的素材。")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="只看计划,不写入任何东西。")
    ] = False,
    force: Annotated[bool, typer.Option("--force", help="忽略 sha256 缓存,强制重新摄入。")] = False,
    category: Annotated[
        str | None, typer.Option("--category", help="raw/ 下的子目录(docs/clips/im/code)。")
    ] = None,
    skip_screen: Annotated[
        bool,
        typer.Option(
            "--skip-screen",
            help="跳过注入检测。仅用于放行你已亲自读过、确认是误判的源。",
        ),
    ] = False,
    no_merge: Annotated[
        bool, typer.Option("--no-merge", help="留在 ingest/ 分支上供 diff review,不合并。")
    ] = False,
) -> None:
    """摄入一个或多个源:读源 → 产出计划 → 审批 → 逐页写入 → 更新索引与日志。"""
    import asyncio

    config = load_config(root)
    targets = _expand_sources(sources, config)
    if not targets:
        err_console.print("[red]没有可摄入的源。[/]")
        raise typer.Exit(1)

    if dry_run:
        gate = _dry_run_gate()
    elif yes:
        from iwiki.context import AutoApproveGate

        gate = AutoApproveGate(by="cli --yes")
    else:
        gate = _interactive_gate()

    asyncio.run(
        _ingest_all(
            config,
            targets,
            gate=gate,
            force=force,
            category=category,
            skip_screen=skip_screen,
            auto_merge=not no_merge,
            dry_run=dry_run,
        )
    )


def _expand_sources(sources: list[str], config: IwikiConfig) -> list[tuple[str, bool]]:
    """Resolve arguments into ``(target, is_url)`` pairs, expanding directories.

    A directory is a *repository* when it holds a ``.git`` entry — it stays
    one ingest target and becomes a single snapshot (design §2 P3). Any other
    directory keeps the old behavior: expand to the supported files inside,
    because a folder of PDFs is many sources, not one.
    """
    from iwiki.normalize import SUPPORTED_SUFFIXES

    targets: list[tuple[str, bool]] = []
    for entry in sources:
        if entry.startswith(("http://", "https://")):
            targets.append((entry, True))
            continue
        path = Path(entry).expanduser()
        if not path.exists() and not path.is_absolute():
            path = config.root / entry
        if path.is_dir():
            if (path / ".git").exists():
                targets.append((str(path), False))
                continue
            for found in sorted(path.rglob("*")):
                if (
                    found.is_file()
                    and found.suffix.lower() in SUPPORTED_SUFFIXES
                    and not found.name.startswith(".")
                ):
                    targets.append((str(found), False))
        else:
            targets.append((str(path), False))
    return targets


async def _ingest_all(
    config: IwikiConfig,
    targets: list[tuple[str, bool]],
    *,
    gate,
    force: bool,
    category: str | None,
    skip_screen: bool,
    auto_merge: bool,
    dry_run: bool,
) -> None:
    from iwiki.agentlib.provider import configure_models
    from iwiki.agentlib.tracing import install_tracing
    from iwiki.pipelines.ingest import IngestPipeline
    from iwiki.taskqueue import RepoLock

    configure_models(config)
    install_tracing(config.layout.runs)

    pipeline = IngestPipeline(config)
    lock = RepoLock(config)
    total_cost = 0.0

    for index, (target, is_url) in enumerate(targets, start=1):
        label = target if len(target) < 70 else "…" + target[-67:]
        console.rule(f"[bold]({index}/{len(targets)})[/] {label}")
        try:
            # Single writer: every write serializes on the repo lock (§5.3).
            with lock.held():
                outcome = await pipeline.run(
                    target,
                    approval=gate,
                    force=force,
                    category=category,
                    is_url=is_url,
                    auto_merge=auto_merge,
                    skip_screen=skip_screen,
                    dry_run=dry_run,
                    on_event=_print_event,
                )
        except Exception as exc:
            err_console.print(f"[red]✗ 失败:[/] {type(exc).__name__}: {exc}")
            continue

        total_cost += outcome.cost_usd
        if dry_run and outcome.plan is not None:
            _render_plan(outcome.plan, outcome.approval_reasons)
        _print_outcome(outcome, dry_run=dry_run)

    if len(targets) > 1:
        console.print(f"\n[bold]合计成本:[/] ${total_cost:.4f}")


def _print_event(name: str, data: dict) -> None:
    """Progress lines, one per stage. Quiet by design — the plan preview and
    the final summary carry the detail."""
    if name == "normalize:done":
        tag = "[dim](缓存命中)[/]" if data.get("cached") else ""
        console.print(f"  ① normalize  {data['path']} · {data.get('lines', 0)} 行 {tag}")
        for note in data.get("notes") or []:
            console.print(f"     [yellow]⚠ {note}[/]")
    elif name == "screen:done" and data.get("verdict") == "injection":
        console.print(f"  [red]⚠ 注入检测命中:[/] {data.get('reason', '')}")
    elif name == "screen:skipped":
        console.print("  [yellow]① screen 已跳过[/]")
    elif name == "analyze:start":
        console.print(f"  ② analyze    [dim]{data['model']},只读工具[/]")
    elif name == "analyze:done":
        console.print(
            f"     计划影响 {data['pages']} 个页面"
            + (f",{data['contradictions']} 处矛盾" if data["contradictions"] else "")
            + f" [dim](${data['cost']:.4f})[/]"
        )
    elif name == "analyze:failed":
        console.print("  [red]② analyze 未能产出可用计划[/]")
    elif name == "edit:start":
        console.print(f"  ④ edit       {len(data['pages'])} 个页面,并行")
    elif name == "edit:page:done":
        console.print(f"     [green]✓[/] {data['slug']}")
    elif name in {"edit:page:rejected", "edit:page:failed", "edit:page:noop"}:
        detail = "; ".join(data.get("problems", [])) or data.get("error", "未写入")
        console.print(f"     [red]✗[/] {data['slug']} [dim]{detail[:120]}[/]")
    elif name == "reconcile:done" and data.get("commit"):
        console.print(f"  ⑤ reconcile  commit [yellow]{data['commit'][:8]}[/]")


def _print_outcome(outcome, *, dry_run: bool) -> None:
    from iwiki.pipelines.ingest import IngestOutcome

    assert isinstance(outcome, IngestOutcome)

    if outcome.status == "skipped":
        console.print("[dim]↷ 源未改动,跳过(零成本)。[/]")
        return
    if outcome.status == "quarantined":
        console.print("[red]⚠ 源已隔离,知识库未被修改。[/] 见 wiki/_inbox/")
        for note in outcome.notes:
            console.print(f"  [dim]{note}[/]")
        return
    if outcome.status == "needs_human":
        console.print("[yellow]⚠ 分析阶段未产出可用计划,已记入 wiki/_inbox/。知识库未被修改。[/]")
        return
    if outcome.status == "dry_run":
        console.print("[yellow]↷ 计划预览完成,未写入任何内容。[/]")
        return
    if outcome.status == "rejected":
        console.print("[yellow]↷ 计划被拒绝,未写入任何内容。[/]")
        return

    console.print(
        f"[bold green]✓[/] {outcome.status} · "
        f"新建 {len(outcome.created)},更新 {len(outcome.updated)} · "
        f"${outcome.cost_usd:.4f} · {outcome.duration_s:.0f}s"
    )
    failed = [result for result in outcome.pages if not result.ok]
    if failed:
        console.print(f"  [red]{len(failed)} 个页面未写入:[/]")
        for result in failed:
            reason = "; ".join(result.problems) or result.error
            console.print(f"    [dim]{result.slug}: {reason[:160]}[/]")
    if outcome.branch and outcome.status == "awaiting_review":
        console.print(
            f"  分支 [cyan]{outcome.branch}[/] 待审查:"
            f"`git diff main...{outcome.branch}`"
        )


def _dry_run_gate():
    """A gate that refuses, as a second line of defence behind ``dry_run``."""
    from iwiki.context import DenyGate

    return DenyGate()


def _interactive_gate():
    """The CLI's approval gate: show the plan as a diff preview, then ask."""
    from iwiki.context import ApprovalDecision, CallbackGate

    def ask(plan, reasons) -> ApprovalDecision:
        _render_plan(plan, reasons)
        choice = typer.prompt(
            "  [a] 全部通过  [s] 逐页选择  [n] 拒绝", default="a", show_default=True
        ).strip().lower()
        if choice.startswith("n"):
            return ApprovalDecision.reject(note="rejected at the CLI prompt", by="cli")
        if choice.startswith("s"):
            approved: set[str] = set()
            for page in plan.all_pages():
                marker = " [red](高风险)[/]" if page.is_high_risk else ""
                console.print(f"    {page.action} {page.slug}{marker}")
                # High-risk proposals default to "no": the gate exists to make
                # the destructive case the deliberate one.
                if typer.confirm("      通过?", default=not page.is_high_risk):
                    approved.add(page.slug)
            return ApprovalDecision(
                approved=bool(approved),
                approved_slugs=frozenset(approved),
                note="page-by-page selection",
                decided_by="cli",
            )
        return ApprovalDecision.accept_all(note="approved at the CLI prompt", by="cli")

    return CallbackGate(ask)


_WIKILINK_IN_TEXT = re.compile(r"\[\[\s*([^\[\]|]+?)\s*(?:\|\s*([^\[\]]*?)\s*)?\]\]")


def _render_wikilinks(text: str) -> str:
    """Turn ``[[slug|display]]`` into Rich-safe styled text.

    Necessary because Rich reads square brackets as markup: printed raw, every
    ``[[concept/x|自注意力]]`` in an answer collapsed to a bare ``[]`` and the
    reader could not see which page was being cited. Any remaining brackets
    are escaped so a stray ``[`` in page prose cannot swallow the next words
    either.
    """

    def replace(match: re.Match[str]) -> str:
        slug = match.group(1).strip()
        display = (match.group(2) or slug).strip()
        if display == slug:
            return f"[cyan]{slug}[/cyan]"
        return f"[cyan]{display}[/cyan][dim]({slug})[/dim]"

    parts: list[str] = []
    cursor = 0
    for match in _WIKILINK_IN_TEXT.finditer(text):
        parts.append(text[cursor : match.start()].replace("[", r"\["))
        parts.append(replace(match))
        cursor = match.end()
    parts.append(text[cursor:].replace("[", r"\["))
    return "".join(parts)


def _render_plan(plan, reasons: list[str]) -> None:
    """The plan preview — the CLI's equivalent of the web diff review."""
    pages = plan.all_pages()
    console.print()
    console.print(
        f"[bold]计划预览[/] · 将影响 {len(pages)} 个页面"
        f"(新建 {sum(1 for p in pages if p.action == 'create')},"
        f"更新 {sum(1 for p in pages if p.action == 'update')})"
    )
    if plan.source_summary:
        console.print(f"[dim]源摘要:{escape(plan.source_summary[:200])}[/]")
    for page in pages:
        if page.is_high_risk:
            detail = "整页重写" if page.action == "update" else page.action
            console.print(
                f"  [red]⚠[/] {detail} [bold]{page.slug}[/] "
                f"[dim]{escape(page.rationale[:70])}[/]"
            )
        else:
            sections = f" §{', §'.join(page.target_sections)}" if page.target_sections else ""
            console.print(
                f"  [green]☑[/] {page.action} {page.slug}{sections} "
                f"[dim]{escape(page.rationale[:70])}[/]"
            )
    for contradiction in plan.contradictions:
        console.print(
            f"  [red]🔴 矛盾[/] {contradiction.page_a} ↔ {contradiction.page_b}: "
            f"{escape(contradiction.claim_a[:40])} / {escape(contradiction.claim_b[:40])}"
        )
    for item in plan.needs_human:
        console.print(f"  [yellow]? 需人工[/] {escape(item[:120])}")
    if reasons:
        console.print(f"[yellow]需要审批的原因:[/] {'; '.join(reasons)}")
    console.print()


@app.command()
def query(
    question: Annotated[str, typer.Argument(help="你的问题。")],
    root: RootOption = None,
    show_notes: Annotated[
        bool, typer.Option("--notes", help="同时显示智能体的调研记录。")
    ] = False,
    archive: Annotated[
        str | None,
        typer.Option("--archive", help="答完后归档为综述页,给出 slug(synthesis/<name>)。"),
    ] = None,
) -> None:
    """向知识库提问。index 导航 → 顺链展开 → 带引用作答。"""
    import asyncio

    config = load_config(root)
    asyncio.run(_run_query(config, question, show_notes=show_notes, archive=archive))


async def _run_query(
    config: IwikiConfig, question: str, *, show_notes: bool, archive: str | None
) -> None:
    from iwiki.agentlib.provider import configure_models
    from iwiki.agentlib.tracing import install_tracing
    from iwiki.pipelines.query import QueryPipeline, archive_answer

    def _describe_tool(data: dict) -> str:
        name = str(data.get("tool", ""))
        arguments = data.get("arguments") or {}
        detail = arguments.get("slug") or arguments.get("q") or ""
        labels = {
            "read_index": "读索引",
            "read_page": "读页面",
            "search_wiki": "检索",
            "grep_wiki": "正则检索",
        }
        return f"{labels.get(name, name)} {detail}".strip()

    configure_models(config)
    install_tracing(config.layout.runs)

    pipeline = QueryPipeline(config)
    with console.status("[dim]检索中…[/]") as status:

        def on_event(name: str, data: dict) -> None:
            if name == "query:tool":
                status.update(f"[dim]{_describe_tool(data)}[/]")
            elif name == "query:structuring":
                status.update("[dim]笔记格式不合模板,转用结构化模型回退…[/]")
            elif name == "query:answer_delta":
                status.update("[dim]撰写答案中…[/]")

        outcome = await pipeline.run(question, on_event=on_event)

    if not outcome.ok:
        err_console.print(f"[red]✗ {outcome.status}:[/] {outcome.error}")
        for problem in outcome.problems:
            err_console.print(f"  [dim]{problem}[/]")
        raise typer.Exit(1)

    answer = outcome.answer
    assert answer is not None

    console.print()
    console.print(_render_wikilinks(answer.text))
    console.print()

    if answer.citations:
        table = Table(title="引用", show_lines=False)
        table.add_column("页面", style="cyan")
        table.add_column("raw 锚点", style="dim")
        table.add_column("原文片段")
        for citation in answer.citations:
            table.add_row(
                citation.page, citation.raw_anchor or "—", citation.quote[:70]
            )
        console.print(table)
    else:
        console.print("[yellow]⚠ 这个答案没有任何引用 —— 请谨慎对待。[/]")

    if answer.gaps:
        console.print("\n[bold]知识缺口[/](可转为下一轮 ingest 的素材需求):")
        for gap in answer.gaps:
            console.print(f"  • {escape(gap)}")

    console.print(
        f"\n[dim]置信度 {answer.confidence} · 读了 {len(outcome.pages_read)} 页 · "
        f"${outcome.cost_usd:.4f} · {outcome.duration_s:.0f}s[/]"
    )
    if show_notes and outcome.research_notes:
        console.print("\n[dim]── 调研记录 ──[/]")
        console.print(f"[dim]{outcome.research_notes[:3000]}[/]")

    if answer.worth_archiving and not archive:
        console.print(
            "\n[yellow]这个答案自评值得归档。[/] 要固化为综述页,重跑并加上:"
            "[dim]--archive synthesis/<name>[/]"
        )
    if archive:
        # Write-back is human-triggered by construction: it only happens
        # because this flag was typed (design §4.3).
        title = typer.prompt("  归档页标题", default=question[:40])
        slug = archive_answer(
            outcome, config, slug=archive, title=title, decided_by="cli --archive"
        )
        console.print(f"[bold green]✓[/] 已归档为 [cyan]{slug}[/]")


@app.command()
def lint(
    root: RootOption = None,
    structural_only: Annotated[
        bool,
        typer.Option("--structural-only", help="只跑 SQL 结构检查。零 token,适合定时任务。"),
    ] = False,
    fix: Annotated[
        bool, typer.Option("--fix", help="应用白名单内的自动修复。")
    ] = False,
    fix_reviewed: Annotated[
        bool,
        typer.Option("--fix-reviewed", help="应用全部有机械修法的问题(视作你已逐条看过)。"),
    ] = False,
    category: Annotated[
        list[str] | None, typer.Option("--category", help="只检查某些类目,可重复。")
    ] = None,
) -> None:
    """知识库体检:L1 结构(SQL,零 token)→ L2 语义(LLM)。"""
    import asyncio

    config = load_config(root)
    asyncio.run(
        _run_lint(
            config,
            semantic=not structural_only,
            categories=category,
            fix=fix or fix_reviewed,
            mode="reviewed" if fix_reviewed else "auto",
        )
    )


async def _run_lint(
    config: IwikiConfig,
    *,
    semantic: bool,
    categories: list[str] | None,
    fix: bool,
    mode: str,
) -> None:
    from iwiki.pipelines.lint import LintPipeline

    if semantic:
        from iwiki.agentlib.provider import configure_models
        from iwiki.agentlib.tracing import install_tracing

        configure_models(config)
        install_tracing(config.layout.runs)

    pipeline = LintPipeline(config)
    outcome = await pipeline.run(semantic=semantic, categories=categories)

    if not outcome.findings:
        console.print("[bold green]✓[/] 没有发现问题。")
    else:
        severity_style = {"error": "red", "warning": "yellow", "info": "dim"}
        for level in ("error", "warning", "info"):
            group = outcome.report.by_severity(level)
            if not group:
                continue
            console.print(
                f"\n[bold {severity_style[level]}]{level.upper()}[/] ({len(group)})"
            )
            for finding in group:
                marker = "[green]可自动修复[/] " if finding.auto_fixable else ""
                target = finding.slug or "—"
                # The check name is bracketed, and Rich reads brackets as
                # markup — unescaped, `[orphan_marker]` simply vanished, and
                # that is the one field naming what the problem actually is.
                console.print(
                    f"  {marker}[cyan]{target}[/] [dim]{escape(f'[{finding.check}]')}[/]"
                )
                console.print(f"    [dim]{escape(finding.message)}[/]")

    health = outcome.health
    console.print(
        f"\n[bold]健康度[/] · 引用覆盖 {health.citation_coverage:.0%} · "
        f"孤儿率 {health.orphan_rate:.0%} · 链接密度 {health.link_density:.1f} · "
        f"未决矛盾 {health.open_contradictions} · 过期 {health.stale_rate:.0%}"
    )
    if outcome.recompile_queue:
        console.print(
            f"[yellow]⚠[/] {len(outcome.recompile_queue)} 页 schema_version 落后,可增量重编译。"
        )
    if outcome.cost_usd:
        console.print(f"[dim]成本 ${outcome.cost_usd:.4f} · {outcome.duration_s:.0f}s[/]")

    if not fix:
        fixable = len(outcome.report.auto_fixable)
        if fixable:
            console.print(f"\n[dim]{fixable} 个问题可自动修复:加 --fix[/]")
        return

    results = pipeline.apply_fixes(outcome.findings, mode=mode, decided_by="cli")
    applied = [result for result in results if result.applied]
    console.print(f"\n[bold green]✓[/] 已修复 {len(applied)} 项:")
    for result in applied:
        console.print(f"  {result.check}: {result.slug or '—'} [dim]{result.detail}[/]")
    skipped = [r for r in results if not r.applied and "whitelist" in r.detail]
    if skipped:
        console.print(
            f"[dim]{len(skipped)} 项涉及内容语义,需人工审批 —— 自动修复白名单不含它们。[/]"
        )


@app.command()
def serve(
    root: RootOption = None,
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8787,
    reload: Annotated[bool, typer.Option("--reload", help="开发模式热重载。")] = False,
    token: Annotated[
        str | None,
        typer.Option(
            "--token",
            envvar="IWIKI_TOKEN",
            help="API 访问令牌。绑定到非回环地址时必填。也可用环境变量 IWIKI_TOKEN。",
        ),
    ] = None,
) -> None:
    """启动 Web 端:页面阅读、Ingest 工作台、Diff Review、对话、图谱、成本面板。"""
    try:
        import uvicorn
    except ImportError as exc:
        raise typer.BadParameter(
            "Web 端需要额外依赖:uv sync --extra web"
        ) from exc

    from iwiki.agentlib.provider import configure_models
    from iwiki.web.app import create_app

    loopback = host in {"127.0.0.1", "localhost", "::1"}
    if not loopback and not token:
        raise typer.BadParameter(
            f"绑定到 {host} 会把源材料暴露给网络。请设置 --token 或 IWIKI_TOKEN;"
            "若只想本机访问,使用默认的 127.0.0.1。"
        )

    config = load_config(root)
    configure_models(config)
    application = create_app(config, token=None if loopback else token)

    static = Path(__file__).parent / "web" / "static"
    if not (static / "index.html").is_file():
        console.print(
            "[yellow]⚠ 前端尚未构建[/],只有 API 可用。构建:"
            "[dim]cd frontend && npm install && npm run build[/]"
        )
    console.print(f"[bold green]iwiki[/] → [cyan]http://{host}:{port}[/]")
    console.print(f"  知识库 {config.root} · {config.models.analyst}/{config.models.editor}")
    console.print(f"  API 文档 http://{host}:{port}/docs")
    uvicorn.run(application, host=host, port=port, reload=reload, log_level="info")


@app.command()
def trace(
    run_id: Annotated[str | None, typer.Argument(help="run id。省略则列出最近的 trace。")] = None,
    root: RootOption = None,
    limit: Annotated[int, typer.Option("--limit")] = 40,
) -> None:
    """回放一次 run:智能体读了什么、做了什么判断、每步花了多少 token。"""
    from iwiki.agentlib.tracing import list_traces, read_trace

    config = load_config(root)
    if run_id is None:
        available = list_traces(config.layout.runs)
        if not available:
            console.print("[dim]还没有 trace。[/]")
            return
        for name in available[:limit]:
            console.print(f"  {name}")
        return

    spans = read_trace(config.layout.runs, run_id)
    if not spans:
        err_console.print(f"[red]找不到 trace:{run_id}[/]")
        raise typer.Exit(1)

    for span in spans:
        if span.get("kind") != "span_end":
            continue
        kind = span.get("type", "?")
        data = span.get("data") or {}
        if kind == "function":
            output = str(data.get("output", ""))[:120].replace("\n", " ")
            console.print(f"  [cyan]tool[/] {data.get('name')} → [dim]{output}[/]")
        elif kind == "generation":
            usage = data.get("usage") or {}
            console.print(
                f"  [magenta]llm[/]  {data.get('model', '?')} "
                f"[dim]in {usage.get('input_tokens', 0)} / out {usage.get('output_tokens', 0)}[/]"
            )
        if span.get("error"):
            err_console.print(f"  [red]error[/] {str(span['error'])[:200]}")


auth_app = typer.Typer(
    name="auth",
    help="管理凭据。凭据存放在系统钥匙串中,不写入配置文件。",
    no_args_is_help=True,
)
app.add_typer(auth_app, name="auth")


@auth_app.command("set")
def auth_set(
    name: Annotated[
        str,
        typer.Argument(
            help="OPENAI_API_KEY 或 OPENAI_BASE_URL。也接受 BASE_URL、API_KEY 等常见写法。"
        ),
    ],
    value: Annotated[
        str | None,
        typer.Option("--value", help="直接传值。省略则交互输入,避免值留在 shell 历史里。"),
    ] = None,
) -> None:
    """把一个凭据存入系统钥匙串。地址会先校验格式。"""
    from iwiki.credentials import CredentialError, canonical_name, set_secret

    try:
        canonical = canonical_name(name)
    except CredentialError as exc:
        err_console.print(f"[red]✗[/] {exc}")
        raise typer.Exit(1) from exc

    if value is None:
        value = typer.prompt(canonical, hide_input=True)
    try:
        set_secret(canonical, value)
    except CredentialError as exc:
        err_console.print(f"[red]✗[/] {exc}")
        raise typer.Exit(1) from exc
    console.print(f"[green]✓[/] {canonical} 已存入系统钥匙串。")



@auth_app.command("status")
def auth_status() -> None:
    """显示每个凭据来自哪里(不显示值)。"""
    from iwiki.credentials import keychain_status

    for name, where in keychain_status().items():
        console.print(f"  {name:16} {where}")


@auth_app.command("delete")
def auth_delete(
    name: Annotated[str, typer.Argument(help="要删除的凭据名")],
) -> None:
    """从系统钥匙串删除一个凭据。"""
    from iwiki.credentials import CredentialError, canonical_name, delete_secret

    try:
        canonical = canonical_name(name)
        removed = delete_secret(canonical)
    except CredentialError as exc:
        err_console.print(f"[red]✗[/] {exc}")
        raise typer.Exit(1) from exc
    # Show the canonical name, as `set` does: it names the entry that was
    # actually touched, not what happened to be typed.
    console.print(
        f"[green]✓[/] 已删除 {canonical}。" if removed else f"[dim]{canonical} 未在钥匙串中。[/]"
    )


@app.command()
def sync(
    root: RootOption = None,
    folder: Annotated[
        list[str] | None,
        typer.Option("--folder", help="要读取的同步目录,可重复。省略则用 iwiki.toml 中的设置。"),
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="只列出将要变化的文件,不写入。")
    ] = False,
) -> None:
    """从云盘客户端的同步目录读取新增与变化的文件到 raw/(只读,不删除)。"""
    from iwiki.sync import sync_directories

    config = load_config(root)
    if not folder and not config.sources.sync_dirs:
        err_console.print(
            "[yellow]没有配置同步目录。[/] 在 iwiki.toml 的 [sources] 中设置 sync_dirs,"
            "或用 --folder 指定。"
        )
        raise typer.Exit(1)

    report = sync_directories(config, folder, dry_run=dry_run)
    for missing in report.missing_dirs:
        err_console.print(f"[yellow]⚠[/] 同步目录不存在:{missing}")
    for path in report.new:
        console.print(f"  [green]+[/] {path}")
    for path in report.changed:
        console.print(f"  [yellow]~[/] {path}")
    for path in report.failed:
        err_console.print(f"  [red]✗[/] 无法读取:{path}")

    verb = "将" if dry_run else ""
    console.print(
        f"扫描 {report.scanned} 个文件:{verb}新增 {len(report.new)},"
        f"{verb}更新 {len(report.changed)},未变化 {report.unchanged},"
        f"跳过未完成下载 {report.skipped_partial}。"
    )
    if report.needs_ingest and not dry_run:
        console.print("下一步:[cyan]iwiki ingest <上面列出的路径>[/]")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
