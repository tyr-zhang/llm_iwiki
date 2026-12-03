"""Running agents with budget accounting and resilient structured output.

Why this module exists: the gateway iwiki was first deployed against *accepts*
``response_format: json_schema`` with ``strict: true`` and then ignores it —
measured behaviour, not speculation. A request for a two-field object came back
as ``{"city": "Paris"`` followed by whitespace until the token limit, with the
second field missing and the JSON never closed.

That makes ``output_type`` alone unsafe to build a pipeline on. So every
structured stage runs through :func:`run_structured`, which:

1. keeps ``output_type`` declared, so against a compliant endpoint (real
   OpenAI) this layer costs nothing and changes nothing;
2. validates the result with Pydantic and, on failure, retries while feeding
   the **validation error itself** back to the model — far more effective than
   repeating the original instruction;
3. falls back to extracting JSON from a plain text reply, for endpoints that
   ignore the schema parameter entirely;
4. and if all of that fails, raises rather than writing a half-parsed plan.

Point 4 is the important one. A partially understood ingest plan must never
reach the wiki — the source is marked ``needs_human`` instead.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from agents import (
    Agent,
    ModelBehaviorError,
    RawResponsesStreamEvent,
    RunItemStreamEvent,
    Runner,
)
from agents.exceptions import (
    AgentsException,
    InputGuardrailTripwireTriggered,
    OutputGuardrailTripwireTriggered,
)
from pydantic import BaseModel, ValidationError

from iwiki.context import WikiContext

__all__ = [
    "GuardrailRejection",
    "StructuredOutputError",
    "extract_json",
    "run_agent",
    "run_agent_streamed",
    "run_structured",
    "structure_task",
]

_MAX_FEEDBACK_CHARS = 1500


class StructuredOutputError(RuntimeError):
    """The model never produced a valid object for the required schema."""

    def __init__(self, message: str, *, attempts: int, last_text: str = "") -> None:
        super().__init__(message)
        self.attempts = attempts
        self.last_text = last_text


class GuardrailRejection(RuntimeError):
    """A guardrail tripwire fired. Carries the mechanical problem list."""

    def __init__(self, message: str, *, problems: list[str], stage: str) -> None:
        super().__init__(message)
        self.problems = problems
        self.stage = stage


async def research_then_structure[ModelT: BaseModel](
    research_agent: Agent[WikiContext],
    structurer: Agent[WikiContext],
    task: str,
    context: WikiContext,
    output_type: type[ModelT],
    *,
    max_turns: int = 14,
    run_config: Any = None,
    stage: str = "",
    accept: Callable[[ModelT], str | None] | None = None,
) -> tuple[ModelT, str]:
    """Investigate with tools, then convert the findings into a typed object.

    Two calls instead of one, for a reason that is both practical and
    principled.

    **Practical:** on the gateway this was built against, sending
    ``response_format: json_schema`` suppresses tool calling entirely —
    measured, not assumed. Asked to read a file and summarize it, the model
    returns ``{"summary": "I'll start by reading the requested file…"}`` and
    never calls the tool. An agent cannot both research and emit a schema in
    one pass, so the two jobs are separated.

    **Principled:** this is the split the design already argues for (§4.2) —
    separating "read the document" from "write the wiki" measurably improves
    quality, because the model settles what it thinks before it has to commit
    to a form. The structurer also has **no tools at all**, so it can only
    reshape findings, never go gather more.

    Returns ``(typed object, research notes)``. The notes are kept for the log
    and the trace viewer: when a plan looks wrong, the question is what the
    model actually read and concluded.
    """
    label = stage or research_agent.name

    research = await run_agent(
        research_agent, task, context, max_turns=max_turns, run_config=run_config, stage=label
    )
    notes = str(research.final_output or "").strip()
    if not notes:
        raise StructuredOutputError(
            f"{label}: research phase produced no findings", attempts=1
        )

    structured = await run_structured(
        structurer,
        structure_task(notes, output_type),
        context,
        output_type,
        retries=2,
        max_turns=2,
        run_config=run_config,
        stage=f"{label}:structure",
        accept=accept,
    )
    return structured, notes


def structure_task(notes: str, output_type: type[BaseModel]) -> str:
    schema = json.dumps(output_type.model_json_schema(), ensure_ascii=False)[:6000]
    return (
        "把下面的调研记录转换成一个 JSON 对象。\n\n"
        "**规则:**\n"
        "- 只使用调研记录里已有的信息。**不要新增任何记录里没有的内容** ——\n"
        "  你没有工具,无法核实,编出来的东西会在写入时被机械校验拒绝。\n"
        "- 记录里缺某个字段的信息时,用空值/空数组,不要猜。\n"
        "- 只输出 JSON 对象本身:不要代码块围栏,不要前后解释。\n\n"
        f"**目标 JSON Schema:**\n```json\n{schema}\n```\n\n"
        f"**调研记录:**\n\n{notes}\n"
    )


async def run_agent(
    agent: Agent[WikiContext],
    agent_input: Any,
    context: WikiContext,
    *,
    max_turns: int = 12,
    run_config: Any = None,
    stage: str = "",
):
    """Run one agent, record its token usage, and normalize its failures.

    Budget accounting happens here rather than in a hook so that a run's cost
    is recorded even when the run ends in a tripwire — an aborted run still
    spent money, and a cost panel that under-reports failures is worse than no
    panel.
    """
    try:
        result = await Runner.run(
            agent,
            agent_input,
            context=context,
            max_turns=max_turns,
            run_config=run_config,
        )
    except (InputGuardrailTripwireTriggered, OutputGuardrailTripwireTriggered) as exc:
        _record_usage(agent, context, getattr(exc, "run_data", None))
        problems = _guardrail_problems(exc)
        raise GuardrailRejection(
            f"{stage or agent.name}: guardrail refused this output — "
            + "; ".join(problems),
            problems=problems,
            stage=stage or agent.name,
        ) from exc

    _record_usage(agent, context, result)
    return result


async def run_agent_streamed(
    agent: Agent[WikiContext],
    agent_input: Any,
    context: WikiContext,
    *,
    max_turns: int = 12,
    run_config: Any = None,
    stage: str = "",
    on_delta=None,
    on_tool=None,
):
    """Run one agent with its output streamed turn by turn.

    Same contract as :func:`run_agent` — usage recorded, tripwires normalized —
    plus two progress channels for the caller:

    * ``on_delta(text)`` — raw text deltas as the model writes. Draft-quality
      by design: the authoritative output is still the run's final result, and
      every quality gate still applies to *that*. Deltas exist so a human
      waiting on a minutes-long query sees the answer forming instead of a
      spinner.
    * ``on_tool(name, arguments)`` — a tool was called; the arguments are
      already-parsed JSON. Emitted when the call is *made*, not when it
      returns, which is the right moment for "reading page X…" progress.

    Guardrails raise during stream iteration, so the tripwire handling wraps
    the whole loop rather than a single await.
    """
    try:
        result = Runner.run_streamed(
            agent,
            agent_input,
            context=context,
            max_turns=max_turns,
            run_config=run_config,
        )
        async for event in result.stream_events():
            if isinstance(event, RawResponsesStreamEvent):
                raw = event.data
                if (
                    on_delta is not None
                    and getattr(raw, "type", None) == "response.output_text.delta"
                ):
                    delta = getattr(raw, "delta", "")
                    if delta:
                        on_delta(delta)
            elif isinstance(event, RunItemStreamEvent) and event.name == "tool_called" and on_tool:
                call = getattr(event.item, "raw_item", None)
                name = getattr(call, "name", "")
                try:
                    arguments = json.loads(getattr(call, "arguments", "{}") or "{}")
                except json.JSONDecodeError:
                    arguments = {}
                if name:
                    on_tool(str(name), arguments if isinstance(arguments, dict) else {})
    except (InputGuardrailTripwireTriggered, OutputGuardrailTripwireTriggered) as exc:
        _record_usage(agent, context, getattr(exc, "run_data", None))
        problems = _guardrail_problems(exc)
        raise GuardrailRejection(
            f"{stage or agent.name}: guardrail refused this output — "
            + "; ".join(problems),
            problems=problems,
            stage=stage or agent.name,
        ) from exc

    _record_usage(agent, context, result)
    return result


async def run_structured[ModelT: BaseModel](
    agent: Agent[WikiContext],
    agent_input: str,
    context: WikiContext,
    output_type: type[ModelT],
    *,
    retries: int = 2,
    max_turns: int = 12,
    run_config: Any = None,
    stage: str = "",
    accept: Callable[[ModelT], str | None] | None = None,
) -> ModelT:
    """Run *agent* until it yields a valid *output_type*, or give up loudly.

    Args:
        retries: Extra attempts after the first. Each retry includes the
            previous validation error, so the model is correcting a specific
            defect rather than guessing again.
        accept: Optional semantic check, returning a complaint string to
            reject on. Schema validity is not sufficient: an *empty*
            ``IngestPlan`` validates perfectly, and on a loose endpoint that
            is exactly what comes back — so without this hook a whole
            analysis gets silently discarded as a well-formed nothing.
    """
    label = stage or agent.name
    attempt_input = agent_input
    last_text = ""
    errors: list[str] = []

    for attempt in range(retries + 1):
        try:
            result = await run_agent(
                agent,
                attempt_input,
                context,
                max_turns=max_turns,
                run_config=run_config,
                stage=label,
            )
            parsed = _coerce(result.final_output, output_type)
            if parsed is not None:
                complaint = accept(parsed) if accept is not None else None
                if complaint is None:
                    return parsed
                last_text = str(result.final_output)[:_MAX_FEEDBACK_CHARS]
                reason = complaint
            else:
                last_text = str(result.final_output)
                reason = "reply was not a valid object for the required schema"
        except ModelBehaviorError as exc:
            # The SDK raises this when the endpoint ignored the schema.
            last_text = str(exc)
            reason = f"malformed structured output: {exc}"
        except ValidationError as exc:
            last_text = str(exc)
            reason = _format_validation_error(exc)
        except GuardrailRejection:
            raise
        except AgentsException as exc:
            last_text = str(exc)
            reason = f"run failed: {exc}"

        errors.append(reason)
        if attempt == retries:
            break

        context.note(f"{label}: retrying after invalid output ({reason[:120]})")
        attempt_input = _with_correction(agent_input, reason, last_text, output_type)

    raise StructuredOutputError(
        f"{label}: no valid {output_type.__name__} after {retries + 1} attempt(s). "
        f"Last problem: {errors[-1] if errors else 'unknown'}",
        attempts=retries + 1,
        last_text=last_text[:2000],
    )


# --------------------------------------------------------------------------- #
# Coercion
# --------------------------------------------------------------------------- #


def _coerce[ModelT: BaseModel](value: Any, output_type: type[ModelT]) -> ModelT | None:
    """Turn whatever came back into *output_type*, or None.

    Accepts the already-parsed model (compliant endpoint), a dict, or text
    containing JSON (endpoint that ignored the schema).
    """
    if isinstance(value, output_type):
        return value
    if isinstance(value, BaseModel):
        return output_type.model_validate(value.model_dump())
    if isinstance(value, dict):
        return output_type.model_validate(value)
    if isinstance(value, str):
        payload = extract_json(value)
        if isinstance(payload, dict):
            return output_type.model_validate(payload)
    return None


def extract_json(text: str) -> Any:
    """Recover a JSON value from a reply that may be fenced, chatty, or truncated.

    The truncation repair is not cosmetic: the gateway's most common failure is
    an object that simply stops mid-structure, and closing the open brackets
    recovers a usable plan often enough to save a retry.
    """
    cleaned = text.strip()
    if not cleaned:
        return None

    fenced = re.search(r"```(?:json)?\s*(.+?)\s*```", cleaned, re.DOTALL)
    if fenced:
        cleaned = fenced.group(1).strip()

    for candidate in _json_candidates(cleaned):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    return None


def _json_candidates(text: str):
    yield text
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        yield text[start : end + 1]
    if start >= 0:
        truncated = text[start:]
        repaired = _close_open_brackets(truncated)
        if repaired != truncated:
            yield repaired


def _close_open_brackets(text: str) -> str:
    """Append the closers a truncated JSON object is missing."""
    stack: list[str] = []
    in_string = False
    escaped = False
    for char in text:
        if escaped:
            escaped = False
            continue
        if char == "\\" and in_string:
            escaped = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char in "{[":
            stack.append(char)
        elif char in "}]" and stack:
            stack.pop()

    if not stack and not in_string:
        return text
    repaired = text.rstrip()
    if in_string:
        repaired += '"'
    # A trailing comma or dangling key is unrecoverable; drop back to the last
    # complete element before closing.
    repaired = re.sub(r",\s*$", "", repaired)
    repaired = re.sub(r':\s*$', ": null", repaired)
    for opener in reversed(stack):
        repaired += "}" if opener == "{" else "]"
    return repaired


# --------------------------------------------------------------------------- #
# Retry feedback
# --------------------------------------------------------------------------- #


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors()[:8]:
        location = ".".join(str(item) for item in error.get("loc", ()))
        parts.append(f"{location or '(root)'}: {error.get('msg', 'invalid')}")
    return "schema validation failed — " + "; ".join(parts)


def _with_correction(
    original: str, reason: str, last_text: str, output_type: type[BaseModel]
) -> str:
    """Build the retry prompt: the original task plus the specific defect.

    Naming the exact field that failed is what makes a retry worth paying for;
    repeating "please return valid JSON" usually reproduces the same error.
    """
    schema = json.dumps(output_type.model_json_schema(), ensure_ascii=False)[:3000]
    excerpt = last_text[:_MAX_FEEDBACK_CHARS]
    return (
        f"{original}\n\n"
        "---\n\n"
        "# 上一次输出被拒绝,请修正后重新输出\n\n"
        f"**问题**:{reason}\n\n"
        f"**你上次的输出(截断)**:\n```\n{excerpt}\n```\n\n"
        f"**必须严格符合的 JSON Schema**:\n```json\n{schema}\n```\n\n"
        "要求:只输出一个 JSON 对象。不要代码块围栏,不要解释文字,"
        "不要省略任何必填字段。确保所有括号闭合。"
    )


# --------------------------------------------------------------------------- #
# Usage and guardrail plumbing
# --------------------------------------------------------------------------- #


def _record_usage(agent: Agent[WikiContext], context: WikiContext, result: Any) -> None:
    wrapper = getattr(result, "context_wrapper", None)
    usage = getattr(wrapper, "usage", None)
    if usage is None:
        return
    model = agent.model if isinstance(agent.model, str) else getattr(agent.model, "name", "?")
    context.budget.record(
        str(model),
        int(getattr(usage, "input_tokens", 0) or 0),
        int(getattr(usage, "output_tokens", 0) or 0),
    )


def _guardrail_problems(exc: Exception) -> list[str]:
    """Pull the mechanical problem list out of a tripwire exception."""
    result = getattr(exc, "guardrail_result", None)
    info = getattr(getattr(result, "output", None), "output_info", None)
    if isinstance(info, dict):
        problems = info.get("problems")
        if isinstance(problems, list) and problems:
            return [str(item) for item in problems]
        overage = info.get("overage")
        if overage:
            return [str(overage)]
        hits = info.get("hits")
        if hits:
            return [f"suspected prompt injection: {item}" for item in hits]
    return [str(exc)]
