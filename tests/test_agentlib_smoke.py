"""Smoke test: does the agent layer wire up and run offline?"""

from __future__ import annotations

from helpers import write_raw
from iwiki.agentlib.factory import EditorOutput, build_analyst, build_editor
from iwiki.agentlib.provider import FakeModelProvider, fake_run_config, json_turn, tool_turn
from iwiki.agentlib.structured import run_structured
from iwiki.models import IngestPlan

BODY = "一个用于测试的概念。\n\n见 [[concept/knowledge-compilation|知识编译]]。\n"


async def test_analyst_runs_offline_and_returns_a_plan(ctx, seeded) -> None:
    write_raw(seeded, "docs/new.md", "新素材\n第二行\n第三行\n")
    plan_payload = {
        "source_slug": "source/new",
        "source_title": "新素材",
        "source_summary": "一份测试素材。",
        "entities": [],
        "concepts": [
            {
                "slug": "concept/testing",
                "type": "concept",
                "action": "create",
                "rationale": "测试用。",
                "target_sections": [],
                "evidence": ["raw/docs/new.md#L1-L3"],
            }
        ],
        "links": [{"src": "source/new", "dst": "concept/testing", "kind": "mentions"}],
        "contradictions": [],
        "needs_human": [],
    }
    provider = FakeModelProvider(
        {
            "hy4": [
                tool_turn(("read_index", {}), ("read_raw", {"path": "raw/docs/new.md"})),
                json_turn(plan_payload),
            ]
        }
    )

    analyst = build_analyst(ctx.config)
    plan = await run_structured(
        analyst,
        "分析 raw/docs/new.md",
        ctx,
        IngestPlan,
        run_config=fake_run_config(provider),
    )

    assert isinstance(plan, IngestPlan)
    assert plan.est_pages_touched == 1
    assert plan.concepts[0].slug == "concept/testing"


async def test_analyst_is_offered_no_write_tools(ctx, seeded) -> None:
    """The read/write separation, verified against the live tool list.

    This is the first of the four defenses (design §6.2 ①), and it is the one
    worth testing mechanically: the step that reads attacker-influenced source
    text must not be *able* to modify the wiki, regardless of what any prompt
    says.
    """
    provider = FakeModelProvider({"hy4": [json_turn({"source_summary": "x"})]})
    await run_structured(
        build_analyst(ctx.config),
        "分析",
        ctx,
        IngestPlan,
        run_config=fake_run_config(provider),
    )

    offered = provider.model("hy4").all_offered_tools()
    assert offered, "the analyst should have read tools"
    for forbidden in ("upsert_page", "patch_page", "flag_contradiction", "web_search"):
        assert forbidden not in offered, f"analyst must not be offered {forbidden}"
    assert "read_raw" in offered


async def test_editor_writes_a_page_and_is_offered_write_tools(ctx, seeded) -> None:
    write_raw(seeded, "docs/new.md", "新素材第一行\n第二行\n第三行\n")
    ctx.scope_slug = "concept/testing"

    provider = FakeModelProvider(
        {
            "hy4": [
                tool_turn(
                    (
                        "upsert_page",
                        {
                            "slug": "concept/testing",
                            "title": "测试概念",
                            "body": BODY,
                            "sources": ["raw/docs/new.md#L1-L3"],
                            "reason": "测试写入",
                        },
                    )
                ),
                json_turn(
                    {
                        "slug": "concept/testing",
                        "title": "测试概念",
                        "sources": ["raw/docs/new.md#L1-L3"],
                        "body": BODY,
                        "action_taken": "created",
                    }
                ),
            ]
        }
    )

    result = await run_structured(
        build_editor(ctx.config),
        "写 concept/testing",
        ctx,
        EditorOutput,
        run_config=fake_run_config(provider),
    )

    assert result.slug == "concept/testing"
    assert seeded.page_exists("concept/testing")
    assert ctx.touched == {"concept/testing"}

    offered = provider.model("hy4").all_offered_tools()
    assert {"upsert_page", "patch_page", "flag_contradiction"} <= offered


async def test_budget_is_recorded_from_usage(ctx, seeded) -> None:
    provider = FakeModelProvider(
        {"hy4": [json_turn({"source_summary": "x"}, tokens_in=1234, tokens_out=567)]}
    )
    await run_structured(
        build_analyst(ctx.config),
        "分析",
        ctx,
        IngestPlan,
        run_config=fake_run_config(provider),
    )
    assert ctx.budget.tokens_in == 1234
    assert ctx.budget.tokens_out == 567
    assert ctx.budget.calls == 1
