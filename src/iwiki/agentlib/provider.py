"""Model wiring: the real gateway, and a deterministic offline stand-in.

Two providers live here.

``configure_models`` points the SDK at whatever OpenAI-compatible endpoint
``OPENAI_BASE_URL`` names. The key is read from the environment and never
written anywhere.

``FakeModelProvider`` is the more interesting one. It replays a scripted
sequence of tool calls and final outputs, which lets the *entire* ingest, query
and lint pipeline — every guardrail, the approval gate, the git branch flow, the
reconcile step — run in a test with no network and no spend. That matters
beyond convenience: the central engineering claim of this design is that these
pipelines are **deterministically orchestrated** rather than model-driven
(design §4.1), and a fake model is the only way to actually assert that claim.
If the orchestration secretly depended on the model choosing what to do next,
these tests would not pass.
"""

from __future__ import annotations

import json
import threading
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from agents import (
    Model,
    ModelProvider,
    ModelSettings,
    OpenAIChatCompletionsModel,
    OpenAIResponsesModel,
    RunConfig,
    set_default_openai_api,
    set_default_openai_client,
)
from agents.items import ModelResponse, TResponseInputItem, TResponseStreamEvent
from agents.models.interface import ModelTracing
from agents.usage import Usage
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

from iwiki.config import IwikiConfig

__all__ = [
    "FakeModel",
    "FakeModelProvider",
    "FakeTurn",
    "configure_models",
    "fake_run_config",
    "json_turn",
    "text_turn",
    "tool_turn",
]

_configured: dict[str, bool] = {}


def configure_models(config: IwikiConfig, *, api: str | None = None) -> None:
    """Point the SDK at the configured endpoint.

    The Responses API is the SDK's native path and the right default against
    OpenAI itself. Against a third-party gateway it frequently is not: the one
    this was built for fails with ``[SSL] record layer failure`` on
    ``/responses`` while serving ``/chat/completions`` correctly. So when a
    custom ``OPENAI_BASE_URL`` is set, Chat Completions is the default — the
    conservative choice, since every OpenAI-compatible gateway implements it.
    Override with ``[models] api`` in ``iwiki.toml`` or ``IWIKI_MODELS__API``.

    Tracing is left *enabled* but its processors are replaced by
    :func:`iwiki.agentlib.tracing.install_tracing`, which writes spans to
    ``.iwiki/runs/`` and drops the hosted exporter. Disabling tracing outright
    would also silence the local trace, and the local trace is the only
    effective way to debug the L3 schema.
    """
    from openai import AsyncOpenAI

    key = config.api_key
    if not key:
        raise RuntimeError(
            "OPENAI_API_KEY is not set. Export it in your shell; iwiki never "
            "stores it on disk."
        )

    base_url = config.base_url
    client = AsyncOpenAI(api_key=key, base_url=base_url) if base_url else AsyncOpenAI(api_key=key)
    set_default_openai_client(client, use_for_tracing=False)

    selected = api or config.models.api
    if selected == "auto":
        selected = "chat_completions" if base_url else "responses"
    if selected in {"responses", "chat_completions"}:
        set_default_openai_api(selected)  # type: ignore[arg-type]
    _configured["api"] = selected


def build_model(model_name: str, *, use_chat_completions: bool = False) -> Model:
    """Construct a model object explicitly, bypassing the default provider."""
    from openai import AsyncOpenAI

    client = AsyncOpenAI()
    if use_chat_completions:
        return OpenAIChatCompletionsModel(model=model_name, openai_client=client)
    return OpenAIResponsesModel(model=model_name, openai_client=client)


# --------------------------------------------------------------------------- #
# Offline fake model
# --------------------------------------------------------------------------- #


@dataclass
class FakeTurn:
    """One scripted model turn.

    A turn either calls tools or produces a final message. Scripting tool calls
    explicitly is what makes the fake useful: a test can assert that the editor
    reached for ``patch_page`` rather than ``upsert_page``, or that the analyst
    never had a write tool to reach for in the first place.
    """

    text: str | None = None
    tool_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    tokens_in: int = 100
    tokens_out: int = 50


def text_turn(text: str, **kwargs: Any) -> FakeTurn:
    return FakeTurn(text=text, **kwargs)


def json_turn(payload: Any, **kwargs: Any) -> FakeTurn:
    """A final turn whose text is JSON — how a structured output arrives."""
    return FakeTurn(text=json.dumps(payload, ensure_ascii=False), **kwargs)


def tool_turn(*calls: tuple[str, dict[str, Any]], **kwargs: Any) -> FakeTurn:
    return FakeTurn(tool_calls=list(calls), **kwargs)


class FakeModel(Model):
    """Replays scripted turns in order, recording what it was asked.

    Turns can be routed by input content. That is not a convenience: stage ④
    runs one editor per page *in parallel*, all against the same model name, so
    a single ordered queue would be consumed in nondeterministic interleaving.
    Routing on the page slug in the task text lets a test script each page
    independently and still exercise the real concurrent path.

    When a script runs out it repeats its last turn rather than raising, so an
    under-specified script fails on the assertion a test cares about instead of
    on a confusing ``StopIteration`` from inside the runner.
    """

    def __init__(
        self,
        turns: Sequence[FakeTurn],
        *,
        name: str = "fake",
        routes: dict[str, Sequence[FakeTurn]] | None = None,
    ) -> None:
        if not turns and not routes:
            raise ValueError("FakeModel needs at least one turn or route")
        self._turns = list(turns)
        self._index = 0
        self._routes = {key: list(value) for key, value in (routes or {}).items()}
        self._route_index: dict[str, int] = dict.fromkeys(self._routes, 0)
        self._lock = threading.Lock()
        self.name = name
        self.calls: list[dict[str, Any]] = []
        """One entry per invocation: instructions, input, and offered tool names.
        Tests assert on the *offered tools* to prove read/write separation."""

    # -- introspection used by tests ---------------------------------------- #

    @property
    def turns_consumed(self) -> int:
        return self._index

    def offered_tools(self, call_index: int = -1) -> set[str]:
        return set(self.calls[call_index]["tools"])

    def all_offered_tools(self) -> set[str]:
        return {name for call in self.calls for name in call["tools"]}

    def _next_turn(self, conversation: str) -> FakeTurn:
        with self._lock:
            for key, turns in self._routes.items():
                if key in conversation:
                    position = self._route_index[key]
                    self._route_index[key] = position + 1
                    return turns[min(position, len(turns) - 1)]
            if not self._turns:
                raise AssertionError(
                    f"FakeModel({self.name}) has no unrouted script, and no route "
                    f"matched. Routes: {sorted(self._routes)}"
                )
            position = self._index
            self._index = position + 1
            return self._turns[min(position, len(self._turns) - 1)]

    # -- Model interface ---------------------------------------------------- #

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Any],
        output_schema: Any,
        handoffs: list[Any],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: Any = None,
        **_: Any,
    ) -> ModelResponse:
        conversation = json.dumps(input, default=str, ensure_ascii=False)
        self.calls.append(
            {
                "instructions": system_instructions or "",
                "input": input,
                "tools": [getattr(tool, "name", repr(tool)) for tool in tools],
                "has_output_schema": output_schema is not None,
            }
        )

        turn = self._next_turn(conversation)
        sequence = len(self.calls)

        output: list[Any] = []
        for index, (tool_name, arguments) in enumerate(turn.tool_calls):
            output.append(
                ResponseFunctionToolCall(
                    id=f"ft_{sequence}_{index}",
                    call_id=f"call_{sequence}_{index}",
                    name=tool_name,
                    arguments=json.dumps(arguments, ensure_ascii=False),
                    type="function_call",
                )
            )
        if turn.text is not None:
            output.append(
                ResponseOutputMessage(
                    id=f"msg_{sequence}",
                    role="assistant",
                    status="completed",
                    type="message",
                    content=[
                        ResponseOutputText(text=turn.text, type="output_text", annotations=[])
                    ],
                )
            )

        return ModelResponse(
            output=output,
            usage=Usage(
                requests=1,
                input_tokens=turn.tokens_in,
                output_tokens=turn.tokens_out,
                total_tokens=turn.tokens_in + turn.tokens_out,
            ),
            response_id=f"resp_{sequence}",
        )

    async def stream_response(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncIterator[TResponseStreamEvent]:
        """Streaming is not scripted; the non-streaming path covers the logic."""
        raise NotImplementedError("FakeModel does not stream; use get_response")

    def get_default_model_settings(self) -> ModelSettings | None:
        return None

    def get_retry_advice(self, request: Any) -> Any:
        return None

    def close(self) -> None:
        return None


class FakeModelProvider(ModelProvider):
    """Serves a :class:`FakeModel` per model name, scripted per agent role.

    Keying by model name is what lets one script drive a pipeline that uses
    different models for different stages — the analyst/editor/injection
    tiering of design §8 — while keeping each stage's turns separate.
    """

    def __init__(
        self,
        scripts: dict[str, Sequence[FakeTurn]] | None = None,
        *,
        default: Sequence[FakeTurn] | None = None,
        routes: dict[str, Sequence[FakeTurn]] | None = None,
    ) -> None:
        """
        Args:
            scripts: Ordered turns per model name.
            default: Turns for a model name with no script.
            routes: Turns selected by a substring of the conversation — the way
                to script parallel per-page editor runs deterministically.
        """
        self._scripts = {name: list(turns) for name, turns in (scripts or {}).items()}
        self._default = list(default or [text_turn("{}")])
        self._routes = {key: list(value) for key, value in (routes or {}).items()}
        self.models: dict[str, FakeModel] = {}

    def get_model(self, model_name: str | None) -> Model:
        key = model_name or "default"
        if key not in self.models:
            self.models[key] = FakeModel(
                self._scripts.get(key, self._default), name=key, routes=self._routes
            )
        return self.models[key]

    def model(self, model_name: str) -> FakeModel:
        """The FakeModel for a name, for post-run assertions."""
        return self.models[model_name]  # type: ignore[return-value]

    @property
    def total_calls(self) -> int:
        return sum(len(model.calls) for model in self.models.values())


def fake_run_config(provider: FakeModelProvider) -> RunConfig:
    """A ``RunConfig`` that routes every model call to *provider*.

    ``RunConfig.model_provider`` is the injection point the pipelines accept, so
    swapping in the fake requires no production-code branch on "are we testing"
    — the orchestration under test is byte-for-byte the orchestration that runs
    against the real gateway.
    """
    return RunConfig(model_provider=provider, tracing_disabled=True)
