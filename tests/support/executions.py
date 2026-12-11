"""Builders for execution-history tests."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4, uuid5

from run_agentic.domain.agents import TokenUsage
from run_agentic.domain.executions import (
    ExecutionOutcome,
    ExecutionRecord,
    ExecutionRecordStatus,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
S = ExecutionRecordStatus


def make_record(
    *,
    execution_id: UUID | None = None,
    agent_id: UUID | None = None,
    version_number: int = 1,
    started_at: datetime = T0,
    deadline_seconds: float = 30.0,
) -> ExecutionRecord:
    agent = agent_id or uuid4()
    return ExecutionRecord(
        execution_id=execution_id or uuid4(),
        correlation_id="corr-12345678",
        agent_id=agent,
        agent_key=f"agent-{agent.hex[:12]}",  # unique per agent, so a stored agent can match
        version_id=uuid5(agent, f"version-{version_number}"),  # one id per (agent, number)
        version_number=version_number,
        runtime_type="python",
        status=S.RUNNING,
        started_at=started_at,
        deadline_at=started_at + timedelta(seconds=deadline_seconds),
    )


def completed(at: datetime = T0 + timedelta(seconds=1)) -> ExecutionOutcome:
    return ExecutionOutcome(
        status=S.COMPLETED,
        completed_at=at,
        duration_ms=5.0,
        usage=TokenUsage(input_tokens=1, output_tokens=2),
    )


def failed(
    at: datetime = T0 + timedelta(seconds=1),
    status: S = S.FAILED,
    code: str = "AGENT_EXECUTION_FAILED",
) -> ExecutionOutcome:
    return ExecutionOutcome(status=status, completed_at=at, duration_ms=5.0, error_code=code)
