"""``iwiki`` command line — the P0 surface (design §10).

Everything the web app does is available here first, because a knowledge base
you can only operate through a GUI is one you cannot script, cron, or debug.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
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
    key_state = "set" if config.api_key else "[red]missing[/]"
    table.add_row("OPENAI_API_KEY", key_state)
    table.add_row("OPENAI_BASE_URL", config.base_url or "[dim]default[/]")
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


def main() -> None:
    app()


if __name__ == "__main__":
    main()
