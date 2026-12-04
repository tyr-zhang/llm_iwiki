"""Configuration: paths, model tiers, budgets, approval policy, retrieval limits.

Loaded from ``<root>/iwiki.toml`` with ``IWIKI_*`` environment overrides. The
file is committed to the knowledge base repo and holds **no secrets** — the API
key is read from the environment only, never written to disk, a commit, or a log
line.

Model names live here rather than in the agent definitions so that retargeting
the whole system at a different provider is a config edit. The tiering itself
(strong model for analysis, cheaper model for mechanical work, tiny model for
the injection classifier) is design §8 lever 2.
"""

from __future__ import annotations

import contextlib
import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, Field

__all__ = [
    "CONFIG_FILENAME",
    "ApprovalConfig",
    "BudgetConfig",
    "EmbeddingConfig",
    "IwikiConfig",
    "ModelTiers",
    "NormalizeConfig",
    "RepoLayout",
    "RetrievalConfig",
]

CONFIG_FILENAME = "iwiki.toml"

# The ingest/query/lint flow is model-agnostic, but the gateway this was built
# against serves only these two. Swap for gpt-5.1 / o-series / claude-* by
# editing iwiki.toml; nothing else in the codebase names a model.
DEFAULT_ANALYST_MODEL = "hy4"
DEFAULT_EDITOR_MODEL = "hy4"
DEFAULT_CHEAP_MODEL = "hy3"


class ModelTiers(BaseModel):
    """Which model does which job (design §8 lever 2).

    Analyze gets the strongest model and the highest reasoning effort because
    the quality of the plan determines the quality of everything downstream.
    Edit works from an approved plan, so it is a lower-difficulty job. The
        injection classifier runs on every untrusted source, so it must be cheap.
    """

    analyst: str = DEFAULT_ANALYST_MODEL
    editor: str = DEFAULT_EDITOR_MODEL
    linter: str = DEFAULT_ANALYST_MODEL
    librarian: str = DEFAULT_ANALYST_MODEL
    injection: str = DEFAULT_CHEAP_MODEL

    api: Literal["auto", "responses", "chat_completions"] = "auto"
    """Which OpenAI API surface to use. ``auto`` picks Chat Completions when a
    custom OPENAI_BASE_URL is set (the surface every compatible gateway
    implements) and the Responses API against OpenAI itself."""

    analyst_reasoning: Literal["minimal", "low", "medium", "high"] | None = "high"
    editor_reasoning: Literal["minimal", "low", "medium", "high"] | None = "medium"
    librarian_reasoning: Literal["minimal", "low", "medium", "high"] | None = "medium"
    """Reasoning effort for the query librarian. ``None`` follows
    ``analyst_reasoning``. Defaults to ``medium`` rather than borrowing the
    analyst's ``high``: measured traces show navigation needs almost no
    reasoning, and the answer-writing turn burns the effort budget on
    re-deliberating what it already found. ``high`` remains one setting away
    for questions that deserve it."""

    max_output_tokens: int = 32000
    """Deliberately large. Reasoning tokens count against this limit, and the
    model this was tuned against spends 5k-9k of them on even a modest analysis
    task - a 16k budget left nothing for the actual answer and failed with
    finish_reason='length' before emitting a single character. A truncated plan
    costs a whole retry, so headroom is cheaper than frugality here."""

    price_in_per_mtok: dict[str, float] = Field(default_factory=dict)
    price_out_per_mtok: dict[str, float] = Field(default_factory=dict)
    """USD per million tokens, per model name. Unset models report 0.00 cost
    with token counts still tracked — set these in iwiki.toml to make the cost
    panel meaningful for your provider."""

    def cost_usd(self, model: str, tokens_in: int, tokens_out: int) -> float:
        rate_in = self.price_in_per_mtok.get(model, 0.0)
        rate_out = self.price_out_per_mtok.get(model, 0.0)
        return (tokens_in * rate_in + tokens_out * rate_out) / 1_000_000


class BudgetConfig(BaseModel):
    """Hard spending gates (design §8 lever 5).

    Limits are enforced by ``budget_guard`` as a tripwire, so an overrun aborts
    the run rather than merely warning after the money is gone.
    """

    max_tokens_per_run: int = 1_500_000
    max_tokens_per_day: int = 20_000_000
    max_usd_per_run: float = 5.0
    max_usd_per_day: float = 50.0
    enabled: bool = True


class ApprovalConfig(BaseModel):
    """When the human must be interrupted (design §4.2 ③, §7.1)."""

    auto_approve: bool = False
    """Skip the gate entirely. Intended for trusted batch backfills and tests,
    not for ingesting web clips or IM exports."""

    bulk_page_threshold: int = 8
    """A plan touching this many pages or more needs sign-off."""

    require_for_contradictions: bool = True
    require_for_quarantined: bool = True
    """A source the injection classifier flagged never enters the automatic
    flow, regardless of other settings."""

    auto_fix_whitelist: tuple[str, ...] = (
        "dead_link_rename",
        "frontmatter_backfill",
        "index_rebuild",
        "orphan_marker",
    )
    """The only lint fixes allowed to run unattended (design §4.4). Anything
    touching content semantics requires review — this tuple is the boundary."""


class RetrievalConfig(BaseModel):
    """Read budgets for query (design §8 lever 4)."""

    max_pages_per_query: int = 12
    max_hops: int = 2
    fts_candidates: int = 20
    semantic_candidates: int = 10
    hierarchical_index_threshold: int = 300
    """Page count at which ``index.md`` splits into per-category indexes
    (design §4.3). Below it, a single index is simpler and sufficient."""

    answer_style: Literal["concise", "thorough"] = "concise"
    """Answer verbosity. At ~6s per 1k output tokens, an answer that restates
    what its own citations already quote is latency paid for nothing.
    ``concise`` answers the question and stops; ``thorough`` writes the full
    synthesis (archival-quality). Both must cite the same."""


class EmbeddingConfig(BaseModel):
    """Semantic navigation fallback. Optional by design (design §4.3, §12).

    Vector search is never an answer source here — it only helps the model find
    *which page to read* when index navigation comes up short. That is why
    running with embeddings disabled degrades gracefully to full-text search
    instead of breaking the paradigm.
    """

    backend: Literal["none", "openai", "hash"] = "none"
    model: str = "text-embedding-3-small"
    dimensions: int = 1536
    base_url: str | None = None
    """Separate from the chat gateway: embeddings often live elsewhere, and the
    gateway this was built against serves no embeddings endpoint at all."""


class NormalizeConfig(BaseModel):
    """Deterministic source conversion (design §4.2 ①)."""

    pdf_backend: Literal["pymupdf4llm", "none"] = "pymupdf4llm"
    html_backend: Literal["trafilatura", "none"] = "trafilatura"
    max_source_mb: float = 64.0
    fetch_timeout_s: float = 30.0

    inline_source_chars: int = 48_000
    """Hand the analyst the whole source when it is no larger than this.

    Measured: on a 429-line paper the analyst made 18 tool calls fetching the
    text in small ranges. Each result joins the conversation, so by the last
    call the context was large and every turn slow — one ingest took over
    fifteen minutes. The pipeline already knows the file; reading it is
    deterministic work that belongs in code (design §4.1). Above this size the
    analyst reads in ranges as before, because the alternative is blowing the
    context window."""


class SourcesConfig(BaseModel):
    """Local folders that a cloud-drive client keeps in sync (design option A).

    iwiki never talks to a cloud service directly. Desktop clients for Weiyun,
    WeDrive, Nextcloud, and similar tools mirror files into a local folder, and
    ``iwiki sync`` reads from there. This keeps credentials and network access
    in the client, where they already live.
    """

    sync_dirs: list[str] = Field(default_factory=list)
    """Absolute or ``~``-relative folders to read from. Read-only: iwiki never
    writes into them."""


@dataclass(frozen=True)
class RepoLayout:
    """The three ownership layers on disk (design §2.1, §2.2).

    The ownership boundary is the product's most important constraint, so it is
    expressed as structure rather than convention: ``raw`` and ``schema`` have
    no writable accessor anywhere in the tool layer.
    """

    root: Path

    @property
    def raw(self) -> Path:
        """L1 — human-owned source material. Agents read only, ever."""
        return self.root / "raw"

    @property
    def wiki(self) -> Path:
        """L2 — agent-owned generated Markdown."""
        return self.root / "wiki"

    @property
    def schema(self) -> Path:
        """L3 — the agent's rulebook. Human-led, agent may only propose."""
        return self.root / "schema"

    @property
    def derived(self) -> Path:
        """Disposable: deletable at any time, rebuilt from Markdown."""
        return self.root / ".iwiki"

    @property
    def index_md(self) -> Path:
        return self.wiki / "index.md"

    @property
    def log_md(self) -> Path:
        return self.wiki / "log.md"

    @property
    def inbox(self) -> Path:
        return self.wiki / "_inbox"

    @property
    def manifest(self) -> Path:
        return self.raw / ".manifest.jsonl"

    @property
    def derived_db(self) -> Path:
        return self.derived / "derived.db"

    @property
    def queue_db(self) -> Path:
        return self.derived / "queue.db"

    @property
    def runs(self) -> Path:
        return self.derived / "runs"

    @property
    def sessions_db(self) -> Path:
        """Conversation history. Deliberately separate from the wiki: chat is
        short-term memory, the wiki is long-term memory (design §4.6)."""
        return self.derived / "sessions.db"

    def page_dirs(self) -> tuple[Path, ...]:
        from iwiki.markdown import TYPE_DIRS

        return tuple(self.wiki / directory for directory in TYPE_DIRS.values())

    def all_dirs(self) -> tuple[Path, ...]:
        return (
            self.raw,
            self.raw / "docs",
            self.raw / "clips",
            self.raw / "im",
            self.raw / "code",
            self.wiki,
            *self.page_dirs(),
            self.inbox,
            self.schema,
            self.schema / "templates",
            self.schema / "prompts",
            self.derived,
            self.runs,
        )


@dataclass
class IwikiConfig:
    """Everything the pipelines need to know, resolved and validated."""

    root: Path
    models: ModelTiers = field(default_factory=ModelTiers)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    approval: ApprovalConfig = field(default_factory=ApprovalConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    normalize: NormalizeConfig = field(default_factory=NormalizeConfig)
    sources: SourcesConfig = field(default_factory=SourcesConfig)
    language: str = "zh-CN"
    """Language the wiki is written in. Prompt assembly passes this through to
    L3 so style rules stay in the schema layer, not in code."""

    @property
    def layout(self) -> RepoLayout:
        return RepoLayout(self.root)

    @property
    def api_key(self) -> str | None:
        """From the system keychain, else the environment. Never written to disk."""
        from iwiki.credentials import get_secret

        return get_secret("OPENAI_API_KEY")

    @property
    def base_url(self) -> str | None:
        from iwiki.credentials import get_secret

        return get_secret("OPENAI_BASE_URL")

    @property
    def schema_version(self) -> int:
        """Current L3 version, which drives incremental recompilation.

        Read from ``schema/version.txt`` on each access so a human bumping the
        file takes effect without restarting anything.
        """
        path = self.layout.schema / "version.txt"
        try:
            return int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 1

    @classmethod
    def load(cls, root: Path | str, *, overrides: dict[str, Any] | None = None) -> Self:
        """Load config for the knowledge base at *root*.

        Precedence: defaults < ``iwiki.toml`` < ``IWIKI_*`` env < *overrides*.
        """
        resolved = Path(root).expanduser().resolve()
        data: dict[str, Any] = {}

        config_path = resolved / CONFIG_FILENAME
        if config_path.is_file():
            with config_path.open("rb") as handle:
                data = tomllib.load(handle)

        _apply_env_overrides(data)
        if overrides:
            _deep_merge(data, overrides)

        return cls(
            root=resolved,
            models=ModelTiers(**data.get("models", {})),
            budget=BudgetConfig(**data.get("budget", {})),
            approval=ApprovalConfig(**data.get("approval", {})),
            retrieval=RetrievalConfig(**data.get("retrieval", {})),
            embedding=EmbeddingConfig(**data.get("embedding", {})),
            normalize=NormalizeConfig(**data.get("normalize", {})),
            sources=SourcesConfig(**data.get("sources", {})),
            language=data.get("language", "zh-CN"),
        )

    def to_toml(self) -> str:
        """Render a commented starter config for ``iwiki init``."""
        return _STARTER_CONFIG.format(
            language=self.language,
            analyst=self.models.analyst,
            editor=self.models.editor,
            injection=self.models.injection,
            bulk=self.approval.bulk_page_threshold,
            max_usd_run=self.budget.max_usd_per_run,
            max_usd_day=self.budget.max_usd_per_day,
            max_pages=self.retrieval.max_pages_per_query,
            max_hops=self.retrieval.max_hops,
        )

    def render_current(self) -> str:
        """Render the *current* configuration, every field, ready to reload.

        Unlike :meth:`to_toml` — which renders the commented starter for
        ``iwiki init`` — this is a faithful serializer: a round trip
        ``load(render_current())`` reproduces the same object. It is what the
        settings UI writes, so a field silently missing here would be a field
        the UI destroys; the round-trip test pins that.

        Comments are regenerated from the current values rather than preserved
        from the file on disk — the file is machine-managed once the UI owns
        it, and regenerating keeps the annotations truthful.
        """
        m = self.models

        def prices(table: dict[str, float]) -> str:
            if not table:
                return "# (empty — unpriced models report $0.00, token counts still tracked)"
            return "\n".join(f"{json.dumps(k)} = {v}" for k, v in sorted(table.items()))

        def reasoning(name: str, value: str | None) -> str:
            if value is None:
                return f'# {name} = (unset: follows the analyst setting)'
            return f'{name} = "{value}"'

        def optional_str(name: str, value: str | None) -> str:
            if value is None:
                return f"# {name} = (unset)"
            return f"{name} = {json.dumps(value)}"

        def whitelist(items: tuple[str, ...]) -> str:
            if not items:
                return "auto_fix_whitelist = []"
            return "auto_fix_whitelist = [" + ", ".join(json.dumps(i) for i in items) + "]"

        def sync_dirs(items: list[str]) -> str:
            if not items:
                return "sync_dirs = []"
            return "sync_dirs = [" + ", ".join(json.dumps(i) for i in items) + "]"

        return f'''# iwiki configuration. Committed to the repo — never put secrets here.
# Credentials live in the system keychain (iwiki auth set); the API key is
# never written to this file. Env overrides: IWIKI_MODELS__ANALYST=gpt-5.1

language = {json.dumps(self.language)}

[models]
# Tiered on purpose (design §8): the analyst's plan quality determines
# everything downstream, so it gets the strongest model and highest effort.
analyst   = {json.dumps(m.analyst)}
editor    = {json.dumps(m.editor)}
linter    = {json.dumps(m.linter)}
librarian = {json.dumps(m.librarian)}
injection = {json.dumps(m.injection)}

{reasoning("analyst_reasoning", m.analyst_reasoning)}
{reasoning("editor_reasoning", m.editor_reasoning)}
{reasoning("librarian_reasoning", m.librarian_reasoning)}
max_output_tokens = {m.max_output_tokens}

# "auto" = Chat Completions when OPENAI_BASE_URL is set, Responses otherwise.
api = {json.dumps(m.api)}

# USD per million tokens. Fill these in to make the cost panel meaningful.
[models.price_in_per_mtok]
{prices(m.price_in_per_mtok)}

[models.price_out_per_mtok]
{prices(m.price_out_per_mtok)}

[budget]
# Tripwires, not warnings: exceeding a limit aborts the run.
enabled            = {str(self.budget.enabled).lower()}
max_usd_per_run    = {self.budget.max_usd_per_run}
max_usd_per_day    = {self.budget.max_usd_per_day}
max_tokens_per_run = {self.budget.max_tokens_per_run}
max_tokens_per_day = {self.budget.max_tokens_per_day}

[approval]
# Graded approval. Confirmation fatigue is itself a vulnerability, so the gate
# stays quiet for routine work and interrupts only where damage would be real.
auto_approve               = {str(self.approval.auto_approve).lower()}
bulk_page_threshold        = {self.approval.bulk_page_threshold}
require_for_contradictions = {str(self.approval.require_for_contradictions).lower()}
require_for_quarantined    = {str(self.approval.require_for_quarantined).lower()}
# Only meaning-preserving fixes may ever run unattended (design §9).
{whitelist(self.approval.auto_fix_whitelist)}

[retrieval]
max_pages_per_query          = {self.retrieval.max_pages_per_query}
max_hops                     = {self.retrieval.max_hops}
fts_candidates               = {self.retrieval.fts_candidates}
semantic_candidates          = {self.retrieval.semantic_candidates}
hierarchical_index_threshold = {self.retrieval.hierarchical_index_threshold}
# concise: answer the question and stop. thorough: full synthesis.
answer_style = {json.dumps(self.retrieval.answer_style)}

[embedding]
# Semantic search is only a navigation fallback (design §4.3): answers always
# come from whole pages. backend = "none" degrades semantic search to FTS.
backend    = {json.dumps(self.embedding.backend)}
model      = {json.dumps(self.embedding.model)}
dimensions = {self.embedding.dimensions}
{optional_str("base_url", self.embedding.base_url)}

[normalize]
# Never an LLM: format conversion must not quietly rewrite the source.
pdf_backend   = {json.dumps(self.normalize.pdf_backend)}
html_backend  = {json.dumps(self.normalize.html_backend)}
max_source_mb = {self.normalize.max_source_mb}

# Sources at or below this many characters are handed to the analyst whole.
inline_source_chars = {self.normalize.inline_source_chars}
fetch_timeout_s    = {self.normalize.fetch_timeout_s}

[sources]
# Read-only cloud-drive mirror folders for `iwiki sync`.
{sync_dirs(self.sources.sync_dirs)}
'''

    def save(self) -> None:
        """Persist the current configuration to ``iwiki.toml`` atomically.

        tmp + ``os.replace`` so a crash mid-write can never leave a half-
        written config behind — the file is either the old one or the new
        one, never a truncated mix.
        """
        import tempfile

        target = self.root / CONFIG_FILENAME
        payload = self.render_current()
        # Not a `with` on its own: the handle must close *before* os.replace
        # on some platforms, yet stay unlinkable if the write fails.
        handle = tempfile.NamedTemporaryFile(  # noqa: SIM115
            "w", encoding="utf-8", dir=self.root, prefix=".iwiki.toml.", delete=False
        )
        try:
            with handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(handle.name, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(handle.name)
            raise


# --------------------------------------------------------------------------- #
# Loading helpers
# --------------------------------------------------------------------------- #

# IWIKI_MODELS__ANALYST=gpt-5.1 -> data["models"]["analyst"]
_ENV_PREFIX = "IWIKI_"


def _apply_env_overrides(data: dict[str, Any]) -> None:
    for key, value in os.environ.items():
        if not key.startswith(_ENV_PREFIX):
            continue
        path = key[len(_ENV_PREFIX) :].lower().split("__")
        if not path or not path[0]:
            continue
        cursor = data
        for part in path[:-1]:
            nested = cursor.setdefault(part, {})
            if not isinstance(nested, dict):
                nested = {}
                cursor[part] = nested
            cursor = nested
        cursor[path[-1]] = _coerce_scalar(value)


def _coerce_scalar(value: str) -> Any:
    lowered = value.strip().lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


def _deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


_STARTER_CONFIG = '''# iwiki configuration. Committed to the repo — never put secrets here.
# The API key is read from the OPENAI_API_KEY environment variable only.
# Any value can be overridden by env var, e.g. IWIKI_MODELS__ANALYST=gpt-5.1

language = "{language}"

[models]
# Tiered on purpose (design §8): the analyst's plan quality determines
# everything downstream, so it gets the strongest model and highest effort.
# The editor works from an approved plan, and the injection classifier runs on
# every untrusted source, so it must stay cheap.
analyst   = "{analyst}"
editor    = "{editor}"
linter    = "{analyst}"
librarian = "{analyst}"
injection = "{injection}"

analyst_reasoning = "high"
editor_reasoning  = "medium"
max_output_tokens = 32000

# "auto" = Chat Completions when OPENAI_BASE_URL is set, Responses otherwise.
# Some gateways proxy /chat/completions correctly but fail on /responses.
api = "auto"

# USD per million tokens. Fill these in to make the cost panel meaningful;
# unset models report $0.00 while still tracking token counts.
# [models.price_in_per_mtok]
# "{analyst}" = 0.0
# [models.price_out_per_mtok]
# "{analyst}" = 0.0

[budget]
# Tripwires, not warnings: exceeding a limit aborts the run.
enabled            = true
max_usd_per_run    = {max_usd_run}
max_usd_per_day    = {max_usd_day}
max_tokens_per_run = 1500000
max_tokens_per_day = 20000000

[approval]
# Graded approval. Confirmation fatigue is itself a vulnerability, so the gate
# stays quiet for routine work and interrupts only where damage would be real.
auto_approve             = false
bulk_page_threshold      = {bulk}
require_for_contradictions = true
require_for_quarantined    = true

[retrieval]
max_pages_per_query           = {max_pages}
max_hops                      = {max_hops}
hierarchical_index_threshold  = 300

[embedding]
# Semantic search is only a *navigation fallback* (design §4.3) — answers
# always come from whole pages, never from chunks. With backend = "none",
# `search_wiki(mode="semantic")` degrades to full-text search, which keeps the
# system fully functional without an embeddings endpoint.
backend = "none"
# backend = "openai"
# model      = "text-embedding-3-small"
# dimensions = 1536
# base_url   = "https://api.openai.com/v1"

[normalize]
# Never an LLM: format conversion must not quietly rewrite the source, because
# raw/ fidelity is the root of trust for every citation in the wiki.
pdf_backend   = "pymupdf4llm"
html_backend  = "trafilatura"
max_source_mb = 64.0

# Sources at or below this many characters are handed to the analyst whole,
# instead of making it fetch the text in ranges one tool call at a time.
inline_source_chars = 48000
'''
