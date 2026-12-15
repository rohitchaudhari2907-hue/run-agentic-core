"""PostgreSQL :class:`RunRepository` behaviour for :class:`PostgresExecutionHistoryRepository`.

Lock order, the same in every transaction so none can deadlock another: the execution row first
(``FOR SHARE``, ``FOR UPDATE`` or the compare-and-swap update), then the run row. The runtime role
has no ``DELETE``: clearing sets ``payload`` to ``NULL``.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Table, and_, func, insert, null, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from run_agentic.domain.delegation import DelegationRecord
from run_agentic.domain.errors import RunAgenticError
from run_agentic.domain.executions import ExecutionRecord, ExecutionRecordStatus, StepCheckpoint
from run_agentic.domain.json_types import freeze_json_object, json_size_bytes, thaw_json
from run_agentic.domain.llm import AttemptRecord
from run_agentic.domain.runs import (
    CLEARED_STATES,
    INPUT_CHECKPOINT,
    AttemptReservation,
    ClaimKind,
    NewRun,
    RequestClaim,
    ResumeClaim,
    RootStart,
    RootStartKind,
    RunCheckpoints,
    RunRecord,
    RunState,
    settle_state,
)
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.delegation_rows import DELEGATIONS, delegation_from
from run_agentic.infrastructure.postgres.models import (
    AgentExecutionRow,
    ExecutionRequestRow,
    RunBudgetReservationRow,
    WorkflowCheckpointRow,
    WorkflowRunExecutionRow,
    WorkflowRunRow,
)
from run_agentic.infrastructure.postgres.writes import execute_write

RUNS: Final[Table] = WorkflowRunRow.__table__  # type: ignore[assignment]
RUN_EXECUTIONS: Final[Table] = WorkflowRunExecutionRow.__table__  # type: ignore[assignment]
CHECKPOINTS: Final[Table] = WorkflowCheckpointRow.__table__  # type: ignore[assignment]
REQUESTS: Final[Table] = ExecutionRequestRow.__table__  # type: ignore[assignment]
RESERVATIONS: Final[Table] = RunBudgetReservationRow.__table__  # type: ignore[assignment]
_EXECUTIONS: Final[Table] = AgentExecutionRow.__table__  # type: ignore[assignment]

_NO_ERRORS: Final[dict[str, type[RunAgenticError]]] = {}


class Fenced(RunAgenticError):
    """Raised inside a transaction to roll it back: the writer no longer owns the run."""


class _Settled(RunAgenticError):
    """Raised inside ``start_root`` to roll back and hand back a duplicate or a conflict."""

    def __init__(self, result: RootStart) -> None:
        super().__init__()
        self.result = result


def _utc(value: datetime) -> datetime:
    return value


def run_from(row: Any) -> RunRecord:
    return RunRecord(
        run_id=row["run_id"],
        agent_id=row["agent_id"],
        version_id=row["version_id"],
        state=RunState(row["state"]),
        owner_execution_id=row["owner_execution_id"],
        fencing=row["fencing"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        max_depth=row["max_depth"],
        max_delegations=row["max_delegations"],
        max_parallel=row["max_parallel"],
        budget_micros=row["budget_micros"],
        delegations_used=row["delegations_used"],
        resumed_from=row["resumed_from"],
        ordinal=row["ordinal"],
    )


# --- steps run inside the transactions of the history writes ---------------------------------


async def fenced(session: Any, checkpoint: StepCheckpoint) -> bool:
    """The run is still running under the fencing number the writer holds (locks the run row)."""
    found = (
        await session.execute(
            select(RUNS.c.run_id)
            .where(
                RUNS.c.run_id == checkpoint.run_id,
                RUNS.c.fencing == checkpoint.fencing,
                RUNS.c.state == RunState.RUNNING.value,
            )
            .with_for_update(read=True)
        )
    ).first()
    return found is not None


async def store_checkpoint(session: Any, checkpoint: StepCheckpoint, now: Any) -> None:
    await execute_write(
        session,
        pg_insert(CHECKPOINTS)
        .values(
            run_id=checkpoint.run_id,
            step_id=checkpoint.step_id,
            payload=thaw_json(checkpoint.payload),
            size_bytes=json_size_bytes(checkpoint.payload),
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=[CHECKPOINTS.c.run_id, CHECKPOINTS.c.step_id]),
        _NO_ERRORS,
    )


async def may_write(session: Any, parent_execution_id: UUID) -> bool:
    """A root execution of a run may start work only while it is the run's current owner."""
    row = (
        await session.execute(
            select(RUNS.c.state, RUNS.c.owner_execution_id)
            .join(RUN_EXECUTIONS, RUN_EXECUTIONS.c.run_id == RUNS.c.run_id)
            .where(RUN_EXECUTIONS.c.execution_id == parent_execution_id)
            .with_for_update(read=True, of=RUNS)
        )
    ).first()
    if row is None:
        return True  # not a run (a standalone or nested execution)
    return bool(row[0] == RunState.RUNNING.value and row[1] == parent_execution_id)


async def reserve(
    session: Any, execution_id: UUID, number: int, reservation: AttemptReservation, now: Any
) -> bool:
    """Hold the attempt's worst case in the run's budget, with the run locked."""
    run = (
        (
            await session.execute(
                select(RUNS.c.state, RUNS.c.budget_micros)
                .where(RUNS.c.run_id == reservation.run_id)
                .with_for_update()
            )
        )
        .mappings()
        .first()
    )
    if run is None or run["state"] != RunState.RUNNING.value:
        return False
    if run["budget_micros"] is not None:
        others = (
            await session.execute(
                select(func.coalesce(func.sum(RESERVATIONS.c.micros), 0)).where(
                    RESERVATIONS.c.run_id == reservation.run_id,
                    ~and_(
                        RESERVATIONS.c.execution_id == execution_id,
                        RESERVATIONS.c.attempt_number == number,
                    ),
                )
            )
        ).scalar_one()
        if int(others) + reservation.micros > run["budget_micros"]:
            return False
    insert_statement = pg_insert(RESERVATIONS).values(
        execution_id=execution_id,
        attempt_number=number,
        run_id=reservation.run_id,
        micros=reservation.micros,
        created_at=now,
        updated_at=now,
    )
    await execute_write(
        session,
        insert_statement.on_conflict_do_update(
            index_elements=[RESERVATIONS.c.execution_id, RESERVATIONS.c.attempt_number],
            set_={"micros": reservation.micros, "updated_at": now},
        ),
        _NO_ERRORS,
    )
    return True


async def settle_reservations(
    session: Any, execution_id: UUID, attempts: Sequence[AttemptRecord], now: Any
) -> None:
    """A reservation becomes the estimate only when usage is known, and is released only when
    the request certainly never left; an unknown outcome keeps the worst case."""
    for attempt in attempts:
        if not attempt.dispatched:
            micros: int | None = 0
        else:
            micros = attempt.estimated_cost_micros
        if micros is None:
            continue
        await execute_write(
            session,
            update(RESERVATIONS)
            .where(
                RESERVATIONS.c.execution_id == execution_id,
                RESERVATIONS.c.attempt_number == attempt.number,
            )
            .values(micros=micros, updated_at=now),
            _NO_ERRORS,
        )


async def clear_checkpoints(session: Any, run_id: UUID, now: Any) -> None:
    await execute_write(
        session,
        update(CHECKPOINTS)
        .where(CHECKPOINTS.c.run_id == run_id, CHECKPOINTS.c.payload.is_not(None))
        .values(payload=null(), cleared_at=now),
        _NO_ERRORS,
    )


async def settle_run(
    session: Any, execution_id: UUID, status: ExecutionRecordStatus, now: Any
) -> None:
    """The end of a root execution decides its run, in the same transaction (no-op for others)."""
    run = (
        (
            await session.execute(
                select(RUNS.c.run_id)
                .where(
                    RUNS.c.owner_execution_id == execution_id,
                    RUNS.c.state == RunState.RUNNING.value,
                )
                .with_for_update()
            )
        )
        .mappings()
        .first()
    )
    if run is None:
        return
    run_id = run["run_id"]
    rows = (
        (
            await session.execute(
                select(DELEGATIONS)
                .where(DELEGATIONS.c.parent_execution_id == execution_id)
                .order_by(DELEGATIONS.c.sequence)
            )
        )
        .mappings()
        .all()
    )
    delegations: tuple[DelegationRecord, ...] = tuple(delegation_from(dict(r)) for r in rows)
    retained = set(
        (
            await session.execute(
                select(CHECKPOINTS.c.step_id).where(
                    CHECKPOINTS.c.run_id == run_id,
                    CHECKPOINTS.c.payload.is_not(None),
                    CHECKPOINTS.c.step_id != INPUT_CHECKPOINT,
                )
            )
        )
        .scalars()
        .all()
    )
    state = settle_state(status, delegations, retained)
    await execute_write(
        session,
        update(RUNS).where(RUNS.c.run_id == run_id).values(state=state.value, updated_at=now),
        _NO_ERRORS,
    )
    if state in CLEARED_STATES:
        await clear_checkpoints(session, run_id, now)


async def settle_ended_runs(session: Any, now: Any) -> None:
    """After reconciliation: a run whose owner execution ended without settling it."""
    ended = (
        await session.execute(
            select(RUNS.c.owner_execution_id, _EXECUTIONS.c.status)
            .join(_EXECUTIONS, _EXECUTIONS.c.execution_id == RUNS.c.owner_execution_id)
            .where(
                RUNS.c.state == RunState.RUNNING.value,
                _EXECUTIONS.c.status != ExecutionRecordStatus.RUNNING.value,
            )
            .order_by(RUNS.c.run_id)
        )
    ).all()
    for owner, status in ended:
        await settle_run(session, owner, ExecutionRecordStatus(status), now)


class PostgresRuns:
    """Mixed into the history repository, which provides ``_db``, ``_now`` and
    ``_insert_execution``."""

    _db: PostgresDatabase

    def _now(self) -> Any: ...

    async def _insert_execution(self, session: Any, record: ExecutionRecord) -> None: ...

    async def start_root(
        self,
        record: ExecutionRecord,
        *,
        run: NewRun | None = None,
        request: RequestClaim | None = None,
    ) -> RootStart:
        try:
            async with self._db.write_tx() as session:
                if request is not None:
                    await self._claim_request(session, record, request)
                else:
                    await self._insert_execution(session, record)
                if run is not None:
                    await self._insert_run(session, record, run)
        except _Settled as settled:  # nothing was stored: the transaction rolled back
            return settled.result
        return RootStart(RootStartKind.NEW, record.execution_id, record.status)

    async def _claim_request(
        self, session: Any, record: ExecutionRecord, request: RequestClaim
    ) -> None:
        scope = and_(
            REQUESTS.c.agent_id == record.agent_id, REQUESTS.c.key_hash == request.key_hash
        )
        held = (
            (await session.execute(select(REQUESTS).where(scope).with_for_update()))
            .mappings()
            .first()
        )
        if held is not None and not await self._expired(session, held):
            raise _Settled(await self._verdict(session, held, request))
        await self._insert_execution(session, record)
        if held is not None:  # an expired key whose original is no longer running: take it over
            taken = await execute_write(
                session,
                update(REQUESTS)
                .where(scope, REQUESTS.c.execution_id == held["execution_id"])
                .values(
                    fingerprint=request.fingerprint,
                    execution_id=record.execution_id,
                    created_at=record.started_at,
                    expires_at=request.expires_at,
                ),
                _NO_ERRORS,
            )
            if taken.rowcount != 1:  # pragma: no cover - the row is locked
                raise _Settled(RootStart(RootStartKind.CONFLICT))
            return
        inserted = await execute_write(
            session,
            pg_insert(REQUESTS)
            .values(
                agent_id=record.agent_id,
                key_hash=request.key_hash,
                fingerprint=request.fingerprint,
                execution_id=record.execution_id,
                created_at=record.started_at,
                expires_at=request.expires_at,
            )
            .on_conflict_do_nothing(index_elements=[REQUESTS.c.agent_id, REQUESTS.c.key_hash])
            .returning(REQUESTS.c.key_hash),
            _NO_ERRORS,
        )
        if inserted.first() is None:
            # A simultaneous first request committed the key between our read and our insert.
            winner = (await session.execute(select(REQUESTS).where(scope))).mappings().first()
            assert winner is not None  # noqa: S101 - the conflict proves it exists
            raise _Settled(await self._verdict(session, winner, request))

    @staticmethod
    async def _original_status(session: Any, execution_id: UUID) -> str | None:
        return (
            await session.execute(
                select(_EXECUTIONS.c.status).where(_EXECUTIONS.c.execution_id == execution_id)
            )
        ).scalar_one_or_none()

    async def _expired(self, session: Any, held: Any) -> bool:
        """Expired and not protecting a still-running original."""
        status = await self._original_status(session, held["execution_id"])
        if status == ExecutionRecordStatus.RUNNING.value:
            return False
        now = (await session.execute(select(self._now()))).scalar_one()
        return bool(held["expires_at"] <= now)

    async def _verdict(self, session: Any, held: Any, request: RequestClaim) -> RootStart:
        if held["fingerprint"] != request.fingerprint:
            return RootStart(RootStartKind.CONFLICT)
        status = await self._original_status(session, held["execution_id"])
        run = (
            (
                await session.execute(
                    select(RUNS)
                    .join(RUN_EXECUTIONS, RUN_EXECUTIONS.c.run_id == RUNS.c.run_id)
                    .where(RUN_EXECUTIONS.c.execution_id == held["execution_id"])
                )
            )
            .mappings()
            .first()
        )
        return RootStart(
            RootStartKind.DUPLICATE,
            held["execution_id"],
            None if status is None else ExecutionRecordStatus(status),
            None if run is None else run_from(run),
        )

    async def _insert_run(self, session: Any, record: ExecutionRecord, run: NewRun) -> None:
        now = self._now()
        await execute_write(
            session,
            insert(RUNS).values(
                run_id=record.execution_id,
                agent_id=record.agent_id,
                version_id=record.version_id,
                state=RunState.RUNNING.value,
                owner_execution_id=record.execution_id,
                resumed_from=None,
                fencing=1,
                ordinal=1,
                created_at=record.started_at,
                updated_at=now,
                expires_at=run.expires_at,
                max_depth=run.max_depth,
                max_delegations=run.max_delegations,
                max_parallel=run.max_parallel,
                budget_micros=run.budget_micros,
                delegations_used=0,
            ),
            _NO_ERRORS,
        )
        await execute_write(
            session,
            insert(RUN_EXECUTIONS).values(
                execution_id=record.execution_id, run_id=record.execution_id, ordinal=1, fencing=1
            ),
            _NO_ERRORS,
        )
        await execute_write(
            session,
            insert(CHECKPOINTS).values(
                run_id=record.execution_id,
                step_id=INPUT_CHECKPOINT,
                payload=thaw_json(run.input_payload),
                size_bytes=json_size_bytes(run.input_payload),
                created_at=now,
            ),
            _NO_ERRORS,
        )

    async def get_run(self, run_id: UUID) -> RunRecord | None:
        async with self._db.read_tx() as session:
            row = (
                (await session.execute(select(RUNS).where(RUNS.c.run_id == run_id)))
                .mappings()
                .first()
            )
        return None if row is None else run_from(row)

    async def run_of(self, execution_id: UUID) -> RunRecord | None:
        async with self._db.read_tx() as session:
            row = (
                (
                    await session.execute(
                        select(RUNS)
                        .join(RUN_EXECUTIONS, RUN_EXECUTIONS.c.run_id == RUNS.c.run_id)
                        .where(RUN_EXECUTIONS.c.execution_id == execution_id)
                    )
                )
                .mappings()
                .first()
            )
        return None if row is None else run_from(row)

    async def claim_resume(
        self, run_id: UUID, record: ExecutionRecord, now: datetime
    ) -> ResumeClaim:
        async with self._db.write_tx() as session:
            row = (
                (
                    await session.execute(
                        select(RUNS).where(RUNS.c.run_id == run_id).with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return ResumeClaim(ClaimKind.NOT_RESUMABLE)
            run = run_from(row)
            if run.state is RunState.SUSPENDED and run.expires_at <= now:
                await execute_write(
                    session,
                    update(RUNS)
                    .where(RUNS.c.run_id == run_id)
                    .values(state=RunState.EXPIRED.value, updated_at=self._now()),
                    _NO_ERRORS,
                )
                await clear_checkpoints(session, run_id, self._now())
                return ResumeClaim(ClaimKind.NOT_RESUMABLE, run)
            match run.state:
                case RunState.RUNNING:
                    kind = ClaimKind.NOT_READY if run.ordinal == 1 else ClaimKind.IN_PROGRESS
                    return ResumeClaim(kind, run)
                case RunState.BLOCKED:
                    return ResumeClaim(ClaimKind.BLOCKED, run)
                case RunState.COMPLETED:
                    return ResumeClaim(ClaimKind.COMPLETED, run)
                case RunState.FAILED | RunState.EXPIRED:
                    return ResumeClaim(ClaimKind.NOT_RESUMABLE, run)
            await self._insert_execution(session, record)
            made = (
                await session.execute(
                    select(func.count())
                    .select_from(DELEGATIONS)
                    .where(
                        DELEGATIONS.c.parent_execution_id == run.owner_execution_id,
                        DELEGATIONS.c.child_execution_id.is_not(None),  # a refusal has no child
                    )
                )
            ).scalar_one()
            fencing = run.fencing + 1
            await execute_write(
                session,
                update(RUNS)
                .where(RUNS.c.run_id == run_id, RUNS.c.state == RunState.SUSPENDED.value)
                .values(
                    state=RunState.RUNNING.value,
                    owner_execution_id=record.execution_id,
                    resumed_from=run.owner_execution_id,
                    fencing=fencing,
                    ordinal=fencing,
                    delegations_used=run.delegations_used + int(made),
                    updated_at=self._now(),
                ),
                _NO_ERRORS,
            )
            await execute_write(
                session,
                insert(RUN_EXECUTIONS).values(
                    execution_id=record.execution_id,
                    run_id=run_id,
                    ordinal=fencing,
                    fencing=fencing,
                ),
                _NO_ERRORS,
            )
            claimed = (
                (await session.execute(select(RUNS).where(RUNS.c.run_id == run_id)))
                .mappings()
                .one()
            )
        return ResumeClaim(ClaimKind.CLAIMED, run_from(claimed))

    async def load_checkpoints(self, run_id: UUID) -> RunCheckpoints:
        async with self._db.read_tx() as session:
            rows = (
                await session.execute(
                    select(CHECKPOINTS.c.step_id, CHECKPOINTS.c.payload).where(
                        CHECKPOINTS.c.run_id == run_id, CHECKPOINTS.c.payload.is_not(None)
                    )
                )
            ).all()
        stored = {step: freeze_json_object(payload) for step, payload in rows}
        run_input = stored.pop(INPUT_CHECKPOINT, None)
        return RunCheckpoints(run_input, stored)

    async def reservations(self, run_id: UUID) -> dict[tuple[str, int], int]:
        async with self._db.read_tx() as session:
            rows = (
                await session.execute(
                    select(
                        RESERVATIONS.c.execution_id,
                        RESERVATIONS.c.attempt_number,
                        RESERVATIONS.c.micros,
                    ).where(RESERVATIONS.c.run_id == run_id)
                )
            ).all()
        return {(str(execution), int(number)): int(micros) for execution, number, micros in rows}

    async def roots(self, run_id: UUID) -> tuple[UUID, ...]:
        async with self._db.read_tx() as session:
            rows = (
                await session.execute(
                    select(RUN_EXECUTIONS.c.execution_id)
                    .where(RUN_EXECUTIONS.c.run_id == run_id)
                    .order_by(RUN_EXECUTIONS.c.ordinal)
                )
            ).scalars()
            return tuple(rows)

    async def block_run(self, run_id: UUID) -> bool:
        async with self._db.write_tx() as session:
            changed = (
                await session.execute(
                    update(RUNS)
                    .where(RUNS.c.run_id == run_id, RUNS.c.state == RunState.SUSPENDED.value)
                    .values(state=RunState.BLOCKED.value, updated_at=self._now())
                    .returning(RUNS.c.run_id)
                )
            ).first()
            if changed is not None:
                await clear_checkpoints(session, run_id, self._now())
        return changed is not None

    async def expire_runs(self) -> int:
        async with self._db.write_tx() as session:
            expired = (
                (
                    await session.execute(
                        update(RUNS)
                        .where(
                            RUNS.c.state == RunState.SUSPENDED.value,
                            RUNS.c.expires_at <= self._now(),
                        )
                        .values(state=RunState.EXPIRED.value, updated_at=self._now())
                        .returning(RUNS.c.run_id)
                    )
                )
                .scalars()
                .all()
            )
            for run_id in expired:
                await clear_checkpoints(session, run_id, self._now())
        return len(expired)
