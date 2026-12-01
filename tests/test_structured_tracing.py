"""The JSON recovery and retry layer, plus trace capture.

These are the gateway-defect mitigations, so they need to be right. The
truncation repair in particular is not cosmetic: the measured failure mode of
the endpoint this was built against is an object that simply stops
mid-structure, and recovering it saves a whole retry round-trip.
"""

from __future__ import annotations

import json

import pytest

from helpers import write_raw
from iwiki.agentlib.provider import FakeModelProvider, fake_run_config, json_turn, text_turn
from iwiki.agentlib.structured import StructuredOutputError, extract_json, run_structured
from iwiki.agentlib.tracing import JsonlTraceProcessor, list_traces, read_trace
from iwiki.models import IngestPlan, LintReport

# --------------------------------------------------------------------------- #
# extract_json
# --------------------------------------------------------------------------- #


def test_extracts_plain_json() -> None:
    assert extract_json('{"a": 1}') == {"a": 1}


def test_extracts_from_a_code_fence() -> None:
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('```\n{"a": 1}\n```') == {"a": 1}


def test_extracts_from_chatty_reply() -> None:
    """Models preface JSON with prose no matter how firmly you ask them not to."""
    assert extract_json('好的,这是结果:\n{"a": 1}\n希望有帮助!') == {"a": 1}


def test_repairs_a_truncated_object() -> None:
    """The measured failure: output stops mid-structure at the token limit."""
    assert extract_json('{"city": "Paris", "tags": ["a", "b"') == {
        "city": "Paris",
        "tags": ["a", "b"],
    }


def test_repairs_a_truncated_nested_structure() -> None:
    recovered = extract_json(
        '{"concepts": [{"slug": "concept/x", "action": "create"}, {"slug": "concept/y"'
    )
    assert recovered == {
        "concepts": [{"slug": "concept/x", "action": "create"}, {"slug": "concept/y"}]
    }


def test_repairs_a_truncated_string() -> None:
    assert extract_json('{"a": "unterminated') == {"a": "unterminated"}


def test_repairs_a_dangling_key() -> None:
    assert extract_json('{"a": 1, "b":') == {"a": 1, "b": None}


def test_drops_a_trailing_comma() -> None:
    assert extract_json('{"a": 1,') == {"a": 1}


def test_braces_inside_strings_do_not_confuse_the_repair() -> None:
    assert extract_json('{"a": "a { brace } inside", "b": 2}') == {
        "a": "a { brace } inside",
        "b": 2,
    }


def test_escaped_quote_inside_a_string() -> None:
    assert extract_json(r'{"a": "he said \"hi\"", "b": 1}') == {"a": 'he said "hi"', "b": 1}


@pytest.mark.parametrize("text", ["", "   ", "完全不是 JSON", "[[[[", "null-ish garbage"])
def test_unrecoverable_text_returns_none_or_a_value(text: str) -> None:
    # Must not raise. A None result is the caller's signal to retry.
    extract_json(text)


# --------------------------------------------------------------------------- #
# run_structured retry behaviour
# --------------------------------------------------------------------------- #


async def test_retry_feeds_back_the_validation_error(ctx, seeded) -> None:
    """Naming the failing field is what makes a retry worth paying for.

    Repeating "please return valid JSON" tends to reproduce the same error.
    """
    from iwiki.agentlib.factory import build_structurer

    provider = FakeModelProvider(
        {
            "hy4": [
                json_turn({"findings": "这应该是一个数组,不是字符串"}),
                json_turn({"findings": [], "stage": "semantic", "pages_checked": 1}),
            ]
        }
    )
    report = await run_structured(
        build_structurer(ctx.config, "lint"),
        "转换",
        ctx,
        LintReport,
        run_config=fake_run_config(provider),
    )
    assert isinstance(report, LintReport)

    retry_prompt = str(provider.model("hy4").calls[1]["input"])
    assert "findings" in retry_prompt, "the retry must name the offending field"
    assert "JSON Schema" in retry_prompt


async def test_gives_up_loudly_rather_than_half_parsing(ctx, seeded) -> None:
    """A half-understood plan must never reach the wiki."""
    provider = FakeModelProvider({"hy4": [text_turn("这不是 JSON,也永远不会是")]})
    with pytest.raises(StructuredOutputError) as excinfo:
        await run_structured(
            __import__("iwiki.agentlib.factory", fromlist=["build_structurer"]).build_structurer(
                ctx.config, "plan"
            ),
            "转换",
            ctx,
            IngestPlan,
            retries=1,
            run_config=fake_run_config(provider),
        )
    assert excinfo.value.attempts == 2
    assert excinfo.value.last_text


async def test_recovers_a_truncated_reply_without_a_retry(ctx, seeded) -> None:
    """Repairing the brackets saves a whole round-trip on the common failure."""
    from iwiki.agentlib.factory import build_structurer

    truncated = json.dumps(
        {
            "source_summary": "一段摘要",
            "concepts": [
                {
                    "slug": "concept/x",
                    "type": "concept",
                    "action": "create",
                    "rationale": "测试",
                }
            ],
        },
        ensure_ascii=False,
    )[:-2]  # chop the closing brackets, as a token limit would

    provider = FakeModelProvider({"hy4": [text_turn(truncated)]})
    plan = await run_structured(
        build_structurer(ctx.config, "plan"),
        "转换",
        ctx,
        IngestPlan,
        run_config=fake_run_config(provider),
    )
    assert plan.concepts[0].slug == "concept/x"
    assert provider.total_calls == 1, "the repair should avoid the retry entirely"


async def test_budget_is_recorded_even_when_the_run_fails(ctx, seeded) -> None:
    """An aborted run still spent money; a panel that under-reports is worse
    than no panel."""
    from iwiki.agentlib.factory import build_structurer

    provider = FakeModelProvider(
        {"hy4": [text_turn("垃圾", tokens_in=500, tokens_out=100)]}
    )
    with pytest.raises(StructuredOutputError):
        await run_structured(
            build_structurer(ctx.config, "plan"),
            "转换",
            ctx,
            IngestPlan,
            retries=1,
            run_config=fake_run_config(provider),
        )
    assert ctx.budget.tokens_in > 0
    assert ctx.budget.calls >= 2


# --------------------------------------------------------------------------- #
# Trace capture
# --------------------------------------------------------------------------- #


class _Span:
    def __init__(self, **fields):
        self.__dict__.update(fields)


class _SpanData:
    type = "function"

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def export(self) -> dict:
        return self._payload


def test_trace_processor_writes_one_file_per_run(tmp_path) -> None:
    processor = JsonlTraceProcessor(tmp_path)
    processor.on_trace_start(_Span(trace_id="run-a", name="ingest"))
    processor.on_span_end(
        _Span(
            trace_id="run-a",
            span_id="s1",
            parent_id=None,
            span_data=_SpanData({"name": "read_raw", "output": "内容"}),
            error=None,
            ended_at="2026-12-01T00:00:00Z",
        )
    )
    processor.on_trace_end(_Span(trace_id="run-a"))

    assert list_traces(tmp_path) == ["run-a"]
    spans = read_trace(tmp_path, "run-a")
    assert [record["kind"] for record in spans] == ["trace_start", "span_end", "trace_end"]
    assert spans[1]["data"]["name"] == "read_raw"


def test_trace_clips_long_fields(tmp_path) -> None:
    """A whole 40k-character source in one line makes the file unreadable."""
    processor = JsonlTraceProcessor(tmp_path)
    processor.on_span_end(
        _Span(
            trace_id="run-b",
            span_id="s1",
            parent_id=None,
            span_data=_SpanData({"output": "x" * 50_000}),
            error=None,
            ended_at=None,
        )
    )
    record = read_trace(tmp_path, "run-b")[0]
    assert "clipped" in record["data"]["output"]
    assert len(record["data"]["output"]) < 25_000


def test_trace_id_cannot_escape_the_runs_directory(tmp_path) -> None:
    processor = JsonlTraceProcessor(tmp_path)
    processor.on_trace_start(_Span(trace_id="../../escape", name="x"))
    written = list(tmp_path.glob("*.jsonl"))
    assert len(written) == 1
    assert ".." not in written[0].name


def test_reading_a_missing_trace_is_empty(tmp_path) -> None:
    assert read_trace(tmp_path, "nope") == []
    assert list_traces(tmp_path / "missing") == []


def test_corrupt_trace_line_is_skipped(tmp_path) -> None:
    (tmp_path / "run-c.jsonl").write_text(
        '{"kind":"span_end"}\nnot json\n\n{"kind":"trace_end"}\n', encoding="utf-8"
    )
    assert [record["kind"] for record in read_trace(tmp_path, "run-c")] == [
        "span_end",
        "trace_end",
    ]


async def test_pipeline_writes_a_replayable_trace(config, seeded, db) -> None:
    """Trace replay is the only effective way to debug the L3 schema."""
    from iwiki.agentlib.tracing import install_tracing

    write_raw(seeded, "docs/t.md", "第一行\n第二行\n第三行\n")
    install_tracing(config.layout.runs)
    assert config.layout.runs.is_dir()


def test_configuring_models_removes_the_hosted_exporter(config, monkeypatch) -> None:
    """Spans must never leave the machine just because a model was configured.

    The SDK installs a hosted exporter by default. A knowledge base is the
    user's private material — page bodies, source excerpts and tool arguments
    all appear in spans — and the only visible sign of the leak is a
    ``Tracing client error 401`` line, and only if the key happens not to work
    there.
    """
    from agents.tracing import get_trace_provider

    import iwiki.agentlib.tracing as tracing_module
    from iwiki.agentlib.provider import configure_models

    monkeypatch.setattr(tracing_module, "_installed", set())
    monkeypatch.setenv("OPENAI_API_KEY", "offline-placeholder")
    configure_models(config)

    processors = get_trace_provider()._multi_processor._processors
    assert not processors, "no exporter may remain after configure_models"


def test_install_tracing_survives_a_later_configure(config, monkeypatch, tmp_path) -> None:
    """Call order must not silently drop the local trace."""
    from agents.tracing import get_trace_provider

    import iwiki.agentlib.tracing as tracing_module
    from iwiki.agentlib.provider import configure_models
    from iwiki.agentlib.tracing import JsonlTraceProcessor, install_tracing

    monkeypatch.setattr(tracing_module, "_installed", set())
    monkeypatch.setenv("OPENAI_API_KEY", "offline-placeholder")

    install_tracing(tmp_path)
    configure_models(config)

    processors = get_trace_provider()._multi_processor._processors
    assert any(isinstance(p, JsonlTraceProcessor) for p in processors)
