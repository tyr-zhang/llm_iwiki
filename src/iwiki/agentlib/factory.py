"""Agent construction. Instructions come from L3, tool sets encode the defenses.

Each factory here is deliberately thin: it wires a role name to a prompt loaded
from ``schema/prompts/``, a model from config, a tool list, and guardrails.
Nothing about *how the work proceeds* lives in an agent — that is the
pipelines' job (design §4.1).

Agents come in two shapes, and the split is load-bearing:

* **Researchers** hold tools and return free text. They investigate.
* **Structurers** hold *no tools* and return a typed object. They only reshape
  what a researcher found — with no tools, a structurer physically cannot go
  gather something the researcher did not verify.

That separation is required on gateways where ``response_format: json_schema``
suppresses tool calling (see
:func:`iwiki.agentlib.structured.research_then_structure`), and it is
independently the split design §4.2 argues improves quality.

The analyst researcher is the one worth reading closely: it gets
``ANALYST_TOOLS``, which contains no write tool of any kind. The step that
reads attacker-influenced source material is therefore physically incapable of
modifying the wiki — not discouraged from it by a prompt, but unable to.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from agents import Agent, ModelSettings
from pydantic import BaseModel, Field

from iwiki.agentlib.guardrails import budget_guard, injection_guard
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
    "build_structurer",
    "model_settings_for",
]


class EditorOutput(BaseModel):
    """What an editor write amounts to, assembled from disk after the run.

    Not a model-reported object. The pipeline reads the page back off disk and
    builds this from the actual file, then verifies it — so the check runs
    against what was really written, not against the model's account of it.
    ``frontmatter`` is a computed property for the same reason: the header is
    never a model-supplied blob.
    """

    slug: str
    body: str = ""
    sources: list[str] = Field(default_factory=list)
    title: str = ""
    aliases: list[str] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"] = "medium"
    status: Literal["active", "stale", "contested", "draft"] = "active"
    action_taken: Literal["created", "patched", "merged", "skipped", "failed"] = "created"
    notes: str = ""

    @property
    def frontmatter(self) -> dict[str, Any]:
        """The header this page carries, for mechanical verification."""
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


# --------------------------------------------------------------------------- #
# Researchers — tools, free text
# --------------------------------------------------------------------------- #


def build_analyst(config: IwikiConfig, *, extra: dict[str, str] | None = None):
    """Stage ② of ingest: investigate a source, write nothing.

    Read-only by construction. The highest reasoning effort goes here because
    the plan determines the quality of every page the editor stage then writes
    — downstream stages only execute it.
    """
    return Agent[WikiContext](
        name="analyst",
        instructions=load_schema_prompt("analyst", config, extra=extra),
        model=config.models.analyst,
        tools=list(ANALYST_TOOLS),
        input_guardrails=[budget_guard, injection_guard],
        model_settings=model_settings_for(config, reasoning=config.models.analyst_reasoning),
    )


def build_editor(config: IwikiConfig, *, extra: dict[str, str] | None = None):
    """Stage ④ of ingest: write exactly one page, from an approved plan.

    Carries no ``output_type``: the write happens through tools, and the
    pipeline verifies the resulting file rather than a self-report.
    """
    return Agent[WikiContext](
        name="editor",
        instructions=load_schema_prompt("editor", config, extra=extra),
        model=config.models.editor,
        tools=list(EDIT_TOOLS),
        input_guardrails=[budget_guard],
        model_settings=model_settings_for(config, reasoning=config.models.editor_reasoning),
    )


def build_librarian(config: IwikiConfig, *, extra: dict[str, str] | None = None):
    """Query: navigate index-first and gather cited material.

    This is the one place where model-driven control flow is appropriate:
    which pages to read, and whether to go another hop, genuinely require
    semantic judgement (design §4.1).
    """
    return Agent[WikiContext](
        name="librarian",
        instructions=load_schema_prompt("query", config, extra=extra),
        model=config.models.librarian,
        tools=list(QUERY_TOOLS),
        input_guardrails=[budget_guard],
        model_settings=model_settings_for(
            config,
            reasoning=config.models.librarian_reasoning or config.models.analyst_reasoning,
        ),
    )


def build_linter(config: IwikiConfig, *, extra: dict[str, str] | None = None):
    """Lint L2: semantic checks only. Structural checks already ran in SQL."""
    return Agent[WikiContext](
        name="linter",
        instructions=load_schema_prompt("lint", config, extra=extra),
        model=config.models.linter,
        tools=list(LINT_TOOLS),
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
        input_guardrails=[budget_guard, injection_guard],
        model_settings=model_settings_for(config, reasoning=config.models.editor_reasoning),
    )


# --------------------------------------------------------------------------- #
# Structurers — no tools, typed output
# --------------------------------------------------------------------------- #

_STRUCTURER_ROLE = """你是一个格式转换器。

你的唯一工作:把别人给你的调研记录,**完整地**转换成指定 schema 的 JSON 对象。

- **你没有任何工具。** 你不能读文件、不能检索、不能核实任何事。
- 因此你**绝不能新增记录里没有的信息**。编出来的溯源和链接会在写入时
  被机械校验拒绝,那一轮就白跑了。
- 但也**绝不能漏**。记录里列了几个页面,JSON 里就必须有几个 ——
  漏掉的条目等于把别人的调研成果扔了,这一轮也就白跑了。
- 记录里确实没提到的字段,才留空值或空数组。
- 只输出 JSON 对象。不要代码块围栏,不要任何解释文字,不要省略任何数组元素。

**先把记录里的条目逐条数清楚,再开始输出。** 输出完检查一遍数量对不对。
"""

_STRUCTURED_TYPES: dict[str, type[BaseModel]] = {
    "plan": IngestPlan,
    "answer": Answer,
    "lint": LintReport,
}


def build_structurer(
    config: IwikiConfig,
    kind: Literal["plan", "answer", "lint"],
):
    """A tool-less agent that turns research notes into a typed object.

    Having no tools is the safety property, not an optimization: a structurer
    can only reshape what was already found and verified, never reach out for
    something new.

    Note what is *absent*: no ``output_type``. Setting one makes the SDK send
    ``response_format: json_schema``, and on the gateway this was built
    against that is actively harmful — the model returns a schema-shaped but
    **empty** object and spends its remaining budget on reasoning. An empty
    ``IngestPlan`` validates cleanly, so the retry layer never fires and a
    whole analysis is silently discarded (measured: an 18k-token research
    record converted to ``{"concepts":[],"entities":[],...}``).

    Asking for JSON as text and validating it ourselves works identically on a
    compliant provider — :func:`iwiki.agentlib.structured.run_structured`
    parses, validates against the same Pydantic model, and retries with the
    validation error. One code path, no provider branching.
    """
    schema = json.dumps(
        _STRUCTURED_TYPES[kind].model_json_schema(), ensure_ascii=False, indent=1
    )[:8000]
    return Agent[WikiContext](
        name=f"structurer:{kind}",
        instructions=f"{_STRUCTURER_ROLE}\n\n## 目标 JSON Schema\n\n```json\n{schema}\n```\n",
        model=config.models.editor,
        tools=[],
        input_guardrails=[budget_guard],
        model_settings=model_settings_for(config, reasoning="low"),
    )
