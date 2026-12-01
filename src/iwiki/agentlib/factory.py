"""Agent construction. Instructions come from L3, tool sets encode the defenses.

Each factory here is deliberately thin: it wires a role name to a prompt loaded
from ``schema/prompts/``, a model from config, a tool list, and guardrails.
Nothing about *how the work proceeds* lives in an agent — that is the
pipelines' job (design §4.1).

The analyst is the one worth reading closely. It gets ``ANALYST_TOOLS``, which
contains no write tool of any kind. The step that reads attacker-influenced
source material is therefore physically incapable of modifying the wiki — not
discouraged from it by a prompt, but unable to.
"""

from __future__ import annotations

from typing import Any, Literal

from agents import Agent, ModelSettings

from iwiki.agentlib.guardrails import (
    budget_guard,
    citation_guard,
    frontmatter_guard,
    injection_guard,
    scope_guard,
)
from iwiki.agentlib.tools import (
    ANALYST_TOOLS,
    EDIT_TOOLS,
    LINT_TOOLS,
    QUERY_TOOLS,
    web_search,
)
from iwiki.config import IwikiConfig
from iwiki.context import WikiContext
from iwiki.models import Answer, IngestPlan, LintReport
from iwiki.prompts import load_schema_prompt

__all__ = [
    "EditorOutput",
    "build_analyst",
    "build_editor",
    "build_enricher",
    "build_librarian",
    "build_linter",
    "model_settings_for",
]

from pydantic import BaseModel, Field


class EditorOutput(BaseModel):
    """What an editor run reports, so its write can be verified mechanically.

    Fields are explicitly typed rather than carrying a free-form frontmatter
    dict: a strict JSON schema is both what the SDK requires and what gives the
    model the clearest target. ``frontmatter`` is a computed property, so the
    guardrails can verify a header without it ever being a model-supplied blob.
    """

    slug: str
    body: str = ""
    sources: list[str] = Field(
        default_factory=list,
        description="raw/ anchors actually used, e.g. raw/docs/a.md#L12-L40",
    )
    title: str = ""
    aliases: list[str] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"] = "medium"
    status: Literal["active", "stale", "contested", "draft"] = "active"
    action_taken: Literal["created", "patched", "merged", "skipped", "failed"] = "created"
    notes: str = Field(
        default="", description="What you could not source, or chose not to write."
    )

    @property
    def frontmatter(self) -> dict[str, Any]:
        """The header this write implies, for mechanical verification."""
        header: dict[str, Any] = {
            "sources": self.sources,
            "confidence": self.confidence,
            "status": self.status,
        }
        if self.title:
            header["title"] = self.title
        if self.aliases:
            header["aliases"] = self.aliases
        if self.slug:
            header["type"] = self.slug.split("/", 1)[0]
        return header


def model_settings_for(
    config: IwikiConfig, *, reasoning: str | None, tool_choice: str | None = None
) -> ModelSettings:
    """Build model settings, tolerating endpoints that reject reasoning params."""
    kwargs: dict[str, Any] = {"max_tokens": config.models.max_output_tokens}
    if reasoning:
        kwargs["reasoning"] = {"effort": reasoning}
    if tool_choice:
        kwargs["tool_choice"] = tool_choice
    return ModelSettings(**kwargs)


def build_analyst(config: IwikiConfig, *, extra: dict[str, str] | None = None):
    """Stage ② of ingest: produce a plan, write nothing.

    Read-only by construction. The highest reasoning effort goes here because
    the plan determines the quality of every page the editor stage then writes
    — downstream stages only execute it.
    """
    return Agent[WikiContext](
        name="analyst",
        instructions=load_schema_prompt("analyst", config, extra=extra),
        model=config.models.analyst,
        tools=list(ANALYST_TOOLS),
        output_type=IngestPlan,
        input_guardrails=[budget_guard, injection_guard],
        model_settings=model_settings_for(config, reasoning=config.models.analyst_reasoning),
    )


def build_editor(config: IwikiConfig, *, extra: dict[str, str] | None = None):
    """Stage ④ of ingest: write exactly one page, from an approved plan."""
    return Agent[WikiContext](
        name="editor",
        instructions=load_schema_prompt("editor", config, extra=extra),
        model=config.models.editor,
        tools=list(EDIT_TOOLS),
        output_type=EditorOutput,
        input_guardrails=[budget_guard],
        output_guardrails=[citation_guard, frontmatter_guard, scope_guard],
        model_settings=model_settings_for(config, reasoning=config.models.editor_reasoning),
    )


def build_librarian(config: IwikiConfig, *, extra: dict[str, str] | None = None):
    """Query: navigate index-first, answer with citations.

    This is the one place where model-driven control flow is appropriate:
    which pages to read, and whether to go another hop, genuinely require
    semantic judgement (design §4.1).
    """
    return Agent[WikiContext](
        name="librarian",
        instructions=load_schema_prompt("query", config, extra=extra),
        model=config.models.librarian,
        tools=list(QUERY_TOOLS),
        output_type=Answer,
        input_guardrails=[budget_guard],
        output_guardrails=[citation_guard],
        model_settings=model_settings_for(config, reasoning=config.models.analyst_reasoning),
    )


def build_linter(config: IwikiConfig, *, extra: dict[str, str] | None = None):
    """Lint L2: semantic checks only. Structural checks already ran in SQL."""
    return Agent[WikiContext](
        name="linter",
        instructions=load_schema_prompt("lint", config, extra=extra),
        model=config.models.linter,
        tools=list(LINT_TOOLS),
        output_type=LintReport,
        input_guardrails=[budget_guard],
        model_settings=model_settings_for(config, reasoning=config.models.analyst_reasoning),
    )


def build_enricher(config: IwikiConfig, *, extra: dict[str, str] | None = None):
    """Lint L3: fill an approved gap using the web.

    The only agent with a network tool, and it is constructed only after a
    human approves the specific gap. Ingest and edit have no network at all,
    so even a successful injection has no exfiltration channel (design §6.4).
    """
    return Agent[WikiContext](
        name="enricher",
        instructions=load_schema_prompt("lint", config, extra=extra),
        model=config.models.linter,
        tools=[*LINT_TOOLS, web_search],
        output_type=LintReport,
        input_guardrails=[budget_guard, injection_guard],
        model_settings=model_settings_for(config, reasoning=config.models.editor_reasoning),
    )
