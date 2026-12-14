"""Rows of ``run_core.tool_invocations`` (revision 0003): metadata only, never payloads."""

from collections.abc import Mapping
from datetime import UTC
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Table, update

from run_agentic.domain.errors import (
    RunAgenticError,
    ToolInvocationConflictError,
    ToolOutcomeUnknownError,
)
from run_agentic.domain.tools import (
    InvocationOutcome,
    SideEffect,
    ToolInvocationRecord,
    ToolKind,
)
from run_agentic.infrastructure.postgres.models import ToolInvocationRow

INVOCATIONS: Final[Table] = ToolInvocationRow.__table__  # type: ignore[assignment]
IN_FLIGHT_CALL: Final = "in_flight"
_RESOLVED: Final = "resolved"

INVOCATION_ERRORS: Final[dict[str, type[RunAgenticError]]] = {
    "pk_tool_invocations": ToolInvocationConflictError,  # one record per execution and sequence
}


def resolution_values(record: ToolInvocationRecord) -> dict[str, Any]:
    """The columns a resolution may set; identity and version columns never change."""
    return {
        "state": IN_FLIGHT_CALL if record.outcome is None else _RESOLVED,
        "outcome": None if record.outcome is None else record.outcome.value,
        "dispatched": record.dispatched,
        "error_code": record.error_code,
        "resolved_at": record.resolved_at,
        "duration_ms": record.duration_ms,
        "argument_bytes": record.argument_bytes,
        "result_bytes": record.result_bytes,
    }


def call_values(execution_id: UUID, record: ToolInvocationRecord) -> dict[str, Any]:
    return {
        "execution_id": execution_id,
        "sequence": record.sequence,
        "tool_key": record.tool_key,
        "tool_version": record.tool_version,
        "tool_version_id": record.tool_version_id,
        "kind": None if record.kind is None else record.kind.value,
        "side_effect": None if record.side_effect is None else record.side_effect.value,
        "announced_at": record.announced_at,
        **resolution_values(record),
    }


def call_from(row: Mapping[str, Any]) -> ToolInvocationRecord:
    resolved_at = row["resolved_at"]
    return ToolInvocationRecord(
        execution_id=str(row["execution_id"]),
        sequence=row["sequence"],
        tool_key=row["tool_key"],
        announced_at=row["announced_at"].astimezone(UTC),
        tool_version=row["tool_version"],
        tool_version_id=row["tool_version_id"],
        kind=None if row["kind"] is None else ToolKind(row["kind"]),
        side_effect=None if row["side_effect"] is None else SideEffect(row["side_effect"]),
        outcome=None if row["outcome"] is None else InvocationOutcome(row["outcome"]),
        dispatched=row["dispatched"],
        error_code=row["error_code"],
        resolved_at=None if resolved_at is None else resolved_at.astimezone(UTC),
        duration_ms=row["duration_ms"],
        argument_bytes=row["argument_bytes"],
        result_bytes=row["result_bytes"],
    )


def close_unresolved_calls(execution_id: UUID, resolved_at: Any) -> Any:
    """Every call still in flight may have reached its tool: ``outcome_unknown``, never replayed."""
    return (
        update(INVOCATIONS)
        .where(
            INVOCATIONS.c.execution_id == execution_id,
            INVOCATIONS.c.state == IN_FLIGHT_CALL,
        )
        .values(
            state=_RESOLVED,
            outcome=InvocationOutcome.OUTCOME_UNKNOWN.value,
            dispatched=True,
            error_code=ToolOutcomeUnknownError.code,
            resolved_at=resolved_at,
        )
    )
