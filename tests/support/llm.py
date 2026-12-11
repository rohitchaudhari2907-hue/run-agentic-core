"""Helpers for LLM gateway tests (offline; the fake provider only)."""

import json
from typing import Any

from run_agentic.application.llm_config import LlmAgentConfig, LlmPolicy, parse_llm_config
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.domain.agents import ExecutionContext
from run_agentic.domain.llm import (
    AttemptLog,
    AttemptOutcome,
    FinishReason,
    LlmProviderError,
    LlmResponse,
    ModelPrice,
    ModelRef,
    PriceTable,
    UsageReport,
)
from run_agentic.infrastructure.llm.fake import FakeLlmProvider, FakeStep

# A sentinel that must never appear in logs, errors or history (privacy tests).
SENTINEL = "TOP-SECRET-PROMPT-7f3a"

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}
PRIMARY = ModelRef("fake", "primary")
SECONDARY = ModelRef("fake2", "secondary")

# 1 USD per million input tokens, 2 USD per million output tokens.
PRICES = PriceTable(
    "test-prices",
    {PRIMARY: ModelPrice(1_000_000, 2_000_000), SECONDARY: ModelPrice(1_000_000, 2_000_000)},
)


def runtime_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "llm_config_version": 1,
        "model": {"provider": "fake", "name": "primary"},
        "instructions": "Answer the question.",
        "generation": {"max_output_tokens": 100},
    }
    config.update(overrides)
    return config


def policy(**overrides: Any) -> LlmPolicy:
    values: dict[str, Any] = {
        "enabled_providers": frozenset({"fake", "fake2"}),
        "allowed_models": frozenset({"fake:*", "fake2:*"}),
        "min_attempt_seconds": 0.05,
        "validation_reserve_seconds": 0.01,
        "retry_base_delay_seconds": 0.0,
        "retry_max_delay_seconds": 0.0,
        "known_providers": ("fake", "fake2"),
    }
    values.update(overrides)
    return LlmPolicy(**values)


def agent_config(pol: LlmPolicy | None = None, **overrides: Any) -> LlmAgentConfig:
    from run_agentic.domain.json_types import freeze_json_object

    return parse_llm_config(freeze_json_object(runtime_config(**overrides)), pol or policy())


def ok(text: str | None = None, *, usage: UsageReport | None = None) -> FakeStep:
    return FakeStep(
        response=LlmResponse(
            finish=FinishReason.COMPLETE,
            text=text if text is not None else json.dumps({"answer": "42"}),
            usage=usage if usage is not None else UsageReport(100, 10),
            response_model="primary-2026",
            provider_request_id="req_1",
        )
    )


def finish(reason: FinishReason) -> FakeStep:
    return FakeStep(response=LlmResponse(finish=reason, text=None, usage=UsageReport(50, 5)))


def fail(kind: AttemptOutcome, *, dispatched: bool = True, **kwargs: Any) -> FakeStep:
    return FakeStep(error=LlmProviderError(kind, dispatched=dispatched, **kwargs))


def hang() -> FakeStep:
    return FakeStep(delay=None)


def context(timeout: float = 5.0) -> ExecutionContext:
    return ExecutionContext.create(
        correlation_id="test-corr-0001", timeout_seconds=timeout, attempts=AttemptLog()
    )


class Clock:
    """A controlled monotonic clock for the execution deadline (``ExecutionContext``).

    Use the ``clock`` fixture in ``tests/unit/test_llm_gateway.py``; it patches the clock the
    domain reads, so deadlines move only when a test (or a ``TickingProvider``) says so.
    """

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class TickingProvider(FakeLlmProvider):
    """A fake provider whose every call takes ``cost`` seconds on the controlled clock."""

    def __init__(self, clock: Clock, cost: float, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._clock = clock
        self._cost = cost

    async def invoke(self, request: Any) -> Any:
        self._clock.now += self._cost
        return await super().invoke(request)


class Recorder:
    """Records back-off waits instead of sleeping (and advances the clock, if one is given)."""

    def __init__(self, clock: Clock | None = None) -> None:
        self.delays: list[float] = []
        self._clock = clock

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if self._clock is not None:
            self._clock.now += delay


def gateway(
    *scripts: list[FakeStep] | FakeLlmProvider,
    pol: LlmPolicy | None = None,
    prices: PriceTable | None = PRICES,
    sleep: Recorder | None = None,
) -> tuple[LlmGateway, list[FakeLlmProvider]]:
    """``scripts[0]`` drives provider ``fake``, ``scripts[1]`` (if any) provider ``fake2``."""
    providers = [
        s if isinstance(s, FakeLlmProvider) else FakeLlmProvider(provider=name, script=s)
        for name, s in zip(("fake", "fake2"), scripts, strict=False)
    ]
    clients = {p.provider: p for p in providers}
    return (
        LlmGateway(clients, pol or policy(), prices, sleep=sleep or Recorder(), jitter=lambda: 0.5),
        providers,
    )
