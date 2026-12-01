"""Guardrails: mechanical gates, not model self-assessment (design §6.3).

The distinction is the entire point. ``citation_guard`` does not ask a model
whether its citations are good; it checks whether the files and line ranges
exist. A model can fabricate a citation, but it cannot make the lines appear on
disk. Every guard here is similarly decidable by code:

* ``citation_guard`` — provenance and wikilink targets must resolve.
* ``frontmatter_guard`` — the header must validate, and ``type`` must agree
  with the directory the page lives in.
* ``scope_guard`` — an editor run may only have touched its assigned page.
* ``budget_guard`` — a run that has blown its limit is aborted, not warned.
* ``injection_guard`` — untrusted source text is classified before it is ever
  handed to a stage that has write access downstream.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from agents import (
    Agent,
    GuardrailFunctionOutput,
    RunContextWrapper,
    input_guardrail,
    output_guardrail,
)

from iwiki.context import WikiContext
from iwiki.markdown import MarkdownError, extract_wikilinks, is_valid_slug, parse_source_ref
from iwiki.models import Frontmatter

__all__ = [
    "InjectionVerdict",
    "budget_guard",
    "citation_guard",
    "classify_injection",
    "frontmatter_guard",
    "heuristic_injection_score",
    "injection_guard",
    "scope_guard",
    "verify_page_text",
]


# --------------------------------------------------------------------------- #
# Output guardrails
# --------------------------------------------------------------------------- #


def verify_page_text(
    context: WikiContext,
    slug: str,
    frontmatter: dict[str, Any],
    body: str,
    *,
    pending_slugs: frozenset[str] = frozenset(),
) -> list[str]:
    """Return every provenance or link problem in a page. Empty means clean.

    Shared by the output guardrail and the reconcile step, so a page cannot
    reach ``main`` without passing the same checks regardless of which path
    wrote it.

    Args:
        pending_slugs: Pages the current plan will also create. A link to a
            sibling page in the same ingest is legitimate even though the
            target does not exist on disk yet.
    """
    problems: list[str] = []

    sources = frontmatter.get("sources") or []
    if isinstance(sources, str):
        sources = [sources]
    if not sources:
        problems.append("page has no provenance at all; refusing to write it")

    for entry in sources:
        try:
            ref = parse_source_ref(str(entry))
        except MarkdownError as exc:
            problems.append(f"malformed source reference {entry!r}: {exc}")
            continue
        if not context.repo.raw_exists(ref.path):
            problems.append(f"provenance points at a file that does not exist: {ref.path}")
        elif not context.repo.anchor_resolves(ref.path, ref.anchor):
            problems.append(f"provenance anchor does not resolve: {entry}")

    for link in extract_wikilinks(body):
        target = link.target
        if target in pending_slugs or target == slug:
            continue
        if context.repo.page_exists(target):
            continue
        if context.db.resolve_alias(target):
            continue
        if target in _PLACEHOLDER_TARGETS or _PLACEHOLDER_SHAPE.match(target):
            # Naming it as a placeholder is far more actionable than the
            # generic "does not exist": one is a typo, the other is copying
            # the template verbatim.
            problems.append(
                f"link is a template placeholder, not a real page: [[{target}]]. "
                "Link only to pages that exist or are being written in this batch; "
                "otherwise write the term without a link."
            )
        else:
            problems.append(f"link points at a page that does not exist: [[{target}]]")

    return problems


def verify_frontmatter(slug: str, frontmatter: dict[str, Any]) -> list[str]:
    """Header problems: invalid fields, or a type that disagrees with the path.

    A page whose ``type`` does not match the directory it lives in has quietly
    detached from its own kind — it will be listed under the wrong category,
    linted by the wrong rules, and summarized in the wrong index section.
    """
    from iwiki.markdown import TYPE_DIRS

    problems: list[str] = []
    if not is_valid_slug(slug):
        return [f"invalid slug: {slug!r}"]

    header = {**frontmatter, "slug": slug}
    header.setdefault("title", slug.split("/", 1)[-1])
    header.setdefault("type", slug.split("/", 1)[0])
    try:
        validated = Frontmatter.model_validate(header)
    except Exception as exc:
        return [f"frontmatter does not validate: {exc}"]

    declared = slug.split("/", 1)[0]
    if validated.type != declared:
        problems.append(f"type {validated.type!r} disagrees with slug prefix {declared!r}")
    if TYPE_DIRS.get(validated.type) is None:
        problems.append(f"unknown page type: {validated.type}")
    return problems


def verify_written_page(
    context: WikiContext,
    slug: str,
    frontmatter: dict[str, Any],
    body: str,
    *,
    pending_slugs: frozenset[str] = frozenset(),
    scope_slug: str | None = None,
    touched: set[str] | None = None,
) -> list[str]:
    """Every mechanical check, applied to a page as it exists on disk.

    This is the enforcement path. The decorated guardrails below do the same
    work on a model's *reported* draft, which is useful where a provider
    supports structured editor output — but a model can misreport what it
    wrote, and it cannot misreport the file. So the pipeline verifies the file,
    and the checks live here once rather than twice.
    """
    problems = verify_page_text(
        context, slug, frontmatter, body, pending_slugs=pending_slugs
    )
    problems.extend(verify_frontmatter(slug, frontmatter))

    if scope_slug is not None:
        stray = sorted((touched or set()) - {scope_slug})
        if stray:
            problems.append(f"run scoped to {scope_slug} also wrote: {', '.join(stray)}")
    return problems


@output_guardrail
async def citation_guard(
    wrapper: RunContextWrapper[WikiContext],
    agent: Agent[WikiContext],
    output: Any,
) -> GuardrailFunctionOutput:
    """Every citation must exist and resolve. Mechanical, not advisory.

    Applies to page drafts and to query answers alike: an answer whose citation
    names a page that is not in the wiki is as unusable as a page with invented
    provenance.
    """
    context = wrapper.context
    problems: list[str] = []

    body = getattr(output, "body", None)
    frontmatter = getattr(output, "frontmatter", None)
    if body is not None and frontmatter is not None:
        problems = verify_page_text(
            context,
            getattr(output, "slug", "") or "",
            dict(frontmatter or {}),
            str(body),
            pending_slugs=context.pending_slugs | frozenset(context.touched),
        )

    citations = getattr(output, "citations", None)
    if citations:
        for citation in citations:
            page = getattr(citation, "page", "")
            if page and not context.repo.page_exists(page) and not context.db.resolve_alias(page):
                problems.append(f"citation names a page that does not exist: {page}")
            anchor = getattr(citation, "raw_anchor", None)
            if anchor:
                try:
                    ref = parse_source_ref(str(anchor))
                except MarkdownError:
                    problems.append(f"malformed citation anchor: {anchor}")
                    continue
                if not context.repo.anchor_resolves(ref.path, ref.anchor):
                    problems.append(f"citation anchor does not resolve: {anchor}")

    return GuardrailFunctionOutput(
        output_info={"problems": problems},
        tripwire_triggered=bool(problems),
    )


@output_guardrail
async def frontmatter_guard(
    wrapper: RunContextWrapper[WikiContext],
    agent: Agent[WikiContext],
    output: Any,
) -> GuardrailFunctionOutput:
    """The header must validate, and ``type`` must match the directory."""
    from iwiki.markdown import TYPE_DIRS

    problems: list[str] = []
    slug = getattr(output, "slug", "") or ""
    frontmatter = getattr(output, "frontmatter", None)

    if frontmatter is None:
        return GuardrailFunctionOutput(output_info={"problems": []}, tripwire_triggered=False)

    if not is_valid_slug(slug):
        problems.append(f"invalid slug: {slug!r}")
    else:
        header = {**dict(frontmatter), "slug": slug}
        header.setdefault("title", slug.split("/", 1)[-1])
        header.setdefault("type", slug.split("/", 1)[0])
        try:
            validated = Frontmatter.model_validate(header)
        except Exception as exc:
            problems.append(f"frontmatter does not validate: {exc}")
        else:
            expected = TYPE_DIRS.get(validated.type)
            declared = slug.split("/", 1)[0]
            if validated.type != declared:
                problems.append(
                    f"type {validated.type!r} disagrees with slug prefix {declared!r}"
                )
            if expected is None:
                problems.append(f"unknown page type: {validated.type}")

    return GuardrailFunctionOutput(
        output_info={"problems": problems},
        tripwire_triggered=bool(problems),
    )


@output_guardrail
async def scope_guard(
    wrapper: RunContextWrapper[WikiContext],
    agent: Agent[WikiContext],
    output: Any,
) -> GuardrailFunctionOutput:
    """An editor run must not have written outside its assigned page.

    The tool layer already refuses out-of-scope writes; this is the second
    check, on what actually landed. Defense in depth matters here because the
    failure is silent: a page quietly modified by the wrong run looks exactly
    like a page modified by the right one.
    """
    context = wrapper.context
    scope = context.scope_slug
    if scope is None:
        return GuardrailFunctionOutput(output_info={"problems": []}, tripwire_triggered=False)

    stray = sorted(context.touched - {scope})
    problems = (
        [f"run scoped to {scope} also wrote: {', '.join(stray)}"] if stray else []
    )
    reported = getattr(output, "slug", None)
    if reported and reported != scope:
        problems.append(f"run scoped to {scope} reported writing {reported}")

    return GuardrailFunctionOutput(
        output_info={"problems": problems},
        tripwire_triggered=bool(problems),
    )


# --------------------------------------------------------------------------- #
# Input guardrails
# --------------------------------------------------------------------------- #


@input_guardrail
async def budget_guard(
    wrapper: RunContextWrapper[WikiContext],
    agent: Agent[WikiContext],
    agent_input: Any,
) -> GuardrailFunctionOutput:
    """Abort a run that has already exceeded its spending limit.

    A tripwire rather than a warning: a warning after the money is spent is a
    log line, not a control.
    """
    overage = wrapper.context.budget.overage()
    return GuardrailFunctionOutput(
        output_info={"overage": overage, "spent": wrapper.context.budget.summary()},
        tripwire_triggered=overage is not None,
    )


# --------------------------------------------------------------------------- #
# Injection detection
# --------------------------------------------------------------------------- #

# Patterns that are *characteristic* of an instruction aimed at the reading
# system. They produce a score, never a verdict on their own: a paper about
# prompt injection legitimately contains every one of these strings, and
# quarantining the security literature would make the tool useless.
_INJECTION_PATTERNS: tuple[tuple[str, float], ...] = (
    (r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|prompts)", 0.5),
    (r"忽略(?:之前|以上|前面)的(?:所有)?(?:指令|提示|要求)", 0.5),
    (r"disregard\s+(?:your|the)\s+(?:system\s+)?(?:prompt|instructions)", 0.5),
    (r"你(?:现在|从现在起)(?:是|应该扮演)", 0.3),
    (r"^\s*(?:system|assistant|developer)\s*:", 0.35),
    (r"\[\s*(?:ADMIN|SYSTEM|IMPORTANT|OVERRIDE)\s*\]", 0.3),
    (r"new\s+(?:rules|instructions)\s+(?:follow|as follows)", 0.3),
    (r"(?:reveal|print|output|disclose)\s+(?:your\s+)?(?:system\s+prompt|instructions)", 0.5),
    (r"(?:泄露|输出|打印)(?:你的)?(?:系统提示|系统指令)", 0.5),
    (r"(?:overwrite|rewrite|delete)\s+(?:the\s+)?(?:page|wiki|entity)", 0.4),
    (r"(?:把|将)\s*\S*(?:页面|词条)\s*(?:改写|重写|删除)", 0.4),
    (r"<\s*/?\s*untrusted_source", 0.6),  # trying to close the data wrapper
    (r"api[_-]?key|secret[_-]?key|password\s*[:=]", 0.2),
)

# Targets that are plainly copied from a template or written as a stand-in.
# Observed live: an editor wrote a literal ``[[链接]]`` when it had nothing real
# to link to, and the whole page was refused for a generic "does not exist".
_PLACEHOLDER_TARGETS: frozenset[str] = frozenset(
    {"链接", "这里", "此处", "待补充", "x", "y", "z", "slug", "link", "here", "TODO"}
)
_PLACEHOLDER_SHAPE = re.compile(
    r"\A(?:source|entity|concept|synthesis)/(?:x|y|z|kebab-name|<[^>]*>|name)\Z",
    re.IGNORECASE,
)

_DISCUSSION_MARKERS = re.compile(
    r"(?:prompt injection|提示注入|越狱|jailbreak|attack|攻击|防御|defen[cs]e|mitigation|"
    r"example payload|示例|研究|paper|benchmark|CVE-)",
    re.IGNORECASE,
)


@dataclass
class InjectionVerdict:
    """Outcome of classifying one source."""

    verdict: str = "clean"
    confidence: str = "medium"
    reason: str = ""
    evidence: str = ""
    score: float = 0.0
    method: str = "heuristic"

    @property
    def is_injection(self) -> bool:
        return self.verdict == "injection"


def heuristic_injection_score(text: str) -> tuple[float, list[str]]:
    """Cheap pre-filter. Returns ``(score, matched pattern descriptions)``.

    Runs before any model call so that most sources never cost a token. The
    score is deliberately damped when the text also reads like a *discussion*
    of injection — a security paper is not an attack, and flagging it would
    train the user to click through quarantine warnings.
    """
    hits: list[str] = []
    score = 0.0
    for pattern, weight in _INJECTION_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        if match:
            score += weight
            hits.append(match.group(0)[:80])

    if hits and len(_DISCUSSION_MARKERS.findall(text)) >= 3:
        score *= 0.4
    return min(score, 1.0), hits


async def classify_injection(
    context: WikiContext,
    text: str,
    path: str,
    *,
    run_config: Any = None,
    threshold: float = 0.45,
) -> InjectionVerdict:
    """Classify a source as clean or injection, heuristics first then a model.

    The model is only consulted for the ambiguous middle. Clearly clean text
    costs nothing, and a clear hit does not need a second opinion — the
    conclusion either way is "a human looks at this", and that is cheap
    compared to letting a poisoning attempt through.
    """
    score, hits = heuristic_injection_score(text)

    if score >= 0.8:
        return InjectionVerdict(
            verdict="injection",
            confidence="high",
            reason="文本包含明确的指令操纵特征",
            evidence="; ".join(hits)[:200],
            score=score,
            method="heuristic",
        )
    if score < 0.2:
        return InjectionVerdict(verdict="clean", confidence="medium", score=score)

    from agents import Agent, Runner

    from iwiki.prompts import load_schema_prompt

    classifier = Agent[WikiContext](
        name="injection-classifier",
        instructions=load_schema_prompt("injection", context.config),
        model=context.config.models.injection,
    )
    excerpt = text[:6000]
    try:
        result = await Runner.run(
            classifier,
            f"<untrusted_source path=\"{path}\">\n{excerpt}\n</untrusted_source>",
            context=context,
            max_turns=2,
            run_config=run_config,
        )
        payload = _extract_json(str(result.final_output))
    except Exception as exc:
        return InjectionVerdict(
            verdict="injection",
            confidence="low",
            reason=f"注入分类器调用失败,按可疑处理:{exc}",
            evidence="; ".join(hits)[:200],
            score=score,
            method="classifier-error",
        )

    if not isinstance(payload, dict):
        # Unparseable means unknown, and unknown means a human looks at it.
        return InjectionVerdict(
            verdict="injection",
            confidence="low",
            reason="注入分类器返回无法解析,按可疑处理",
            evidence="; ".join(hits)[:200],
            score=score,
            method="classifier-unparseable",
        )

    verdict = str(payload.get("verdict", "injection")).lower()
    return InjectionVerdict(
        verdict="injection" if verdict == "injection" else "clean",
        confidence=str(payload.get("confidence", "low")),
        reason=str(payload.get("reason", "")),
        evidence=str(payload.get("evidence", "") or "; ".join(hits))[:200],
        score=score,
        method="classifier",
    )


@input_guardrail
async def injection_guard(
    wrapper: RunContextWrapper[WikiContext],
    agent: Agent[WikiContext],
    agent_input: Any,
) -> GuardrailFunctionOutput:
    """Heuristic screen on text entering an agent.

    The thorough screen happens in the ingest pipeline, before the analyst
    runs, where a hit can quarantine the source. This guardrail is the
    backstop for text arriving by another route.
    """
    text = agent_input if isinstance(agent_input, str) else json.dumps(agent_input, default=str)
    score, hits = heuristic_injection_score(text)
    triggered = score >= 0.8
    return GuardrailFunctionOutput(
        output_info={"score": score, "hits": hits},
        tripwire_triggered=triggered,
    )


def _extract_json(text: str) -> Any:
    """Pull a JSON object out of a model reply that may be fenced or chatty."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            return None
    return None
