"""Execution record domain rules (pure, no storage)."""

from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from support.executions import T0, S, completed, failed, make_record

from run_agentic.core.context import _VALID_CORRELATION_ID
from run_agentic.domain.agents import TokenUsage
from run_agentic.domain.errors import InvalidQueryError, InvalidStateTransitionError
from run_agentic.domain.executions import (
    CORRELATION_ID_PATTERN,
    ERROR_FAILED,
    ExecutionOutcome,
    ExecutionQuery,
    normalise_error_code,
    page_of,
)


def test_correlation_pattern_matches_the_request_context_pattern() -> None:
    assert CORRELATION_ID_PATTERN.pattern == _VALID_CORRELATION_ID.pattern


def test_finish_returns_a_new_record_and_only_once() -> None:
    record = make_record()
    done = record.finish(completed())
    assert record.status is S.RUNNING
    assert done.status is S.COMPLETED
    with pytest.raises(InvalidStateTransitionError):
        done.finish(failed())


@pytest.mark.parametrize(
    "bad",
    [
        {"status": S.RUNNING, "error_code": "X"},
        {"status": S.COMPLETED, "completed_at": None},
        {"status": S.FAILED, "completed_at": T0},  # failure without an error code
        {"status": S.COMPLETED, "completed_at": T0, "error_code": "BOOM"},
        {"status": S.COMPLETED, "completed_at": T0, "duration_ms": -1.0},
        {"status": S.COMPLETED, "completed_at": T0, "duration_ms": float("nan")},
        {"status": S.FAILED, "completed_at": T0, "error_code": "lower-case"},
    ],
)
def test_invalid_state_combinations_are_rejected(bad: dict) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - several distinct messages
        replace(make_record(), **bad)


@pytest.mark.parametrize(
    "bad",
    [
        {"correlation_id": "short"},
        {"runtime_type": "Bad Type"},
        {"version_number": 0},
        {"started_at": T0.replace(tzinfo=None)},
        {"deadline_at": T0 - timedelta(seconds=1)},
    ],
)
def test_record_field_validation(bad: dict) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        replace(make_record(), **bad)


def test_outcome_must_be_terminal() -> None:
    with pytest.raises(ValueError, match="terminal"):
        ExecutionOutcome(status=S.RUNNING, completed_at=T0)


def test_normalise_error_code_falls_back_for_unusual_codes() -> None:
    assert normalise_error_code("AGENT_TIMEOUT") == "AGENT_TIMEOUT"
    assert normalise_error_code("not valid!") == ERROR_FAILED


def test_staleness_needs_running_and_deadline_plus_grace() -> None:
    record = make_record(deadline_seconds=30)
    grace = timedelta(seconds=60)
    assert not record.is_stale(T0 + timedelta(seconds=90), grace)  # exactly at the limit
    assert record.is_stale(T0 + timedelta(seconds=91), grace)
    assert not record.finish(completed()).is_stale(T0 + timedelta(days=1), grace)


def test_a_failed_execution_may_carry_reported_usage() -> None:
    """M4: a refused or failed call can still have consumed tokens, so any terminal status may
    carry usage (only RUNNING may not)."""
    failed_with_usage = replace(
        make_record(),
        status=S.FAILED,
        completed_at=T0,
        error_code="LLM_REFUSED",
        usage=TokenUsage(7, 3),
    )
    assert failed_with_usage.usage == TokenUsage(7, 3)
    with pytest.raises(ValueError, match="running"):
        replace(make_record(), usage=TokenUsage(1, 1))


def test_interrupted_means_unknown_outcome() -> None:
    interrupted, attempts = make_record().interrupted(T0 + timedelta(hours=1))
    assert interrupted.status is S.INTERRUPTED
    assert interrupted.error_code == "EXECUTION_INTERRUPTED"
    assert interrupted.usage is None
    assert interrupted.model_run is None
    assert attempts == ()  # history without attempts stays without attempts: nothing is invented


@pytest.mark.parametrize(
    "kwargs",
    [
        {"version": 1},
        {"agent_id": uuid4(), "version": 0},
        {"limit": 0},
        {"limit": 101},
        {"offset": -1},
    ],
)
def test_query_validation(kwargs: dict) -> None:
    with pytest.raises(InvalidQueryError):
        ExecutionQuery(**kwargs)


def test_page_of_reports_the_true_total_on_an_empty_page() -> None:
    records = [make_record(started_at=T0 + timedelta(seconds=i)) for i in range(3)]
    page = page_of(records, ExecutionQuery(limit=2, offset=10))
    assert page.items == ()
    assert page.total == 3


def test_outcome_rejects_an_unresolved_attempt_and_a_failed_last_attempt_on_success() -> None:
    from support.executions import A, attempt, llm_outcome

    from run_agentic.domain.llm import AttemptOutcome, UsageReport, summarize_attempts

    in_flight = replace(
        attempt(1),
        outcome=AttemptOutcome.IN_FLIGHT,
        duration_ms=None,
        error_code=None,
        usage=UsageReport(),
        estimated_cost_micros=None,
        price_table_id=None,
        provider_request_id=None,
    )
    with pytest.raises(ValueError, match="unresolved"):
        ExecutionOutcome(S.FAILED, T0, error_code="X_FAILED", attempts=(in_flight,))
    with pytest.raises(ValueError, match="succeeded attempt"):
        llm_outcome(S.COMPLETED, [attempt(1, A.REFUSED)])
    with pytest.raises(ValueError, match="unique, increasing"):
        ExecutionOutcome(S.FAILED, T0, error_code="X_FAILED", attempts=(attempt(2), attempt(1)))
    orphan_summary = summarize_attempts((attempt(1),))
    with pytest.raises(ValueError, match="needs its attempts"):
        ExecutionOutcome(S.FAILED, T0, error_code="X_FAILED", model_run=orphan_summary)
