"""Delegation records and their outcomes (specification 006, section 6; pure domain).

A record lives on the **parent** execution. Its ``started_at`` mark says the delegate's handler
may have run; it says nothing about external delivery, which the child's own model attempts and
tool calls record. A refusal before dispatch is a record without a child. No record holds an
input or an output.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from run_agentic.domain.errors import InvalidStateTransitionError
from run_agentic.domain.executions import ExecutionRecordStatus
from run_agentic.domain.llm import AttemptOutcome, AttemptRecord
from run_agentic.domain.tools import InvocationOutcome, ToolInvocationRecord

ERROR_NOT_STARTED: Final = "DELEGATION_NOT_STARTED"


class DelegationState(StrEnum):
    CREATED = "created"
    STARTED = "started"
    RESOLVED = "resolved"


class DelegationOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    NOT_DISPATCHED = "not_dispatched"
    OUTCOME_UNKNOWN = "outcome_unknown"


@dataclass(frozen=True, slots=True)
class DelegationRecord:
    parent_execution_id: UUID
    sequence: int
    """Call order within the parent, starting at 1."""
    depth: int
    """Delegation level of the delegate: 1 for a child of the root execution."""
    agent_key: str
    created_at: datetime
    step: str | None = None
    """The workflow step, or ``None`` when trusted code chose the delegate."""
    version: int | None = None
    """The pinned version, or ``None`` when the key was not pinned."""
    child_execution_id: UUID | None = None
    state: DelegationState = DelegationState.CREATED
    started_at: datetime | None = None
    outcome: DelegationOutcome | None = None
    error_code: str | None = None
    completed_at: datetime | None = None

    @property
    def dispatched(self) -> bool:
        """The handler-start mark exists."""
        return self.started_at is not None

    def refused(self, error_code: str, now: datetime) -> "DelegationRecord":
        """The record of a delegation that was refused before any child existed."""
        if self.child_execution_id is not None:
            raise InvalidStateTransitionError
        return self.resolved(DelegationOutcome.NOT_DISPATCHED, error_code, now)

    def started(self, now: datetime) -> "DelegationRecord":
        if self.state is not DelegationState.CREATED or self.child_execution_id is None:
            raise InvalidStateTransitionError
        return replace(self, state=DelegationState.STARTED, started_at=now)

    def resolved(
        self, outcome: DelegationOutcome, error_code: str | None, now: datetime
    ) -> "DelegationRecord":
        if self.state is DelegationState.RESOLVED:
            raise InvalidStateTransitionError
        return replace(
            self,
            state=DelegationState.RESOLVED,
            outcome=outcome,
            error_code=error_code,
            completed_at=now,
        )


def delegation_outcome(
    status: ExecutionRecordStatus,
    *,
    started: bool,
    attempts: Sequence[AttemptRecord] = (),
    tool_calls: Sequence[ToolInvocationRecord] = (),
) -> DelegationOutcome:
    """What a child's terminal state says about its delegation."""
    if status is ExecutionRecordStatus.COMPLETED:
        return DelegationOutcome.SUCCEEDED  # even if its handler caught an unknown tool outcome
    if not started:
        return DelegationOutcome.NOT_DISPATCHED
    unknown = any(a.outcome is AttemptOutcome.OUTCOME_UNKNOWN for a in attempts) or any(
        c.outcome is InvocationOutcome.OUTCOME_UNKNOWN for c in tool_calls
    )
    if unknown or status is ExecutionRecordStatus.INTERRUPTED:
        return DelegationOutcome.OUTCOME_UNKNOWN
    if status is ExecutionRecordStatus.TIMED_OUT:
        return DelegationOutcome.TIMED_OUT
    if status is ExecutionRecordStatus.CANCELLED:
        return DelegationOutcome.CANCELLED
    return DelegationOutcome.FAILED
