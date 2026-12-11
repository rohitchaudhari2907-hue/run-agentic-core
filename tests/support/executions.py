"""Builders for execution-history tests."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4, uuid5

from run_agentic.domain.agents import TokenUsage
from run_agentic.domain.executions import (
    ExecutionOutcome,
    ExecutionRecord,
    ExecutionRecordStatus,
)
from run_agentic.domain.llm import (
    AttemptOutcome,
    AttemptRecord,
    ModelRef,
    UsageReport,
    summarize_attempts,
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


# --- M4: model attempts ------------------------------------------------------------------------

A = AttemptOutcome
ROUTE_A = ModelRef("fake", "alpha")
ROUTE_B = ModelRef("fake", "beta")
PRICE_TABLE = "prices-1"


def attempt(
    number: int = 1,
    outcome: AttemptOutcome = A.SUCCEEDED,
    *,
    model: ModelRef = ROUTE_A,
    usage: UsageReport | None = None,
    dispatched: bool = True,
    cost: int | None = None,
    error_code: str | None = None,
    response_model: str | None = None,
    started_at: datetime = T0,
) -> AttemptRecord:
    """A resolved attempt. Usage defaults to *unknown*; a cost is an estimate naming its table."""
    usage = usage if usage is not None else UsageReport()
    if outcome is not A.SUCCEEDED and error_code is None:
        error_code = "LLM_FAILED"
    return AttemptRecord(
        number=number,
        model=model,
        dispatched=dispatched,
        outcome=outcome,
        started_at=started_at,
        duration_ms=12.5,
        usage=usage if dispatched else UsageReport(),
        estimated_cost_micros=cost,
        error_code=error_code,
        response_model=response_model,
        provider_request_id=f"req_{number}" if dispatched else None,
        price_table_id=PRICE_TABLE if cost is not None else None,
    )


def llm_outcome(
    status: ExecutionRecordStatus,
    attempts: list[AttemptRecord],
    *,
    at: datetime = T0 + timedelta(seconds=1),
    error_code: str | None = None,
) -> ExecutionOutcome:
    """A terminal outcome with attempts; totals are derived from them, as the use case does."""
    run = summarize_attempts(tuple(attempts))
    known = run is not None and run.usage.known
    return ExecutionOutcome(
        status=status,
        completed_at=at,
        duration_ms=5.0,
        usage=TokenUsage(run.usage.input_tokens or 0, run.usage.output_tokens or 0)  # type: ignore[union-attr]
        if known
        else None,
        error_code=error_code,
        model_run=run,
        attempts=tuple(attempts),
    )
