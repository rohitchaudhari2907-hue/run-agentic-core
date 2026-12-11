"""The LLM gateway error, retry and fallback matrix (specification 004, section 3), offline.

Providers are scripted fakes; nothing touches the network. Deadline behaviour uses a controlled
clock (``clock`` fixture) and back-off waits are recorded rather than slept. For every retry or
fallback decision the tests assert the provider call count, the route order, the recorded
attempts, the usage and the final outcome.
"""

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from support.llm import (
    OUTPUT_SCHEMA,
    PRIMARY,
    SECONDARY,
    SENTINEL,
    Clock,
    Recorder,
    TickingProvider,
    agent_config,
    context,
    fail,
    finish,
    gateway,
    hang,
    ok,
    policy,
)

from run_agentic.domain import agents as agents_module
from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentOutputInvalidError,
    AgentTimeoutError,
    ErrorIssue,
    LlmBudgetExceededError,
    LlmContentFilteredError,
    LlmInputTooLargeError,
    LlmOutcomeUnknownError,
    LlmOutputIncompleteError,
    LlmProviderAuthError,
    LlmProviderNotConfiguredError,
    LlmProviderUnavailableError,
    LlmQuotaExhaustedError,
    LlmRateLimitedError,
    LlmRefusedError,
    LlmRequestRejectedError,
    LlmRouteNotAllowedError,
    RunAgenticError,
)
from run_agentic.domain.json_types import freeze_json_object
from run_agentic.domain.llm import (
    AttemptLog,
    AttemptOutcome,
    FinishReason,
    LlmResponse,
    ProviderCapabilities,
    UsageReport,
    UsageStatus,
)
from run_agentic.infrastructure.llm.fake import FakeLlmProvider, FakeStep

INPUT = freeze_json_object({"question": "What is six times seven?"})
SCHEMA = freeze_json_object(OUTPUT_SCHEMA)
FALLBACK = [{"provider": "fake2", "name": "secondary"}]
O = AttemptOutcome  # noqa: E741 - short alias keeps the expectation lists readable

# A 0.5 s reserve for output validation and a 1 s minimum attempt, so deadline arithmetic is exact.
DEADLINE_POLICY = policy(
    fallback_enabled=True, min_attempt_seconds=1.0, validation_reserve_seconds=0.5
)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Controls the clock that ``ExecutionContext`` reads for its deadline."""
    controlled = Clock()
    monkeypatch.setattr(agents_module, "time", SimpleNamespace(monotonic=controlled.monotonic))
    return controlled


async def run(gw: Any, config: Any = None, ctx: Any = None) -> Any:
    ctx = ctx or context()
    result = await gw.generate(config or agent_config(), SCHEMA, INPUT, ctx, ctx.attempts)
    return result, ctx.attempts


async def run_error(
    gw: Any, error: type[RunAgenticError], config: Any = None, ctx: Any = None
) -> Any:
    ctx = ctx or context()
    with pytest.raises(error) as info:
        await gw.generate(config or agent_config(), SCHEMA, INPUT, ctx, ctx.attempts)
    return info.value, ctx.attempts


def outcomes(log: AttemptLog) -> list[AttemptOutcome]:
    return [r.outcome for r in log.records()]


def routes(log: AttemptLog) -> list[Any]:
    return [r.model for r in log.records()]


# --- success ----------------------------------------------------------------------------------


async def test_success_returns_parsed_output_usage_and_cost() -> None:
    gw, (fake,) = gateway([ok()])
    result, log = await run(gw)
    assert dict(result.data) == {"answer": "42"}
    assert result.model == PRIMARY
    (attempt,) = log.records()
    assert attempt.outcome is O.SUCCEEDED
    assert attempt.usage == UsageReport(100, 10)
    assert attempt.estimated_cost_micros == 120  # 100 x 1 + 10 x 2 micro-dollars
    assert attempt.response_model == "primary-2026"
    assert attempt.provider_request_id == "req_1"
    summary = log.summary()
    assert summary is not None
    assert summary.usage_status is UsageStatus.REPORTED
    assert summary.price_table_id == "test-prices"
    assert fake.calls == 1


async def test_request_carries_config_limits_and_the_deadline_slice() -> None:
    gw, (fake,) = gateway([ok()])
    config = agent_config(generation={"max_output_tokens": 33, "temperature": 0.2})
    await run(gw, config, context(timeout=2))
    (request,) = fake.requests
    assert request.max_output_tokens == 33
    assert request.temperature == 0.2
    assert request.strict_output
    assert 0 < request.timeout_seconds < 2  # remaining time minus the validation reserve


# --- usage: unknown is not zero ---------------------------------------------------------------


async def test_measured_zero_usage_is_distinct_from_missing_usage() -> None:
    zero_gw, _ = gateway([ok(usage=UsageReport(0, 0))])
    _, zero_log = await run(zero_gw)
    missing_gw, _ = gateway([ok(usage=UsageReport())])
    _, missing_log = await run(missing_gw)

    zero, missing = zero_log.records()[0], missing_log.records()[0]
    assert zero.usage.known
    assert (zero.usage.input_tokens, zero.usage.output_tokens) == (0, 0)
    assert zero.estimated_cost_micros == 0  # a measured zero costs zero, and that is known
    assert not missing.usage.known
    assert (missing.usage.input_tokens, missing.usage.output_tokens) == (None, None)
    assert missing.estimated_cost_micros is None  # not zero: nothing is known

    zero_summary, missing_summary = zero_log.summary(), missing_log.summary()
    assert zero_summary is not None
    assert missing_summary is not None
    assert zero_summary.usage_status is UsageStatus.REPORTED
    assert zero_summary.usage == UsageReport(0, 0)
    assert zero_summary.estimated_cost_micros == 0
    assert missing_summary.usage_status is UsageStatus.UNKNOWN
    assert missing_summary.usage == UsageReport()
    assert missing_summary.estimated_cost_micros is None
    assert missing_summary.price_table_id is None


async def test_success_without_a_price_has_no_cost() -> None:
    gw, _ = gateway([ok()], prices=None)
    _, log = await run(gw)
    assert log.records()[0].usage == UsageReport(100, 10)
    assert log.records()[0].estimated_cost_micros is None
    summary = log.summary()
    assert summary is not None
    assert summary.price_table_id is None


async def test_a_retry_after_a_failure_without_usage_gives_partial_usage() -> None:
    gw, _ = gateway([fail(O.UNAVAILABLE), ok()])
    _, log = await run(gw)
    summary = log.summary()
    assert summary is not None
    assert summary.usage_status is UsageStatus.PARTIAL
    assert summary.usage == UsageReport(100, 10)  # a lower bound
    assert summary.estimated_cost_micros is None  # a partial sum is never shown as the cost


@pytest.mark.parametrize(
    "reason", [FinishReason.REFUSED, FinishReason.CONTENT_FILTERED, FinishReason.INCOMPLETE]
)
async def test_known_usage_of_a_failed_attempt_is_retained_in_memory(reason: FinishReason) -> None:
    gw, _ = gateway([finish(reason)])
    ctx = context()
    with pytest.raises(RunAgenticError):
        await gw.generate(agent_config(), SCHEMA, INPUT, ctx, ctx.attempts)
    (attempt,) = ctx.attempts.records()
    assert attempt.usage == UsageReport(50, 5)
    assert attempt.estimated_cost_micros == 60
    summary = ctx.attempts.summary()
    assert summary is not None
    assert summary.usage == UsageReport(50, 5)
    assert summary.usage_status is UsageStatus.REPORTED


async def test_known_usage_on_a_retried_failure_is_kept_and_not_lost_on_success() -> None:
    gw, _ = gateway([fail(O.UNAVAILABLE, usage=UsageReport(100, 10)), ok()])
    _, log = await run(gw)
    first, second = log.records()
    assert first.usage == UsageReport(100, 10)
    assert first.estimated_cost_micros == 120
    summary = log.summary()
    assert summary is not None
    assert summary.usage == UsageReport(200, 20)
    assert summary.usage_status is UsageStatus.REPORTED
    assert summary.estimated_cost_micros == 240
    assert second.outcome is O.SUCCEEDED


# --- answers that can never become results ------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "error", "outcome"),
    [
        (FinishReason.REFUSED, LlmRefusedError, O.REFUSED),
        (FinishReason.CONTENT_FILTERED, LlmContentFilteredError, O.CONTENT_FILTERED),
        (FinishReason.INCOMPLETE, LlmOutputIncompleteError, O.INCOMPLETE),
    ],
)
async def test_unusable_answers_fail_without_retry_or_fallback(
    reason: FinishReason, error: type[RunAgenticError], outcome: AttemptOutcome
) -> None:
    gw, (primary, secondary) = gateway(
        [finish(reason), ok()], [ok()], pol=policy(fallback_enabled=True)
    )
    config = agent_config(fallbacks=FALLBACK, limits={"max_attempts": 3})
    _, log = await run_error(gw, error, config)
    assert outcomes(log) == [outcome]
    assert O.SUCCEEDED not in outcomes(log)
    assert (primary.calls, secondary.calls) == (1, 0)
    assert routes(log) == [PRIMARY]


@pytest.mark.parametrize(
    "text", ["not json", "[1, 2]", '{"a": NaN}', "", '"string"', "42", "{" * 2000, None]
)
async def test_unparseable_output_is_invalid_output_never_success(text: str | None) -> None:
    step = FakeStep(
        response=LlmResponse(FinishReason.COMPLETE, text, UsageReport(7, 3), "m-1", "req_9")
    )
    gw, (fake,) = gateway([step, ok()])
    _, log = await run_error(gw, AgentOutputInvalidError)
    assert outcomes(log) == [O.INVALID_OUTPUT]
    assert log.records()[0].error_code == "AGENT_OUTPUT_INVALID"
    assert log.records()[0].usage == UsageReport(7, 3)  # the tokens were spent
    assert fake.calls == 1  # no "repair" retry


# --- definitive provider failures that are neither retried nor fall back -------------------------


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        (O.AUTH_FAILED, LlmProviderAuthError),
        (O.REJECTED, LlmRequestRejectedError),
        (O.INPUT_TOO_LARGE, LlmInputTooLargeError),
        (O.OUTCOME_UNKNOWN, LlmOutcomeUnknownError),
    ],
)
async def test_non_retryable_failures_neither_retry_nor_fall_back(
    kind: AttemptOutcome, error: type[RunAgenticError]
) -> None:
    gw, (primary, secondary) = gateway(
        [fail(kind), ok()], [ok()], pol=policy(fallback_enabled=True)
    )
    config = agent_config(fallbacks=FALLBACK, limits={"max_attempts": 3})
    _, log = await run_error(gw, error, config)
    assert outcomes(log) == [kind]
    assert (primary.calls, secondary.calls) == (1, 0)
    assert routes(log) == [PRIMARY]


# --- a timeout after dispatch is unknown, and never silently re-sent ----------------------------


async def test_deadline_expiry_during_the_call_is_unknown_and_not_resent() -> None:
    gw, (primary, secondary) = gateway([hang(), ok()], [ok()], pol=policy(fallback_enabled=True))
    config = agent_config(fallbacks=FALLBACK, limits={"max_attempts": 3})
    _, log = await run_error(gw, AgentTimeoutError, config, context(timeout=0.3))
    (attempt,) = log.records()
    assert attempt.outcome is O.TIMED_OUT
    assert attempt.error_code == "AGENT_TIMEOUT"
    assert attempt.dispatched
    assert not attempt.usage.known  # unknown, not zero
    assert attempt.estimated_cost_micros is None
    assert (primary.calls, secondary.calls) == (1, 0)  # no second billable call
    summary = log.summary()
    assert summary is not None
    assert summary.usage_status is UsageStatus.UNKNOWN


async def test_a_timeout_raised_by_the_adapter_is_unknown_and_not_resent() -> None:
    class ReadTimeout(FakeLlmProvider):
        async def invoke(self, request: Any) -> Any:
            self.calls += 1
            raise TimeoutError  # e.g. an SDK read timeout, not RUN's own deadline

    primary, secondary = ReadTimeout(), FakeLlmProvider(provider="fake2", script=[ok()])
    gw, _ = gateway(primary, secondary, pol=policy(fallback_enabled=True))
    config = agent_config(fallbacks=FALLBACK, limits={"max_attempts": 3})
    _, log = await run_error(gw, AgentExecutionError, config)
    (attempt,) = log.records()
    assert attempt.outcome is O.OUTCOME_UNKNOWN
    assert attempt.dispatched
    assert not attempt.usage.known
    assert (primary.calls, secondary.calls) == (1, 0)


async def test_connection_lost_after_dispatch_keeps_usage_unknown() -> None:
    gw, (fake,) = gateway([fail(O.OUTCOME_UNKNOWN), ok()])
    _, log = await run_error(gw, LlmOutcomeUnknownError, agent_config(limits={"max_attempts": 3}))
    (attempt,) = log.records()
    assert attempt.dispatched
    assert not attempt.usage.known
    assert fake.calls == 1
    summary = log.summary()
    assert summary is not None
    assert summary.usage_status is UsageStatus.UNKNOWN


# --- retries ------------------------------------------------------------------------------------


async def test_rate_limit_is_retried_honouring_retry_after() -> None:
    sleep = Recorder()
    gw, (fake,) = gateway([fail(O.RATE_LIMITED, retry_after_seconds=0.2), ok()], sleep=sleep)
    result, log = await run(gw)
    assert dict(result.data) == {"answer": "42"}
    assert outcomes(log) == [O.RATE_LIMITED, O.SUCCEEDED]
    assert routes(log) == [PRIMARY, PRIMARY]
    assert sleep.delays == [0.2]
    assert fake.calls == 2  # one gateway attempt = one provider call


async def test_unavailable_is_retried_with_jittered_exponential_backoff() -> None:
    sleep = Recorder()
    gw, (fake,) = gateway(
        [fail(O.UNAVAILABLE), fail(O.UNAVAILABLE), ok()],
        pol=policy(retry_base_delay_seconds=0.01, retry_max_delay_seconds=1.0),
        sleep=sleep,
    )
    await run(gw, agent_config(limits={"max_attempts": 3}))
    assert sleep.delays == pytest.approx([0.0075, 0.015])  # base x 2^n x (0.5 + 0.5 x 0.5)
    assert fake.calls == 3


async def test_connect_failure_before_dispatch_is_retried_and_charged_nothing() -> None:
    gw, (fake,) = gateway([fail(O.UNAVAILABLE, dispatched=False), ok()])
    _, log = await run(gw)
    first, second = log.records()
    assert not first.dispatched
    assert not first.usage.known
    assert second.outcome is O.SUCCEEDED
    summary = log.summary()
    assert summary is not None
    assert summary.usage_status is UsageStatus.REPORTED  # only dispatched attempts count
    assert fake.calls == 2


async def test_retries_stop_at_the_attempt_limit() -> None:
    gw, (fake,) = gateway([fail(O.RATE_LIMITED, retry_after_seconds=0)] * 5)
    error, log = await run_error(gw, LlmRateLimitedError)
    assert fake.calls == 2  # the agent default
    assert outcomes(log) == [O.RATE_LIMITED, O.RATE_LIMITED]
    assert error.retry_after_seconds == 0


async def test_operator_attempt_cap_wins_over_the_agent() -> None:
    gw, (fake,) = gateway([fail(O.UNAVAILABLE)] * 5, pol=policy(max_attempts=1))
    _, log = await run_error(
        gw, LlmProviderUnavailableError, agent_config(limits={"max_attempts": 3})
    )
    assert fake.calls == 1
    assert len(log.records()) == 1


async def test_quota_exhausted_is_not_retried() -> None:
    gw, (fake,) = gateway([fail(O.QUOTA_EXHAUSTED), ok()])
    _, log = await run_error(gw, LlmQuotaExhaustedError)
    assert fake.calls == 1
    assert outcomes(log) == [O.QUOTA_EXHAUSTED]


# --- fallback -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "primary_calls"),
    [(O.RATE_LIMITED, 2), (O.UNAVAILABLE, 2), (O.QUOTA_EXHAUSTED, 1)],
)
async def test_fallback_after_the_primary_route_is_unusable(
    kind: AttemptOutcome, primary_calls: int
) -> None:
    gw, (primary, secondary) = gateway([fail(kind)] * 3, [ok()], pol=policy(fallback_enabled=True))
    config = agent_config(fallbacks=FALLBACK, limits={"max_attempts": 3})
    result, log = await run(gw, config)
    assert result.model == SECONDARY
    # Retryable failures are retried once on the primary; the last attempt is kept for the
    # fallback. A quota failure is not retryable: it falls back straight away.
    assert (primary.calls, secondary.calls) == (primary_calls, 1)
    assert routes(log) == [PRIMARY] * primary_calls + [SECONDARY]
    assert outcomes(log) == [kind] * primary_calls + [O.SUCCEEDED]
    summary = log.summary()
    assert summary is not None
    assert summary.fallback_used
    assert summary.model == SECONDARY
    assert summary.attempt_count == primary_calls + 1


async def test_fallback_needs_the_operator_opt_in() -> None:
    gw, (primary, secondary) = gateway([fail(O.QUOTA_EXHAUSTED)], [ok()])
    _, log = await run_error(gw, LlmQuotaExhaustedError, agent_config(fallbacks=FALLBACK))
    assert (primary.calls, secondary.calls) == (1, 0)
    assert routes(log) == [PRIMARY]


async def test_fallback_shares_the_attempt_budget() -> None:
    gw, (primary, secondary) = gateway(
        [fail(O.UNAVAILABLE)] * 3, [fail(O.UNAVAILABLE)] * 3, pol=policy(fallback_enabled=True)
    )
    config = agent_config(fallbacks=FALLBACK, limits={"max_attempts": 2})
    error, log = await run_error(gw, LlmProviderUnavailableError, config)
    assert (primary.calls, secondary.calls) == (1, 1)  # two attempts in total, never a third
    assert routes(log) == [PRIMARY, SECONDARY]
    assert outcomes(log) == [O.UNAVAILABLE, O.UNAVAILABLE]
    assert error.code == "LLM_PROVIDER_UNAVAILABLE"


async def test_a_single_attempt_leaves_nothing_for_the_fallback() -> None:
    gw, (primary, secondary) = gateway(
        [fail(O.QUOTA_EXHAUSTED)], [ok()], pol=policy(fallback_enabled=True)
    )
    config = agent_config(fallbacks=FALLBACK, limits={"max_attempts": 1})
    _, log = await run_error(gw, LlmQuotaExhaustedError, config)
    assert (primary.calls, secondary.calls) == (1, 0)
    assert routes(log) == [PRIMARY]


async def test_unconfigured_fallback_route_surfaces_the_primary_error() -> None:
    unconfigured = FakeLlmProvider(provider="fake2", configured=False, script=[ok()])
    gw, (primary, _) = gateway(
        [fail(O.QUOTA_EXHAUSTED)], unconfigured, pol=policy(fallback_enabled=True)
    )
    _, log = await run_error(gw, LlmQuotaExhaustedError, agent_config(fallbacks=FALLBACK))
    assert outcomes(log) == [O.QUOTA_EXHAUSTED, O.NOT_DISPATCHED]
    assert routes(log) == [PRIMARY, SECONDARY]
    assert (primary.calls, unconfigured.calls) == (1, 0)


# --- one deadline across every attempt -----------------------------------------------------------


async def test_a_fallback_uses_the_original_deadline(clock: Clock) -> None:
    primary = TickingProvider(clock, 4.0, script=[fail(O.QUOTA_EXHAUSTED)])
    secondary = TickingProvider(clock, 1.0, provider="fake2", script=[ok()])
    gw, _ = gateway(primary, secondary, pol=DEADLINE_POLICY)
    config = agent_config(fallbacks=FALLBACK, limits={"max_attempts": 2})
    ctx = context(timeout=10)
    result, log = await run(gw, config, ctx)
    assert result.model == SECONDARY
    assert routes(log) == [PRIMARY, SECONDARY]
    assert outcomes(log) == [O.QUOTA_EXHAUSTED, O.SUCCEEDED]
    # 10 s deadline, 0.5 s validation reserve: 9.5 s for the first call, then what is *left*
    # (10 - 4 = 6 s, minus the reserve) for the fallback; never a fresh budget of time.
    assert primary.requests[0].timeout_seconds == pytest.approx(9.5)
    assert secondary.requests[0].timeout_seconds == pytest.approx(5.5)
    assert ctx.remaining_seconds() == pytest.approx(5.0)


async def test_a_retry_uses_the_remaining_deadline_not_a_new_one(clock: Clock) -> None:
    primary = TickingProvider(
        clock, 3.0, script=[fail(O.RATE_LIMITED, retry_after_seconds=0), ok()]
    )
    gw, _ = gateway(primary, pol=DEADLINE_POLICY, sleep=Recorder(clock))
    ctx = context(timeout=10)
    _, log = await run(gw, agent_config(), ctx)
    assert outcomes(log) == [O.RATE_LIMITED, O.SUCCEEDED]
    assert [r.timeout_seconds for r in primary.requests] == pytest.approx([9.5, 6.5])
    assert ctx.remaining_seconds() == pytest.approx(4.0)


async def test_an_exhausted_deadline_prevents_another_retry(clock: Clock) -> None:
    primary = TickingProvider(clock, 4.5, script=[fail(O.UNAVAILABLE)] * 3)
    gw, _ = gateway(primary, pol=DEADLINE_POLICY, sleep=Recorder(clock))
    config = agent_config(limits={"max_attempts": 3})
    ctx = context(timeout=10)
    error, log = await run_error(gw, LlmProviderUnavailableError, config, ctx)
    # Attempt 1 gets 9.5 s and uses 4.5 s; attempt 2 gets 5.0 s and uses 4.5 s. One second is
    # left: less than the reserve plus the minimum attempt time, so a third attempt is refused
    # although the attempt limit would allow it, and the caller sees the real provider failure.
    assert [r.timeout_seconds for r in primary.requests] == pytest.approx([9.5, 5.0])
    assert primary.calls == 2
    assert routes(log) == [PRIMARY, PRIMARY]
    assert outcomes(log) == [O.UNAVAILABLE, O.UNAVAILABLE]
    assert ctx.remaining_seconds() == pytest.approx(1.0)
    assert error.code == "LLM_PROVIDER_UNAVAILABLE"


async def test_an_exhausted_deadline_prevents_the_fallback_dispatch(clock: Clock) -> None:
    primary = TickingProvider(clock, 9.0, script=[fail(O.QUOTA_EXHAUSTED)])
    secondary = TickingProvider(clock, 0.1, provider="fake2", script=[ok()])
    gw, _ = gateway(primary, secondary, pol=DEADLINE_POLICY)
    config = agent_config(fallbacks=FALLBACK, limits={"max_attempts": 3})
    ctx = context(timeout=10)
    error, log = await run_error(gw, LlmQuotaExhaustedError, config, ctx)
    # 1 s remains after the primary: below reserve + minimum attempt, so the fallback route
    # is never called and the primary's failure is surfaced (not a misleading timeout).
    assert (primary.calls, secondary.calls) == (1, 0)
    assert routes(log) == [PRIMARY]
    assert outcomes(log) == [O.QUOTA_EXHAUSTED]
    assert error.code == "LLM_QUOTA_EXHAUSTED"


async def test_a_backoff_that_does_not_fit_the_deadline_prevents_the_retry(clock: Clock) -> None:
    sleep = Recorder(clock)
    primary = TickingProvider(
        clock, 0.1, script=[fail(O.RATE_LIMITED, retry_after_seconds=30), ok()]
    )
    gw, _ = gateway(primary, pol=DEADLINE_POLICY, sleep=sleep)
    error, log = await run_error(gw, LlmRateLimitedError, ctx=context(timeout=5))
    assert primary.calls == 1
    assert sleep.delays == []  # never sleeps past the deadline
    assert outcomes(log) == [O.RATE_LIMITED]
    assert error.retry_after_seconds == 30  # surfaced to the caller as Retry-After


async def test_no_attempt_starts_without_enough_time(clock: Clock) -> None:
    gw, (fake,) = gateway([ok()], pol=policy(min_attempt_seconds=1.0))
    _, log = await run_error(gw, AgentTimeoutError, ctx=context(timeout=0.5))
    assert fake.calls == 0
    assert log.records() == ()


# --- one budget across every attempt -------------------------------------------------------------


def worst_case_micros(gw: Any) -> int:
    """The gateway's worst-case cost of one attempt for the standard test request."""
    config = agent_config()
    tokens = gw._estimate_input_tokens(config, SCHEMA, INPUT)
    return int(gw._worst_case_micros(PRIMARY, tokens, config.max_output_tokens))


def usd(micros: int) -> str:
    return f"{micros / 1_000_000:.6f}"


async def test_a_failed_attempt_with_known_usage_is_charged_at_its_actual_cost() -> None:
    gw, (fake,) = gateway([fail(O.UNAVAILABLE, usage=UsageReport(100, 10)), ok()])
    worst = worst_case_micros(gw)
    # One attempt fits; after 120 micro-dollars of known spend a second worst case does not.
    config = agent_config(limits={"max_cost_usd": usd(worst + 100)})
    error, log = await run_error(gw, LlmProviderUnavailableError, config)
    assert fake.calls == 1
    assert outcomes(log) == [O.UNAVAILABLE, O.NOT_DISPATCHED]
    assert log.records()[1].error_code == "LLM_BUDGET_EXCEEDED"
    assert log.records()[0].usage == UsageReport(100, 10)
    assert log.records()[0].estimated_cost_micros == 120
    assert error.code == "LLM_PROVIDER_UNAVAILABLE"


async def test_a_failed_attempt_with_known_usage_leaves_room_when_the_budget_allows() -> None:
    gw, (fake,) = gateway([fail(O.UNAVAILABLE, usage=UsageReport(100, 10)), ok()])
    worst = worst_case_micros(gw)
    config = agent_config(limits={"max_cost_usd": usd(worst + 120)})  # exactly enough
    result, log = await run(gw, config)
    assert dict(result.data) == {"answer": "42"}
    assert fake.calls == 2
    assert outcomes(log) == [O.UNAVAILABLE, O.SUCCEEDED]


async def test_an_attempt_with_unknown_usage_is_charged_at_its_worst_case() -> None:
    gw, (fake,) = gateway([fail(O.UNAVAILABLE), ok()])
    worst = worst_case_micros(gw)
    config = agent_config(limits={"max_cost_usd": usd(worst * 3 // 2)})
    _, log = await run_error(gw, LlmProviderUnavailableError, config)
    assert fake.calls == 1  # unknown spend may have been billed, so a second call is not risked
    assert outcomes(log) == [O.UNAVAILABLE, O.NOT_DISPATCHED]


async def test_the_budget_covers_a_retry_when_two_worst_cases_fit() -> None:
    gw, (fake,) = gateway([fail(O.UNAVAILABLE), ok()])
    config = agent_config(limits={"max_cost_usd": usd(worst_case_micros(gw) * 2)})
    result, log = await run(gw, config)
    assert fake.calls == 2
    assert outcomes(log) == [O.UNAVAILABLE, O.SUCCEEDED]
    assert result.model == PRIMARY


async def test_the_budget_is_shared_with_the_fallback_route() -> None:
    gw, (primary, secondary) = gateway(
        [fail(O.QUOTA_EXHAUSTED)], [ok()], pol=policy(fallback_enabled=True)
    )
    config = agent_config(
        fallbacks=FALLBACK, limits={"max_cost_usd": usd(worst_case_micros(gw) * 3 // 2)}
    )
    _, log = await run_error(gw, LlmQuotaExhaustedError, config)
    assert (primary.calls, secondary.calls) == (1, 0)
    assert routes(log) == [PRIMARY, SECONDARY]
    assert outcomes(log) == [O.QUOTA_EXHAUSTED, O.NOT_DISPATCHED]
    assert log.records()[1].error_code == "LLM_BUDGET_EXCEEDED"


async def test_the_operator_cap_limits_the_agent_budget() -> None:
    gw, (fake,) = gateway([ok()], pol=policy(max_cost_micros=1))
    config = agent_config(limits={"max_cost_usd": "1"})
    await run_error(gw, LlmBudgetExceededError, config)
    assert fake.calls == 0


async def test_budget_preflight_sends_nothing() -> None:
    gw, (fake,) = gateway([ok()])
    config = agent_config(limits={"max_cost_usd": "0.000001"})
    _, log = await run_error(gw, LlmBudgetExceededError, config)
    assert fake.calls == 0
    (attempt,) = log.records()
    assert attempt.outcome is O.NOT_DISPATCHED
    assert not attempt.dispatched
    assert attempt.error_code == "LLM_BUDGET_EXCEEDED"
    summary = log.summary()
    assert summary is not None
    assert summary.usage_status is UsageStatus.NONE


async def test_a_budget_without_a_price_cannot_be_verified_and_sends_nothing() -> None:
    gw, (fake,) = gateway([ok()], prices=None)
    await run_error(gw, LlmBudgetExceededError, agent_config(limits={"max_cost_usd": "1"}))
    assert fake.calls == 0


# --- preflight: nothing is sent -----------------------------------------------------------------


async def test_unconfigured_provider_sends_nothing() -> None:
    fake = FakeLlmProvider(configured=False, script=[ok()])
    gw, _ = gateway(fake)
    _, log = await run_error(gw, LlmProviderNotConfiguredError)
    assert fake.calls == 0
    (attempt,) = log.records()
    assert attempt.outcome is O.NOT_DISPATCHED
    assert attempt.error_code == "LLM_PROVIDER_NOT_CONFIGURED"


@pytest.mark.parametrize(
    "overrides",
    [{"enabled_providers": frozenset()}, {"allowed_models": frozenset({"fake:other"})}],
)
async def test_a_route_withdrawn_after_publish_sends_nothing(overrides: dict[str, Any]) -> None:
    gw, (fake,) = gateway([ok()], pol=policy(**overrides))
    _, log = await run_error(gw, LlmRouteNotAllowedError)
    assert fake.calls == 0
    assert outcomes(log) == [O.NOT_DISPATCHED]


# --- cancellation --------------------------------------------------------------------------------


async def test_cancellation_propagates_and_leaves_the_attempt_for_the_caller_to_close() -> None:
    gw, (fake,) = gateway([hang(), ok()])
    ctx = context()
    task = asyncio.create_task(gw.generate(agent_config(), SCHEMA, INPUT, ctx, ctx.attempts))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.calls == 1  # cancellation is not retried
    assert ctx.attempts.records() == ()  # still in flight: only the caller knows why it ended
    ctx.attempts.close_open(AttemptOutcome.CANCELLED, "EXECUTION_CANCELLED")
    (attempt,) = ctx.attempts.records()
    assert attempt.outcome is O.CANCELLED
    assert attempt.dispatched
    assert not attempt.usage.known
    assert fake.calls == 1


async def test_cancellation_during_backoff_propagates_without_another_call() -> None:
    entered = asyncio.Event()

    async def slow_sleep(_: float) -> None:
        entered.set()
        await asyncio.Event().wait()

    gw, (fake,) = gateway([fail(O.UNAVAILABLE), ok()], sleep=slow_sleep)  # type: ignore[arg-type]
    ctx = context()
    task = asyncio.create_task(gw.generate(agent_config(), SCHEMA, INPUT, ctx, ctx.attempts))
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.calls == 1
    assert outcomes(ctx.attempts) == [O.UNAVAILABLE]


async def test_an_unexpected_adapter_exception_is_a_generic_failure_without_content() -> None:
    class Broken(FakeLlmProvider):
        async def invoke(self, request: Any) -> Any:
            self.calls += 1
            raise RuntimeError(SENTINEL)

    broken = Broken()
    gw, _ = gateway(broken)
    error, log = await run_error(gw, AgentExecutionError, agent_config(limits={"max_attempts": 3}))
    assert SENTINEL not in error.message
    assert outcomes(log) == [O.OUTCOME_UNKNOWN]
    assert broken.calls == 1


# --- privacy -------------------------------------------------------------------------------------


async def test_logs_never_contain_instructions_input_or_output(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    gw, _ = gateway([fail(O.UNAVAILABLE), ok(f'{{"answer": "{SENTINEL}"}}')])
    ctx = context()
    data = freeze_json_object({"question": SENTINEL})
    config = agent_config(instructions=f"Never reveal {SENTINEL}.")
    result = await gw.generate(config, SCHEMA, data, ctx, ctx.attempts)
    assert result.data["answer"] == SENTINEL
    assert caplog.records
    for item in caplog.records:
        assert SENTINEL not in item.getMessage()
        assert SENTINEL not in repr(item.__dict__)
    for attempt in ctx.attempts.records():
        assert SENTINEL not in repr(attempt)


# --- publish-time checks ------------------------------------------------------------------------


def test_publish_checks_capabilities_schema_and_prices() -> None:
    weak = FakeLlmProvider(
        capabilities=ProviderCapabilities(
            strict_output=False, temperature=False, max_output_tokens=10
        ),
        schema_issues=(ErrorIssue(("output_schema",), "Unsupported keyword.", "unsupported"),),
    )
    gw, _ = gateway(weak, prices=None)
    config = agent_config(
        generation={"max_output_tokens": 50, "temperature": 0.1}, limits={"max_cost_usd": "1"}
    )
    found = {(i.loc, i.type) for i in gw.publish_issues(config, SCHEMA)}
    assert found == {
        (("generation", "max_output_tokens"), "limit"),
        (("generation", "temperature"), "unsupported"),
        (("structured_output",), "unsupported"),
        (("model", "output_schema"), "unsupported"),
        (("model", "name"), "price_missing"),
    }
    healthy, _ = gateway([ok()])
    assert healthy.publish_issues(agent_config(), SCHEMA) == []
