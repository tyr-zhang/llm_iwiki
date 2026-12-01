"""``iwiki init`` — lay out a new knowledge base repository (design §2.2).

The directory layout *is* the ownership model: ``raw/`` human-owned, ``wiki/``
agent-owned, ``schema/`` jointly evolved, ``.iwiki/`` disposable. Creating them
explicitly (rather than on first write) means the boundary exists before any
agent runs, and the ``.gitignore`` that keeps derived state out of history is
in place from the first commit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

from iwiki.config import CONFIG_FILENAME, IwikiConfig
from iwiki.prompts import iter_seed_files
from iwiki.repo import WikiRepo

__all__ = ["INDEX_HEADER", "InitResult", "init_knowledge_base", "seed_schema"]


@dataclass
class InitResult:
    root: Path
    created: list[str]
    skipped: list[str]
    commit: str | None
    already_existed: bool


INDEX_HEADER = """# 索引 / Index

> 内容导向的目录。每页一行:链接 + 一句摘要 + 元数据,按类目组织。
> 智能体回答查询时**第一个读它**,每次 ingest 后更新它。
> 手工编辑这个文件是安全的 —— 下次 ingest 会保留你的分类调整,只补充缺失的条目。

"""

_INDEX_SECTIONS = (
    ("## 综述 / Syntheses", "synthesis"),
    ("## 概念 / Concepts", "concept"),
    ("## 实体 / Entities", "entity"),
    ("## 源摘要 / Sources", "source"),
)

_KB_GITIGNORE = """# Derived state — deletable at any time, rebuilt from the Markdown.
.iwiki/

.DS_Store
"""

_KB_README = """# {name}

一个由 [iwiki](https://github.com/tyr-zhang/llm_iwiki) 维护的知识库。

```
raw/      L1 你拥有的源材料。智能体只读 —— 这是所有溯源的信任根基。
wiki/     L2 智能体生成的 Markdown。靠 [[双链]] 织成网络。
schema/   L3 智能体的工作手册。你改这里,就改了它的行为。
.iwiki/   派生索引。随时可删,从 Markdown 重建。
```

## 三个操作

```bash
iwiki ingest <file-or-url>   # 读源 → 产出摘要 → 同步更新关联词条
iwiki query  "<问题>"         # index 导航 → 顺链展开 → 带引用作答
iwiki lint                    # 体检:矛盾、过时、孤儿、缺口
iwiki serve                   # Web 端:阅读、审批、图谱、成本
```

## 你的职责与它的职责

你:挑选素材、提好问题、做判断。
它:摘要、抽取、交叉引用、一致性检查、体检。

**这个范式唯一真正的失败模式是你不再读这个 wiki。** 如果人不读,
智能体就只是在给自己写日记。
"""

_INBOX_README = """# _inbox — 待人工裁决

这里的每个文件都在等你做一个判断。智能体不会自己清空这个目录。

- `contradiction-*.md` — 两个页面的说法冲突,需要你裁决谁对,或确认这是时序演化。
- `quarantine-*.md` — 注入检测命中的可疑源。看一眼再决定要不要放行。
- `merge-*.md` — 建议合并的近重复页。
- `low-confidence-*.md` — 智能体自评证据不足的页面。

处理完请**删掉文件**(或移走),健康度指标按这个目录的剩余数量计算。
"""


def seed_schema(config: IwikiConfig, *, overwrite: bool = False) -> list[str]:
    """Write the packaged L3 seed into ``<root>/schema/``.

    Existing files are left alone unless *overwrite* is set: a human's edits to
    their own rulebook outrank the defaults, and ``init`` being re-runnable
    should never be destructive.
    """
    schema_dir = config.layout.schema
    written: list[str] = []
    for relative, contents in iter_seed_files():
        target = schema_dir / relative
        if target.exists() and not overwrite:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding="utf-8")
        written.append(f"schema/{relative}")
    return written


def _empty_index() -> str:
    sections = "\n\n".join(f"{title}\n\n<!-- {kind} -->" for title, kind in _INDEX_SECTIONS)
    return f"{INDEX_HEADER}{sections}\n"


def init_knowledge_base(
    root: Path | str,
    *,
    name: str | None = None,
    git: bool = True,
    overwrite_schema: bool = False,
) -> InitResult:
    """Create (or top up) the knowledge base repository at *root*."""
    target = Path(root).expanduser().resolve()
    already = target.exists() and any(target.iterdir()) if target.exists() else False
    target.mkdir(parents=True, exist_ok=True)

    config = IwikiConfig(root=target)
    layout = config.layout
    created: list[str] = []
    skipped: list[str] = []

    for directory in layout.all_dirs():
        directory.mkdir(parents=True, exist_ok=True)
    # Keep the empty typed directories in git so a fresh clone has the layout.
    for directory in (*layout.page_dirs(), layout.raw / "docs", layout.raw / "clips",
                      layout.raw / "im", layout.raw / "code"):
        keep = directory / ".gitkeep"
        if not keep.exists():
            keep.write_text("", encoding="utf-8")

    def write_if_absent(path: Path, contents: str, label: str) -> None:
        if path.exists():
            skipped.append(label)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
        created.append(label)

    created.extend(seed_schema(config, overwrite=overwrite_schema))

    write_if_absent(layout.index_md, _empty_index(), "wiki/index.md")
    write_if_absent(
        layout.log_md,
        f"# 日志 / Activity log\n\nAppend-only。每次 ingest / query / lint 追加一条。\n\n"
        f"## [{date.today().isoformat()}] init | 知识库创建\n"
        f"- schema_version: {config.schema_version}\n",
        "wiki/log.md",
    )
    write_if_absent(layout.inbox / "README.md", _INBOX_README, "wiki/_inbox/README.md")
    write_if_absent(target / CONFIG_FILENAME, config.to_toml(), CONFIG_FILENAME)
    write_if_absent(target / ".gitignore", _KB_GITIGNORE, ".gitignore")
    write_if_absent(
        target / "README.md", _KB_README.format(name=name or target.name), "README.md"
    )
    if not layout.manifest.exists():
        layout.manifest.write_text("", encoding="utf-8")
        created.append("raw/.manifest.jsonl")

    commit: str | None = None
    if git:
        repo = WikiRepo(config)
        repo.git_init()
        commit = repo.commit(
            "iwiki init: knowledge base scaffold (schema v1)",
            allow_empty=not repo.has_commits(),
        )

    return InitResult(
        root=target, created=created, skipped=skipped, commit=commit, already_existed=already
    )
