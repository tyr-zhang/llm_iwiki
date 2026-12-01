"""Content builders shared by the test modules.

Hand-written pages rather than agent-generated ones: a test of the indexer
should not also be a test of a model.
"""

from __future__ import annotations

from iwiki.repo import WikiRepo

RAW_KARPATHY = """# llm-wiki

先编译,后查询。素材导入时就完成抽取、整合、关联,产出一套互相链接的
Markdown 维基;查询直接读它。

传统 RAG 的结构性缺陷是知识不沉淀:每次提问都从原始文档重新检索、现场拼答案。

三层所有权:raw 层人类独占,wiki 层智能体拥有,schema 层人机共同演进。
"""

RAW_SECOND = """# 当文档不再腐烂

知识编译的核心判断是:把综合的结果本身当作正式产物保存,而不是每次重新推导。

这与检索增强生成(RAG)形成对照:后者每次查询独立,无累积。

Andrej Karpathy 提出了 llm-wiki 范式。
"""


def write_raw(repo: WikiRepo, relative: str, text: str) -> str:
    """Place a normalized source in ``raw/``. Repo-relative path returned."""
    path = repo.layout.raw / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return f"raw/{relative}"


def write_page(
    repo: WikiRepo,
    slug: str,
    *,
    title: str,
    body: str,
    sources: list[str],
    links_out: list[dict] | None = None,
    **frontmatter,
):
    header = {
        "title": title,
        "type": slug.split("/", 1)[0],
        "sources": sources,
        "confidence": "high",
        "status": "active",
        "updated": "2026-11-30",
        "ttl_days": 180,
        "schema_version": 1,
        **frontmatter,
    }
    if links_out:
        header["links_out"] = links_out
    return repo.write_page(slug, header, body, touch_updated=False)


