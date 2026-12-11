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
        {"status": S.FAILED, "completed_at": T0, "error_code": "BOOM", "usage": TokenUsage(1, 1)},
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


def test_interrupted_means_unknown_outcome() -> None:
    interrupted = make_record().interrupted(T0 + timedelta(hours=1))
    assert interrupted.status is S.INTERRUPTED
    assert interrupted.error_code == "EXECUTION_INTERRUPTED"
    assert interrupted.usage is None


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
