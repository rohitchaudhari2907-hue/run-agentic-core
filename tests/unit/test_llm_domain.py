"""Pure LLM domain models: identities, usage, prices, attempts and their summary."""

from datetime import UTC, datetime, timedelta

import pytest

from run_agentic.core.config import KNOWN_LLM_PROVIDERS
from run_agentic.domain.agents import ExecutionContext
from run_agentic.domain.llm import (
    KNOWN_PROVIDERS,
    UNKNOWN_USAGE,
    AttemptLog,
    AttemptOutcome,
    AttemptRecord,
    LlmProviderError,
    ModelPrice,
    ModelRef,
    PriceTable,
    UsageReport,
    UsageStatus,
    safe_model_name,
    safe_request_id,
    summarize_attempts,
)

NOW = datetime(2026, 12, 11, tzinfo=UTC)
A = ModelRef("openai", "gpt-x")
B = ModelRef("anthropic", "claude-x")


def test_settings_and_domain_agree_on_known_providers() -> None:
    assert KNOWN_LLM_PROVIDERS == KNOWN_PROVIDERS


@pytest.mark.parametrize(
    ("provider", "model"),
    [("OpenAI", "m"), ("", "m"), ("openai", ""), ("openai", "bad model"), ("openai", "x" * 129)],
)
def test_model_ref_rejects_invalid_identifiers(provider: str, model: str) -> None:
    with pytest.raises(ValueError, match="format"):
        ModelRef(provider, model)


def test_model_ref_accepts_provider_style_names() -> None:
    assert str(ModelRef("bedrock", "anthropic.claude-3:0")) == "bedrock:anthropic.claude-3:0"
    assert ModelRef("openai", "gpt-4.1-mini-2025-04-14").model.endswith("14")


def test_usage_unknown_is_distinct_from_zero() -> None:
    assert not UNKNOWN_USAGE.known
    assert UsageReport(0, 0).known
    assert UsageReport(0, 0) != UNKNOWN_USAGE


@pytest.mark.parametrize("pair", [(1, None), (None, 1), (-1, 1), (True, 1)])
def test_usage_rejects_half_known_or_invalid_counts(pair: tuple[object, object]) -> None:
    with pytest.raises(ValueError, match="Token counts"):
        UsageReport(*pair)  # type: ignore[arg-type]


def test_usage_of_degrades_malformed_provider_values_to_unknown() -> None:
    assert UsageReport.of(3, 4) == UsageReport(3, 4)
    assert UsageReport.of(3, None) == UNKNOWN_USAGE
    assert UsageReport.of("3", 4) == UNKNOWN_USAGE
    assert UsageReport.of(-1, 4) == UNKNOWN_USAGE
    assert UsageReport.of(True, 4) == UNKNOWN_USAGE


def test_price_rounds_up_to_the_next_micro_unit() -> None:
    price = ModelPrice(400_000, 1_600_000)  # 0.40 / 1.60 USD per million tokens
    assert price.cost_micros(1_000_000, 0) == 400_000
    assert price.cost_micros(1, 0) == 1  # 0.4 micro-dollars rounds up, never down to zero
    assert price.cost_micros(0, 0) == 0


def test_price_table_is_immutable_and_usd_only() -> None:
    table = PriceTable("t1", {A: ModelPrice(1, 2)})
    assert table.price(A) == ModelPrice(1, 2)
    assert table.price(B) is None
    with pytest.raises(TypeError):
        table.prices[B] = ModelPrice(1, 1)  # type: ignore[index]
    with pytest.raises(ValueError, match="USD"):
        PriceTable("t1", {}, currency="EUR")
    with pytest.raises(ValueError, match="table_id"):
        PriceTable("bad id!")


def test_provider_error_has_a_fixed_message_and_sanitised_retry_after() -> None:
    error = LlmProviderError(AttemptOutcome.RATE_LIMITED, dispatched=True, retry_after_seconds=-3)
    assert error.retry_after_seconds is None
    assert str(error) == "LLM provider call failed: rate_limited."
    with pytest.raises(ValueError, match="cannot be a success"):
        LlmProviderError(AttemptOutcome.SUCCEEDED, dispatched=True)


def test_safe_identifiers_drop_anything_that_is_not_an_opaque_token() -> None:
    assert safe_request_id("req_abc-123") == "req_abc-123"
    assert safe_request_id("has space") is None
    assert safe_request_id(None) is None
    assert safe_model_name("gpt-4.1") == "gpt-4.1"
    assert safe_model_name("<script>") is None


def record(number: int, outcome: AttemptOutcome, **kwargs: object) -> AttemptRecord:
    values: dict[str, object] = {
        "number": number,
        "model": A,
        "dispatched": True,
        "outcome": outcome,
        "started_at": NOW,
        "duration_ms": 1.0,
        "error_code": None if outcome is AttemptOutcome.SUCCEEDED else "LLM_X",
    }
    values.update(kwargs)
    if values.get("estimated_cost_micros") is not None:
        values.setdefault("price_table_id", "t1")  # an estimate always names its price table
    return AttemptRecord(**values)  # type: ignore[arg-type]


def test_attempt_record_invariants() -> None:
    with pytest.raises(ValueError, match="error code"):
        record(1, AttemptOutcome.REFUSED, error_code=None)
    with pytest.raises(ValueError, match="succeeded attempt"):
        record(1, AttemptOutcome.SUCCEEDED, dispatched=False)
    with pytest.raises(ValueError, match="never dispatched"):
        record(1, AttemptOutcome.NOT_DISPATCHED, dispatched=False, usage=UsageReport(1, 1))
    with pytest.raises(ValueError, match="cannot be dispatched"):
        record(1, AttemptOutcome.NOT_DISPATCHED)
    with pytest.raises(ValueError, match="out of range"):
        record(0, AttemptOutcome.SUCCEEDED)
    with pytest.raises(ValueError, match="UTC"):
        record(1, AttemptOutcome.SUCCEEDED, started_at=datetime(2026, 1, 1))


def test_summary_of_fully_reported_attempts() -> None:
    attempts = (
        record(1, AttemptOutcome.RATE_LIMITED, usage=UsageReport(0, 0), estimated_cost_micros=0),
        record(2, AttemptOutcome.SUCCEEDED, usage=UsageReport(10, 5), estimated_cost_micros=7),
    )
    summary = summarize_attempts(attempts, "t1")
    assert summary is not None
    assert summary.usage == UsageReport(10, 5)
    assert summary.usage_status is UsageStatus.REPORTED
    assert summary.estimated_cost_micros == 7
    assert summary.price_table_id == "t1"
    assert summary.attempt_count == 2
    assert not summary.fallback_used


def test_summary_marks_partial_usage_and_withholds_a_partial_cost() -> None:
    attempts = (
        record(1, AttemptOutcome.OUTCOME_UNKNOWN),
        record(
            2, AttemptOutcome.SUCCEEDED, model=B, usage=UsageReport(4, 2), estimated_cost_micros=3
        ),
    )
    summary = summarize_attempts(attempts, "t1")
    assert summary is not None
    assert summary.usage_status is UsageStatus.PARTIAL
    assert summary.usage == UsageReport(4, 2)  # a lower bound
    assert summary.estimated_cost_micros is None  # never present a partial sum as the cost
    assert summary.price_table_id is None
    assert summary.fallback_used
    assert summary.model == B


def test_summary_distinguishes_unknown_from_nothing_dispatched() -> None:
    unknown = summarize_attempts((record(1, AttemptOutcome.TIMED_OUT),), None)
    assert unknown is not None
    assert unknown.usage_status is UsageStatus.UNKNOWN
    assert not unknown.usage.known
    none = summarize_attempts((record(1, AttemptOutcome.NOT_DISPATCHED, dispatched=False),), None)
    assert none is not None
    assert none.usage_status is UsageStatus.NONE
    assert summarize_attempts((), None) is None


class Clock:
    def __init__(self) -> None:
        self.now = NOW
        self.mono = 100.0

    def wall(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono


def test_attempt_log_records_duration_and_closes_open_attempts() -> None:
    clock = Clock()
    log = AttemptLog(clock=clock.wall, monotonic=clock.monotonic)
    first = log.begin(A)
    clock.mono += 0.25
    log.finish(first, AttemptOutcome.UNAVAILABLE, error_code="LLM_PROVIDER_UNAVAILABLE")
    second = log.begin(B)
    clock.mono += 1
    log.close_open(AttemptOutcome.CANCELLED, "EXECUTION_CANCELLED")
    records = log.records()
    assert [r.number for r in records] == [first, second]
    assert records[0].duration_ms == 250.0
    assert records[1].outcome is AttemptOutcome.CANCELLED
    assert records[1].dispatched
    assert not records[1].usage.known  # in flight: may have been billed, never assumed zero
    assert log.count == 2


def test_attempt_log_downgrades_the_last_success_and_records_preflight() -> None:
    log = AttemptLog()
    log.not_dispatched(A, "LLM_BUDGET_EXCEEDED")
    number = log.begin(A)
    log.finish(number, AttemptOutcome.SUCCEEDED, error_code=None, usage=UsageReport(1, 1))
    log.reclassify_success(AttemptOutcome.INVALID_OUTPUT, "AGENT_OUTPUT_INVALID")
    records = log.records()
    assert records[0].outcome is AttemptOutcome.NOT_DISPATCHED
    assert not records[0].dispatched
    assert records[1].outcome is AttemptOutcome.INVALID_OUTPUT
    assert records[1].error_code == "AGENT_OUTPUT_INVALID"
    assert records[1].usage == UsageReport(1, 1)


def test_attempt_log_refuses_unbounded_attempts() -> None:
    log = AttemptLog()
    for _ in range(10):
        log.begin(A)
    with pytest.raises(ValueError, match="Too many"):
        log.begin(A)


def test_execution_context_carries_the_attempt_log_without_affecting_equality() -> None:
    log = AttemptLog()
    context = ExecutionContext.create(correlation_id="c" * 8, timeout_seconds=1, attempts=log)
    assert context.attempts is log
    assert context.remaining_seconds() <= 1
    assert ExecutionContext.create(correlation_id="c" * 8, timeout_seconds=1).attempts is None
    assert timedelta(0) <= timedelta(seconds=context.remaining_seconds())
