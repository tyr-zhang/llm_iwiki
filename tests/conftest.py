"""Shared fixtures.

Every fixture here builds a *real* knowledge base on disk with a *real* git
repo. There is no mocked filesystem and no mocked git, because the properties
under test — path confinement, rollback, rebuild-from-Markdown — are exactly
the ones a mock would paper over.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from helpers import RAW_KARPATHY, RAW_SECOND, write_page, write_raw
from iwiki.config import IwikiConfig
from iwiki.context import AutoApproveGate, BudgetTracker, WikiContext
from iwiki.db.embed import HashEmbedder
from iwiki.db.index import DerivedDB
from iwiki.repo import WikiRepo
from iwiki.scaffold import init_knowledge_base


@pytest.fixture(autouse=True)
def _memory_keychain(monkeypatch: pytest.MonkeyPatch):
    """Swap the system keychain for an in-memory store during every test.

    Without this, a test would read whatever key the developer has stored in
    their real keychain, and a test could write to it. The in-memory store is
    empty at the start of each test and discarded at the end.
    """
    import keyring
    from keyring.backend import KeyringBackend

    class _Memory(KeyringBackend):
        priority = 1

        def __init__(self) -> None:
            self._store: dict[tuple[str, str], str] = {}

        def get_password(self, service, username):
            return self._store.get((service, username))

        def set_password(self, service, username, password):
            self._store[(service, username)] = password

        def delete_password(self, service, username):
            from keyring.errors import PasswordDeleteError

            if (service, username) not in self._store:
                raise PasswordDeleteError("not found")
            del self._store[(service, username)]

    previous = keyring.get_keyring()
    keyring.set_keyring(_Memory())
    try:
        yield
    finally:
        keyring.set_keyring(previous)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the real gateway and the user's own settings out of the tests.

    Without this, an ``IWIKI_*`` variable in the developer's shell would
    silently change what the suite asserts, and a live key could turn an
    offline test into a billable one.
    """
    for key in list(os.environ):
        if key.startswith("IWIKI_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-used-offline")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "iwiki-test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "iwiki-test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.invalid")


@pytest.fixture
def kb_root(tmp_path: Path) -> Path:
    """An initialized, committed knowledge base."""
    result = init_knowledge_base(tmp_path / "kb", name="test-kb", git=True)
    return result.root


@pytest.fixture
def config(kb_root: Path) -> IwikiConfig:
    return IwikiConfig.load(kb_root)


@pytest.fixture
def repo(config: IwikiConfig) -> WikiRepo:
    return WikiRepo(config)


@pytest.fixture
def db(config: IwikiConfig):
    """Derived index with the deterministic hash embedder.

    Using ``HashEmbedder`` rather than ``NullEmbedder`` means the vector code
    path — chunking, packing, incremental reuse, cosine ranking — is actually
    exercised, with no network and no key.
    """
    with DerivedDB(config, embedder=HashEmbedder(dimensions=128)) as database:
        yield database


@pytest.fixture
def ctx(config: IwikiConfig, repo: WikiRepo, db: DerivedDB) -> WikiContext:
    return WikiContext(
        config=config,
        repo=repo,
        db=db,
        budget=BudgetTracker(config=config),
        run_id="test-run",
        approval=AutoApproveGate(),
    )


@pytest.fixture
def seeded(repo: WikiRepo):
    """A five-page knowledge base that satisfies every structural invariant.

    Hand-written rather than agent-generated so that tests of the indexer are
    not also tests of a model. Link structure is deliberately complete: no
    orphans, no dead links, every page sourced.
    """
    raw_a = write_raw(repo, "docs/karpathy-llm-wiki.md", RAW_KARPATHY)
    raw_b = write_raw(repo, "clips/when-docs-stop-rotting.md", RAW_SECOND)

    write_page(
        repo,
        "source/karpathy-llm-wiki",
        title="llm-wiki 原始提案",
        sources=[f"{raw_a}#L1-L8"],
        body=(
            "Karpathy 提出的「先编译,后查询」范式提案。\n\n"
            "## 核心内容\n\n"
            "素材导入时完成抽取与关联,产出互相链接的 Markdown 维基。\n"
            "提出了 [[concept/knowledge-compilation|知识编译]] 与"
            "[[concept/three-layer-ownership|三层所有权]]。\n\n"
            "## 贡献的实体与概念\n\n"
            "- [[entity/andrej-karpathy|Andrej Karpathy]] — 范式提出者\n"
            "- [[concept/retrieval-augmented-generation|RAG]] — 作为反面对照\n"
        ),
    )
    write_page(
        repo,
        "source/when-docs-stop-rotting",
        title="当文档不再腐烂",
        sources=[f"{raw_b}#L1-L7"],
        body=(
            "把 llm-wiki 范式应用到软件工程文档管理的讨论。\n\n"
            "## 核心内容\n\n"
            "重申 [[concept/knowledge-compilation|知识编译]] 相对"
            "[[concept/retrieval-augmented-generation|RAG]] 的差异。\n"
            "引用了 [[entity/andrej-karpathy|Andrej Karpathy]] 的提案。\n"
        ),
    )
    write_page(
        repo,
        "concept/knowledge-compilation",
        title="知识编译",
        sources=[f"{raw_a}#L3-L5", f"{raw_b}#L3"],
        links_out=[{"to": "concept/retrieval-augmented-generation", "kind": "contradicts"}],
        body=(
            "把综合的结果本身当作正式产物保存,而非每次重新推导。\n\n"
            "## 解决什么问题\n\n"
            "传统检索范式下知识不沉淀,今天理清的关系关窗口就没了。\n\n"
            "## 与相邻概念的区别\n\n"
            "与 [[concept/retrieval-augmented-generation|RAG]] 的差异在于知识是否累积。\n"
            "出自 [[source/karpathy-llm-wiki|原始提案]],另见"
            "[[source/when-docs-stop-rotting|当文档不再腐烂]]。\n"
        ),
    )
    write_page(
        repo,
        "concept/retrieval-augmented-generation",
        title="检索增强生成",
        aliases=["RAG", "retrieval augmented generation"],
        sources=[f"{raw_a}#L6-L7"],
        body=(
            "查询时检索外部文档注入上下文的范式;本库中主要作为反面对照。\n\n"
            "## 解决什么问题\n\n"
            "让模型回答训练数据之外的问题。\n\n"
            "## 与相邻概念的区别\n\n"
            "与 [[concept/knowledge-compilation|知识编译]] 的根本差异是知识不沉淀。\n"
        ),
    )
    write_page(
        repo,
        "entity/andrej-karpathy",
        title="Andrej Karpathy",
        aliases=["karpathy"],
        sources=[f"{raw_b}#L7"],
        body=(
            "llm-wiki 范式的提出者。\n\n"
            "## 在本库中的角色\n\n"
            "提出了 [[concept/knowledge-compilation|知识编译]] 范式,"
            "见 [[source/karpathy-llm-wiki|原始提案]]。\n"
        ),
    )
    write_page(
        repo,
        "concept/three-layer-ownership",
        title="三层所有权",
        sources=[f"{raw_a}#L8"],
        body=(
            "raw 层人类独占、wiki 层智能体拥有、schema 层人机共同演进的权限边界。\n\n"
            "## 解决什么问题\n\n"
            "它决定了信任模型和回滚策略。\n"
            "见 [[source/karpathy-llm-wiki|原始提案]]。\n"
        ),
    )
    repo.commit("test: seed pages")
    return repo
