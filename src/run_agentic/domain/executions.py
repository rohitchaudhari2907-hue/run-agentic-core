"""Execution history models (pure domain, standard library only).

An :class:`ExecutionRecord` is the durable, provider-independent trace of one run of a registered
agent version. It deliberately stores **no** inputs, outputs, prompts, credentials or stack traces:
only identifiers, the exact version, runtime type, status, timing, token counts and a stable error
code. It is history, not workflow checkpointing (that is a later milestone) and it cannot resume
anything.

Status semantics
----------------
``RUNNING``      started, no terminal state recorded yet.
``COMPLETED``    the agent returned a valid result.
``FAILED``       the run raised an error (``error_code`` says which).
``TIMED_OUT``    the single execution deadline expired.
``CANCELLED``    the caller cancelled the request.
``INTERRUPTED``  **the outcome is unknown.** Set only by stale-run reconciliation for a record
                 that stayed ``RUNNING`` past its deadline plus a grace period (the process died,
                 or the terminal write failed). The agent may have finished, failed or never run;
                 it is **never** replayed.
"""

import math
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID

from run_agentic.domain.agent_registry import Page
from run_agentic.domain.agents import TokenUsage
from run_agentic.domain.errors import InvalidQueryError, InvalidStateTransitionError

ERROR_CODE_PATTERN: Final = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
CORRELATION_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
RUNTIME_TYPE_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

ERROR_TIMED_OUT: Final = "AGENT_TIMEOUT"
ERROR_CANCELLED: Final = "EXECUTION_CANCELLED"
ERROR_INTERRUPTED: Final = "EXECUTION_INTERRUPTED"
ERROR_FAILED: Final = "AGENT_EXECUTION_FAILED"

MAX_PAGE_SIZE: Final = 100
DEFAULT_PAGE_SIZE: Final = 20


class ExecutionRecordStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


TERMINAL_STATUSES: Final = frozenset(ExecutionRecordStatus) - {ExecutionRecordStatus.RUNNING}


def normalise_error_code(code: str) -> str:
    """Return ``code`` if it is a valid stable error code, otherwise the generic failure code.

    Custom runtimes may raise errors with unusual codes; recording must never fail because of one.
    """
    return code if ERROR_CODE_PATTERN.fullmatch(code) else ERROR_FAILED


def _require_utc(value: datetime, field_name: str) -> None:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        msg = f"{field_name} must be a timezone-aware UTC datetime."
        raise ValueError(msg)


def _check_terminal_state(
    status: ExecutionRecordStatus,
    completed_at: datetime | None,
    duration_ms: float | None,
    usage: TokenUsage | None,
    error_code: str | None,
) -> None:
    """Shared rules; they mirror the CHECK constraints planned for the PostgreSQL table."""
    if completed_at is not None:
        _require_utc(completed_at, "completed_at")
    if duration_ms is not None and (not math.isfinite(duration_ms) or duration_ms < 0):
        msg = "duration_ms must be a finite, non-negative number."
        raise ValueError(msg)
    if usage is not None and (usage.input_tokens < 0 or usage.output_tokens < 0):
        msg = "Token counts must not be negative."
        raise ValueError(msg)
    if error_code is not None and not ERROR_CODE_PATTERN.fullmatch(error_code):
        msg = "error_code must be an upper-case stable code."
        raise ValueError(msg)

    if status is ExecutionRecordStatus.RUNNING:
        if any(v is not None for v in (completed_at, duration_ms, usage, error_code)):
            msg = "A running execution has no terminal data."
            raise ValueError(msg)
        return
    if completed_at is None:
        msg = "A terminal execution needs completed_at."
        raise ValueError(msg)
    if status is ExecutionRecordStatus.COMPLETED:
        if error_code is not None:
            msg = "A completed execution has no error_code."
            raise ValueError(msg)
        return
    if error_code is None:
        msg = "An unsuccessful execution needs an error_code."
        raise ValueError(msg)
    if usage is not None:
        msg = "Token usage is recorded only for completed executions."
        raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    """The terminal state written when an execution ends (or is reconciled)."""

    status: ExecutionRecordStatus
    completed_at: datetime
    duration_ms: float | None = None
    usage: TokenUsage | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        if self.status is ExecutionRecordStatus.RUNNING:
            msg = "An outcome must be a terminal status."
            raise ValueError(msg)
        _check_terminal_state(
            self.status, self.completed_at, self.duration_ms, self.usage, self.error_code
        )


@dataclass(frozen=True, slots=True)
class ExecutionRecord:
    """One execution of an exact agent version. Immutable; ``finish`` returns a new record."""

    execution_id: UUID
    correlation_id: str
    agent_id: UUID
    agent_key: str
    version_id: UUID
    version_number: int
    runtime_type: str
    status: ExecutionRecordStatus
    started_at: datetime
    deadline_at: datetime
    completed_at: datetime | None = None
    duration_ms: float | None = None
    usage: TokenUsage | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        if not CORRELATION_ID_PATTERN.fullmatch(self.correlation_id):
            msg = "correlation_id has an invalid format."
            raise ValueError(msg)
        if not RUNTIME_TYPE_PATTERN.fullmatch(self.runtime_type):
            msg = "runtime_type has an invalid format."
            raise ValueError(msg)
        if self.version_number < 1:
            msg = "version_number must be at least 1."
            raise ValueError(msg)
        _require_utc(self.started_at, "started_at")
        _require_utc(self.deadline_at, "deadline_at")
        if self.deadline_at < self.started_at:
            msg = "deadline_at must not precede started_at."
            raise ValueError(msg)
        _check_terminal_state(
            self.status, self.completed_at, self.duration_ms, self.usage, self.error_code
        )

    @property
    def is_running(self) -> bool:
        return self.status is ExecutionRecordStatus.RUNNING

    def finish(self, outcome: ExecutionOutcome) -> "ExecutionRecord":
        """Apply a terminal outcome. Only a RUNNING record can finish (compare-and-swap rule)."""
        if not self.is_running:
            raise InvalidStateTransitionError
        return replace(
            self,
            status=outcome.status,
            completed_at=outcome.completed_at,
            duration_ms=outcome.duration_ms,
            usage=outcome.usage,
            error_code=outcome.error_code,
        )

    def is_stale(self, now: datetime, grace: timedelta) -> bool:
        """RUNNING past its deadline plus ``grace``: no live execution can still be using it."""
        return self.is_running and self.deadline_at + grace < now

    def interrupted(self, now: datetime) -> "ExecutionRecord":
        """The reconciled form of a stale record: outcome unknown, never replayed."""
        return self.finish(
            ExecutionOutcome(
                status=ExecutionRecordStatus.INTERRUPTED,
                completed_at=now,
                error_code=ERROR_INTERRUPTED,
            )
        )


@dataclass(frozen=True, slots=True)
class ExecutionQuery:
    """Filters and offset pagination. Order is fixed: newest first, ``execution_id`` descending
    as the tie-breaker, so pages are deterministic."""

    agent_id: UUID | None = None
    version: int | None = None
    status: ExecutionRecordStatus | None = None
    limit: int = DEFAULT_PAGE_SIZE
    offset: int = 0

    def __post_init__(self) -> None:
        if self.version is not None and self.agent_id is None:
            raise InvalidQueryError("version requires agent_id.")
        if self.version is not None and self.version < 1:
            raise InvalidQueryError("version must be at least 1.")
        if not 1 <= self.limit <= MAX_PAGE_SIZE:
            raise InvalidQueryError(f"limit must be between 1 and {MAX_PAGE_SIZE}.")
        if self.offset < 0:
            raise InvalidQueryError("offset must not be negative.")


def matches(record: ExecutionRecord, query: ExecutionQuery) -> bool:
    """Reference filter shared by in-memory adapters (PostgreSQL implements the same in SQL)."""
    return (
        (query.agent_id is None or record.agent_id == query.agent_id)
        and (query.version is None or record.version_number == query.version)
        and (query.status is None or record.status is query.status)
    )


def page_of(records: list[ExecutionRecord], query: ExecutionQuery) -> Page[ExecutionRecord]:
    """Filter, order (newest first) and slice ``records``; ``total`` counts every match, so an
    empty page past the end still reports the true total."""
    selected = sorted(
        (r for r in records if matches(r, query)),
        key=lambda r: (r.started_at, r.execution_id),
        reverse=True,
    )
    window = selected[query.offset : query.offset + query.limit]
    return Page(items=tuple(window), total=len(selected), limit=query.limit, offset=query.offset)
