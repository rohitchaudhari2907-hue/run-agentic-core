"""Rows of ``run_core.agent_delegations`` (revisions 0004, 0005): metadata, never payloads."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Table

from run_agentic.domain.delegation import (
    DelegationMode,
    DelegationOutcome,
    DelegationRecord,
    DelegationState,
)
from run_agentic.domain.errors import ExecutionIdConflictError, RunAgenticError
from run_agentic.infrastructure.postgres.models import AgentDelegationRow

DELEGATIONS: Final[Table] = AgentDelegationRow.__table__  # type: ignore[assignment]
OPEN_STATES: Final = ("created", "started")

DELEGATION_ERRORS: Final[dict[str, type[RunAgenticError]]] = {
    # A sequence is allocated once, and a child belongs to one delegation.
    "pk_agent_delegations": ExecutionIdConflictError,
    "uq_agent_delegations_child_execution_id": ExecutionIdConflictError,
}


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(UTC)


def delegation_values(delegation: DelegationRecord, version_id: UUID | None) -> dict[str, Any]:
    """The columns of a new row: a created child, or a refusal (already resolved)."""
    return {
        "parent_execution_id": delegation.parent_execution_id,
        "sequence": delegation.sequence,
        "depth": delegation.depth,
        "step": delegation.step,
        "agent_key": delegation.agent_key,
        "agent_version": delegation.version,
        "version_id": version_id,
        "child_execution_id": delegation.child_execution_id,
        "state": delegation.state.value,
        "outcome": None if delegation.outcome is None else delegation.outcome.value,
        "error_code": delegation.error_code,
        "created_at": delegation.created_at,
        "started_at": delegation.started_at,
        "completed_at": delegation.completed_at,
        "attempt": delegation.attempt,
        "retry_of": delegation.retry_of,
        "mode": delegation.mode.value,
        "compensates": delegation.compensates,
        "compensates_execution_id": delegation.compensates_execution_id,
    }


def delegation_from(row: Mapping[str, Any]) -> DelegationRecord:
    outcome = row["outcome"]
    return DelegationRecord(
        parent_execution_id=row["parent_execution_id"],
        sequence=row["sequence"],
        depth=row["depth"],
        agent_key=row["agent_key"],
        created_at=_utc(row["created_at"]),  # type: ignore[arg-type]
        step=row["step"],
        version=row["agent_version"],
        child_execution_id=row["child_execution_id"],
        state=DelegationState(row["state"]),
        started_at=_utc(row["started_at"]),
        outcome=None if outcome is None else DelegationOutcome(outcome),
        error_code=row["error_code"],
        completed_at=_utc(row["completed_at"]),
        attempt=row["attempt"],
        retry_of=row["retry_of"],
        mode=DelegationMode(row["mode"]),
        compensates=row["compensates"],
        compensates_execution_id=row["compensates_execution_id"],
    )
