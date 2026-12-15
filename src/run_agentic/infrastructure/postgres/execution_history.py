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

Model attempts (M4, revision 0002) and the crash boundary
---------------------------------------------------------
* ``record_attempt_started`` inserts an ``in_flight`` attempt row in its own short transaction
  **before** the provider is called, after locking the execution row ``FOR SHARE`` so a concurrent
  finaliser or reconciler waits for it. No transaction is open while the provider runs.
* ``record_finished`` resolves the attempts in the **same transaction** as the compare-and-swap, and
  only the winner of that swap writes them, so repeated or racing finalisation cannot duplicate an
  attempt or its usage. Rows that were announced but not resolved by the caller become
  ``outcome_unknown``.
* ``reconcile_stale`` closes a crashed execution's ``in_flight`` attempts as ``outcome_unknown``
  (``dispatched`` stays true: the call may have been sent, and "not dispatched" is never inferred
  from a missing response) and computes the totals from the durable attempts only.

Tool calls (M5, revision 0003) and the same boundary
----------------------------------------------------
* ``record_call_started`` commits an ``in_flight`` row in its own short transaction, after locking
  the execution row ``FOR SHARE``; no transaction is open while the tool runs. A refusal before
  dispatch is written once, already ``not_dispatched``.
* ``record_call_resolved`` is a compare-and-swap on ``state = 'in_flight'``, so a late completion
  cannot replace an outcome that finalisation or reconciliation already recorded.
* ``record_finished`` and ``reconcile_stale`` close unresolved calls as ``outcome_unknown`` in the
  same transaction that ends the execution. Nothing is ever replayed.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from sqlalchemy import ColumnElement, Table, false, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from run_agentic.domain.agent_registry import Page
from run_agentic.domain.agents import TokenUsage
from run_agentic.domain.errors import (
    ExecutionIdConflictError,
    RunAgenticError,
    ToolInvocationConflictError,
)
from run_agentic.domain.executions import (
    ERROR_INTERRUPTED,
    ExecutionOutcome,
    ExecutionQuery,
    ExecutionRecord,
    ExecutionRecordStatus,
)
from run_agentic.domain.llm import (
    AttemptOutcome,
    AttemptRecord,
    ModelRef,
    ModelRunSummary,
    UsageReport,
    UsageStatus,
    close_unresolved,
    summarize_attempts,
)
from run_agentic.domain.tools import InvocationOutcome, ToolInvocationRecord
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.models import (
    AgentExecutionAttemptRow,
    AgentExecutionRow,
    AgentRow,
)
from run_agentic.infrastructure.postgres.tool_invocation_rows import (
    IN_FLIGHT_CALL,
    INVOCATION_ERRORS,
    INVOCATIONS,
    call_from,
    call_values,
    close_unresolved_calls,
    resolution_values,
)
from run_agentic.infrastructure.postgres.writes import execute_write

EXECUTIONS: Final[Table] = AgentExecutionRow.__table__  # type: ignore[assignment]
AGENTS: Final[Table] = AgentRow.__table__  # type: ignore[assignment]
ATTEMPTS: Final[Table] = AgentExecutionAttemptRow.__table__  # type: ignore[assignment]

_CONSTRAINT_ERRORS: Final[dict[str, type[RunAgenticError]]] = {
    "pk_agent_executions": ExecutionIdConflictError,
}
_IN_FLIGHT: Final[str] = AttemptOutcome.IN_FLIGHT.value
_RESOLVABLE: Final = (
    "response_model",
    "dispatched",
    "outcome",
    "duration_ms",
    "input_tokens",
    "output_tokens",
    "estimated_cost_micros",
    "price_table_id",
    "error_code",
    "provider_request_id",
)
ERROR_ATTEMPT_UNRESOLVED: Final = "ATTEMPT_UNRESOLVED"

_RUNNING: Final[str] = ExecutionRecordStatus.RUNNING.value


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _as_uuid(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None


def _record_from(row: Mapping[str, Any]) -> ExecutionRecord:
    usage = (
        None
        if row["input_tokens"] is None
        else TokenUsage(input_tokens=row["input_tokens"], output_tokens=row["output_tokens"])
    )
    completed_at = row["completed_at"]
    model_run = (
        None
        if row["provider"] is None
        else ModelRunSummary(
            model=ModelRef(row["provider"], row["model"]),
            response_model=row["response_model"],
            attempt_count=row["attempt_count"],
            fallback_used=row["fallback_used"],
            usage=UsageReport(row["input_tokens"], row["output_tokens"]),
            usage_status=UsageStatus(row["usage_status"]),
            estimated_cost_micros=row["estimated_cost_micros"],
            price_table_id=row["price_table_id"],
        )
    )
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
        model_run=model_run,
    )


def _attempt_from(row: Mapping[str, Any]) -> AttemptRecord:
    return AttemptRecord(
        number=row["attempt_number"],
        model=ModelRef(row["provider"], row["model"]),
        dispatched=row["dispatched"],
        outcome=AttemptOutcome(row["outcome"]),
        started_at=_utc(row["started_at"]),
        duration_ms=row["duration_ms"],
        usage=UsageReport(row["input_tokens"], row["output_tokens"]),
        estimated_cost_micros=row["estimated_cost_micros"],
        error_code=row["error_code"],
        response_model=row["response_model"],
        provider_request_id=row["provider_request_id"],
        price_table_id=row["price_table_id"],
    )


def _attempt_values(execution_id: UUID, attempt: AttemptRecord) -> dict[str, Any]:
    usage = attempt.usage
    return {
        "execution_id": execution_id,
        "attempt_number": attempt.number,
        "provider": attempt.model.provider,
        "model": attempt.model.model,
        "response_model": attempt.response_model,
        "dispatched": attempt.dispatched,
        "outcome": attempt.outcome.value,
        "started_at": attempt.started_at,
        "duration_ms": attempt.duration_ms,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "estimated_cost_micros": attempt.estimated_cost_micros,
        "price_table_id": attempt.price_table_id,
        "error_code": attempt.error_code,
        "provider_request_id": attempt.provider_request_id,
    }


def _model_run_values(run: ModelRunSummary | None) -> dict[str, Any]:
    if run is None:
        return {}
    return {
        "provider": run.model.provider,
        "model": run.model.model,
        "response_model": run.response_model,
        "attempt_count": run.attempt_count,
        "fallback_used": run.fallback_used,
        "usage_status": run.usage_status.value,
        "estimated_cost_micros": run.estimated_cost_micros,
        "price_table_id": run.price_table_id,
    }


def _filters(query: ExecutionQuery) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if query.agent_id is not None:
        conditions.append(EXECUTIONS.c.agent_id == query.agent_id)
    if query.version is not None:
        conditions.append(EXECUTIONS.c.agent_version == query.version)
    if query.status is not None:
        conditions.append(EXECUTIONS.c.status == query.status.value)
    if query.parent_execution_id is not None:
        # No delegations are stored here yet (M6 Phase 4), so no execution has a parent.
        conditions.append(false())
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
                **_model_run_values(outcome.model_run),
            )
        )
        async with self._db.write_tx() as session:
            result = await execute_write(session, statement, _CONSTRAINT_ERRORS)
            if result.rowcount != 1:
                return False  # missing or already finished: this caller writes nothing more
            await self._resolve_attempts(session, execution_id, outcome.attempts)
            await execute_write(
                session, close_unresolved_calls(execution_id, self._now()), INVOCATION_ERRORS
            )
        return True

    @staticmethod
    async def _resolve_attempts(
        session: Any, execution_id: UUID, attempts: Sequence[AttemptRecord]
    ) -> None:
        """Runs only for the compare-and-swap winner, inside its transaction."""
        if attempts:
            insert_statement = pg_insert(ATTEMPTS).values(
                [_attempt_values(execution_id, a) for a in attempts]
            )
            await execute_write(
                session,
                insert_statement.on_conflict_do_update(
                    index_elements=[ATTEMPTS.c.execution_id, ATTEMPTS.c.attempt_number],
                    set_={name: insert_statement.excluded[name] for name in _RESOLVABLE},
                    where=ATTEMPTS.c.outcome == _IN_FLIGHT,
                ),
                _CONSTRAINT_ERRORS,
            )
        # An announced attempt the caller did not resolve may have reached the provider.
        await execute_write(
            session,
            update(ATTEMPTS)
            .where(ATTEMPTS.c.execution_id == execution_id, ATTEMPTS.c.outcome == _IN_FLIGHT)
            .values(
                outcome="outcome_unknown", duration_ms=None, error_code=ERROR_ATTEMPT_UNRESOLVED
            ),
            _CONSTRAINT_ERRORS,
        )

    async def record_attempt_started(
        self, execution_id: UUID, number: int, model: ModelRef, started_at: datetime
    ) -> bool:
        async with self._db.write_tx() as session:
            # FOR SHARE: a finaliser or reconciler must wait for this announcement to commit, so an
            # attempt can never be announced for an execution that was already finalised.
            status = (
                await session.execute(
                    select(EXECUTIONS.c.status)
                    .where(EXECUTIONS.c.execution_id == execution_id)
                    .with_for_update(read=True)
                )
            ).scalar_one_or_none()
            if status != _RUNNING:
                return False
            values = {
                "execution_id": execution_id,
                "attempt_number": number,
                "provider": model.provider,
                "model": model.model,
                "dispatched": True,  # sent or possibly sent; never "not dispatched" by default
                "outcome": _IN_FLIGHT,
                "started_at": started_at,
            }
            await execute_write(
                session,
                pg_insert(ATTEMPTS)
                .values(**values)
                .on_conflict_do_nothing(
                    index_elements=[ATTEMPTS.c.execution_id, ATTEMPTS.c.attempt_number]
                ),
                _CONSTRAINT_ERRORS,
            )
        return True

    async def get_attempts(self, execution_id: UUID) -> tuple[AttemptRecord, ...]:
        statement = (
            select(ATTEMPTS)
            .where(ATTEMPTS.c.execution_id == execution_id)
            .order_by(ATTEMPTS.c.attempt_number)
        )
        async with self._db.read_tx() as session:
            rows = (await session.execute(statement)).mappings().all()
        return tuple(_attempt_from(row) for row in rows)

    async def reconcile_stale(self, grace: timedelta) -> int:
        # Candidates are locked in ascending id order, so several reconcilers (instances or
        # operators) acquire row locks in the same order and cannot deadlock one another. Under
        # READ COMMITTED the predicate is re-evaluated on each locked row, so a record finalised
        # in the meantime is skipped and never overwritten. One transaction closes the attempts and
        # the execution together, so a row is never left interrupted with an unresolved attempt.
        candidates = (
            select(EXECUTIONS.c.execution_id)
            .where(*self._stale(grace))
            .order_by(EXECUTIONS.c.execution_id)
            .with_for_update()
        )
        reconciled = 0
        async with self._db.write_tx() as session:
            for execution_id in (await session.execute(candidates)).scalars().all():
                rows = (
                    (
                        await session.execute(
                            select(ATTEMPTS)
                            .where(ATTEMPTS.c.execution_id == execution_id)
                            .order_by(ATTEMPTS.c.attempt_number)
                        )
                    )
                    .mappings()
                    .all()
                )
                attempts = tuple(_attempt_from(row) for row in rows)
                run = summarize_attempts(close_unresolved(attempts))
                if any(a.outcome is AttemptOutcome.IN_FLIGHT for a in attempts):
                    await execute_write(
                        session,
                        update(ATTEMPTS)
                        .where(
                            ATTEMPTS.c.execution_id == execution_id,
                            ATTEMPTS.c.outcome == _IN_FLIGHT,
                        )
                        .values(
                            outcome="outcome_unknown",
                            duration_ms=None,
                            error_code=ERROR_INTERRUPTED,
                        ),
                        _CONSTRAINT_ERRORS,
                    )
                known = run is not None and run.usage.known
                result = await execute_write(
                    session,
                    update(EXECUTIONS)
                    .where(
                        EXECUTIONS.c.execution_id == execution_id, EXECUTIONS.c.status == _RUNNING
                    )
                    .values(
                        status=ExecutionRecordStatus.INTERRUPTED.value,
                        completed_at=self._now(),
                        error_code=ERROR_INTERRUPTED,
                        input_tokens=run.usage.input_tokens if known else None,  # type: ignore[union-attr]
                        output_tokens=run.usage.output_tokens if known else None,  # type: ignore[union-attr]
                        **_model_run_values(run),
                    ),
                    _CONSTRAINT_ERRORS,
                )
                await execute_write(
                    session, close_unresolved_calls(execution_id, self._now()), INVOCATION_ERRORS
                )
                reconciled += int(result.rowcount)
        return reconciled

    # --- tool calls (ToolInvocationRepository) ---------------------------------------------

    @staticmethod
    async def _lock_running(session: Any, execution_id: UUID) -> bool:
        """Lock the execution ``FOR SHARE``: a finaliser or reconciler waits for this commit, so
        no call is added to an execution that has already ended."""
        status = (
            await session.execute(
                select(EXECUTIONS.c.status)
                .where(EXECUTIONS.c.execution_id == execution_id)
                .with_for_update(read=True)
            )
        ).scalar_one_or_none()
        return bool(status == _RUNNING)

    async def record_call_started(self, record: ToolInvocationRecord) -> bool:
        record.ensure_announcement()
        execution_id = _as_uuid(record.execution_id)
        if execution_id is None:
            return False
        async with self._db.write_tx() as session:
            if not await self._lock_running(session, execution_id):
                return False
            await execute_write(
                session,
                insert(INVOCATIONS).values(**call_values(execution_id, record)),
                INVOCATION_ERRORS,
            )
        return True

    async def record_call_resolved(self, record: ToolInvocationRecord) -> None:
        if record.in_flight:
            msg = "A resolution has an outcome."
            raise ValueError(msg)
        execution_id = _as_uuid(record.execution_id)
        if execution_id is None:
            raise ToolInvocationConflictError
        async with self._db.write_tx() as session:
            if not await self._resolve_call(session, execution_id, record):
                raise ToolInvocationConflictError

    @staticmethod
    async def _resolve_call(session: Any, execution_id: UUID, record: ToolInvocationRecord) -> bool:
        result = await execute_write(
            session,
            update(INVOCATIONS)
            .where(
                INVOCATIONS.c.execution_id == execution_id,
                INVOCATIONS.c.sequence == record.sequence,
                INVOCATIONS.c.state == IN_FLIGHT_CALL,
            )
            .values(**resolution_values(record)),
            INVOCATION_ERRORS,
        )
        return bool(result.rowcount == 1)

    async def record_call_denied(self, record: ToolInvocationRecord) -> bool:
        if record.outcome is not InvocationOutcome.NOT_DISPATCHED:
            msg = "A denial is not_dispatched."
            raise ValueError(msg)
        execution_id = _as_uuid(record.execution_id)
        if execution_id is None:
            return False
        async with self._db.write_tx() as session:
            running = await self._lock_running(session, execution_id)
            state = (
                await session.execute(
                    select(INVOCATIONS.c.state)
                    .where(
                        INVOCATIONS.c.execution_id == execution_id,
                        INVOCATIONS.c.sequence == record.sequence,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if state is not None and state != IN_FLIGHT_CALL:
                raise ToolInvocationConflictError
            if not running:
                return False
            if state is None:
                await execute_write(
                    session,
                    insert(INVOCATIONS).values(**call_values(execution_id, record)),
                    INVOCATION_ERRORS,
                )
            elif not await self._resolve_call(session, execution_id, record):
                raise ToolInvocationConflictError  # pragma: no cover - the row is locked
        return True

    async def list_calls(self, execution_id: str) -> tuple[ToolInvocationRecord, ...]:
        key = _as_uuid(execution_id)
        if key is None:
            return ()
        statement = (
            select(INVOCATIONS)
            .where(INVOCATIONS.c.execution_id == key)
            .order_by(INVOCATIONS.c.sequence)
        )
        async with self._db.read_tx() as session:
            rows = (await session.execute(statement)).mappings().all()
        return tuple(call_from(dict(row)) for row in rows)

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
