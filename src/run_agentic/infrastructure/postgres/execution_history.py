"""PostgreSQL :class:`ExecutionHistoryRepository` adapter (table ``run_core.agent_executions``).

Every port method is one short transaction; nothing is held while an agent runs.

* ``record_started`` inserts a RUNNING row. The composite foreign key requires the exact
  ``(version_id, agent_id, version number)`` to exist, so a record can never reference a version
  that was not stored.
* ``record_finished`` is a compare-and-swap: ``UPDATE ... WHERE status = 'running'``. Row-level
  locking makes a concurrent finaliser or reconciler wait, re-evaluate the predicate on the
  committed row, and match nothing, so exactly one transition wins and the stored terminal result
  is never changed (a trigger enforces the same rule in the database).
* ``reconcile_stale`` is one conditional ``UPDATE`` using the database clock (skew-safe across
  instances). It marks the outcome unknown (``interrupted``); it never re-runs an agent and never
  invents usage or duration.
* ``list`` reads items and the total in one REPEATABLE READ snapshot, so an empty page past the
  end still reports the true total.

Unknown token usage is stored as NULL/NULL and zero usage as 0/0; the distinction is preserved.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from sqlalchemy import ColumnElement, Table, func, insert, select, update

from run_agentic.domain.agent_registry import Page
from run_agentic.domain.agents import TokenUsage
from run_agentic.domain.errors import ExecutionIdConflictError, RunAgenticError
from run_agentic.domain.executions import (
    ERROR_INTERRUPTED,
    ExecutionOutcome,
    ExecutionQuery,
    ExecutionRecord,
    ExecutionRecordStatus,
)
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.models import AgentExecutionRow, AgentRow
from run_agentic.infrastructure.postgres.writes import execute_write

EXECUTIONS: Final[Table] = AgentExecutionRow.__table__  # type: ignore[assignment]
AGENTS: Final[Table] = AgentRow.__table__  # type: ignore[assignment]

_CONSTRAINT_ERRORS: Final[dict[str, type[RunAgenticError]]] = {
    "pk_agent_executions": ExecutionIdConflictError,
}

_RUNNING: Final[str] = ExecutionRecordStatus.RUNNING.value


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _record_from(row: Mapping[str, Any]) -> ExecutionRecord:
    usage = (
        None
        if row["input_tokens"] is None
        else TokenUsage(input_tokens=row["input_tokens"], output_tokens=row["output_tokens"])
    )
    completed_at = row["completed_at"]
    return ExecutionRecord(
        execution_id=row["execution_id"],
        correlation_id=row["correlation_id"],
        agent_id=row["agent_id"],
        agent_key=row["agent_key"],
        version_id=row["version_id"],
        version_number=row["agent_version"],
        runtime_type=row["runtime_type"],
        status=ExecutionRecordStatus(row["status"]),
        started_at=_utc(row["started_at"]),
        deadline_at=_utc(row["deadline_at"]),
        completed_at=None if completed_at is None else _utc(completed_at),
        duration_ms=row["duration_ms"],
        usage=usage,
        error_code=row["error_code"],
    )


def _filters(query: ExecutionQuery) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if query.agent_id is not None:
        conditions.append(EXECUTIONS.c.agent_id == query.agent_id)
    if query.version is not None:
        conditions.append(EXECUTIONS.c.agent_version == query.version)
    if query.status is not None:
        conditions.append(EXECUTIONS.c.status == query.status.value)
    return conditions


class PostgresExecutionHistoryRepository:
    """``clock`` overrides the reconciliation time (tests only); by default the database clock."""

    def __init__(
        self, database: PostgresDatabase, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self._db = database
        self._clock = clock

    def _now(self) -> Any:
        return func.now() if self._clock is None else self._clock()

    # --- writes ----------------------------------------------------------------------------

    async def record_started(self, record: ExecutionRecord) -> None:
        if record.status is not ExecutionRecordStatus.RUNNING:
            msg = "A new execution record must be RUNNING."
            raise ValueError(msg)
        values = {
            "execution_id": record.execution_id,
            "correlation_id": record.correlation_id,
            "agent_id": record.agent_id,
            "version_id": record.version_id,
            "agent_version": record.version_number,
            "runtime_type": record.runtime_type,
            "status": record.status.value,
            "started_at": record.started_at,
            "deadline_at": record.deadline_at,
        }
        async with self._db.write_tx() as session:
            await execute_write(session, insert(EXECUTIONS).values(**values), _CONSTRAINT_ERRORS)

    async def record_finished(self, execution_id: UUID, outcome: ExecutionOutcome) -> bool:
        usage = outcome.usage
        statement = (
            update(EXECUTIONS)
            .where(EXECUTIONS.c.execution_id == execution_id, EXECUTIONS.c.status == _RUNNING)
            .values(
                status=outcome.status.value,
                completed_at=outcome.completed_at,
                duration_ms=outcome.duration_ms,
                input_tokens=None if usage is None else usage.input_tokens,
                output_tokens=None if usage is None else usage.output_tokens,
                error_code=outcome.error_code,
            )
        )
        async with self._db.write_tx() as session:
            result = await execute_write(session, statement, _CONSTRAINT_ERRORS)
        return bool(result.rowcount == 1)

    async def reconcile_stale(self, grace: timedelta) -> int:
        # Candidates are locked in ascending id order, so several reconcilers (instances or
        # operators) acquire row locks in the same order and cannot deadlock one another. Under
        # READ COMMITTED the predicate is re-evaluated on each locked row, so a record finalised
        # in the meantime is skipped and never overwritten.
        candidates = (
            select(EXECUTIONS.c.execution_id)
            .where(*self._stale(grace))
            .order_by(EXECUTIONS.c.execution_id)
            .with_for_update()
            .scalar_subquery()
        )
        statement = (
            update(EXECUTIONS)
            .where(EXECUTIONS.c.execution_id.in_(candidates), EXECUTIONS.c.status == _RUNNING)
            .values(
                status=ExecutionRecordStatus.INTERRUPTED.value,
                completed_at=self._now(),
                error_code=ERROR_INTERRUPTED,
            )
        )
        async with self._db.write_tx() as session:
            result = await execute_write(session, statement, _CONSTRAINT_ERRORS)
        return int(result.rowcount)

    # --- reads -----------------------------------------------------------------------------

    @staticmethod
    def _select() -> Any:
        return select(EXECUTIONS, AGENTS.c.key.label("agent_key")).join_from(
            EXECUTIONS, AGENTS, EXECUTIONS.c.agent_id == AGENTS.c.agent_id
        )

    async def get(self, execution_id: UUID) -> ExecutionRecord | None:
        statement = self._select().where(EXECUTIONS.c.execution_id == execution_id)
        async with self._db.read_tx() as session:
            row = (await session.execute(statement)).mappings().first()
        return None if row is None else _record_from(row)

    async def list(self, query: ExecutionQuery) -> Page[ExecutionRecord]:
        conditions = _filters(query)
        items = (
            self._select()
            .where(*conditions)
            .order_by(EXECUTIONS.c.started_at.desc(), EXECUTIONS.c.execution_id.desc())
            .limit(query.limit)
            .offset(query.offset)
        )
        total = select(func.count()).select_from(EXECUTIONS).where(*conditions)
        async with self._db.read_tx() as session:  # one snapshot for items and total
            rows = (await session.execute(items)).mappings().all()
            count = (await session.execute(total)).scalar_one()
        return Page(
            items=tuple(_record_from(row) for row in rows),
            total=int(count),
            limit=query.limit,
            offset=query.offset,
        )

    def _stale(self, grace: timedelta) -> Sequence[ColumnElement[bool]]:
        return [
            EXECUTIONS.c.status == _RUNNING,
            EXECUTIONS.c.deadline_at < self._now() - grace,
        ]

    async def count_stale(self, grace: timedelta) -> int:
        statement = select(func.count()).select_from(EXECUTIONS).where(*self._stale(grace))
        async with self._db.read_tx() as session:
            return int((await session.execute(statement)).scalar_one())
