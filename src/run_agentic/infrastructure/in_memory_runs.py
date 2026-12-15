"""In-memory :class:`RunRepository` behaviour for :class:`InMemoryExecutionHistory`.

A mixin: the writes that matter are atomic with history, and in memory every method runs without
awaiting, so each is atomic with respect to the event loop. Data is lost when the process stops.
"""

from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from run_agentic.domain.delegation import DelegationRecord
from run_agentic.domain.executions import ExecutionRecord, StepCheckpoint
from run_agentic.domain.json_types import JsonObject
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


@dataclass(slots=True)
class _Request:
    fingerprint: str
    execution_id: UUID
    expires_at: datetime


class InMemoryRuns:
    """Requires ``_records``, ``_delegations``, ``_clock`` and ``_make_room`` of the history."""

    _records: dict[UUID, ExecutionRecord]
    _delegations: dict[UUID, dict[int, DelegationRecord]]
    _clock: "object"

    def _init_runs(self) -> None:
        self._runs: dict[UUID, RunRecord] = {}
        self._run_of_exec: dict[UUID, UUID] = {}
        self._payloads: dict[UUID, dict[str, JsonObject | None]] = {}
        self._requests: dict[tuple[UUID, str], _Request] = {}
        self._reserved: dict[UUID, dict[tuple[str, int], int]] = {}

    # --- start ------------------------------------------------------------------------------

    async def start_root(
        self,
        record: ExecutionRecord,
        *,
        run: NewRun | None = None,
        request: RequestClaim | None = None,
    ) -> RootStart:
        now = self._clock()  # type: ignore[operator]
        key = None if request is None else (record.agent_id, request.key_hash)
        if request is not None and key is not None:
            held = self._requests.get(key)
            if held is not None:
                original = self._records.get(held.execution_id)
                running = original is not None and original.is_running
                if running or held.expires_at > now:
                    if held.fingerprint != request.fingerprint:
                        return RootStart(RootStartKind.CONFLICT)
                    if original is not None:
                        return RootStart(
                            RootStartKind.DUPLICATE,
                            held.execution_id,
                            original.status,
                            self._runs.get(
                                self._run_of_exec.get(held.execution_id, record.execution_id)
                            ),
                        )
        await self.record_started(record)  # type: ignore[attr-defined]
        if request is not None and key is not None:
            self._requests[key] = _Request(
                request.fingerprint, record.execution_id, request.expires_at
            )
        if run is not None:
            created = RunRecord(
                run_id=record.execution_id,
                agent_id=record.agent_id,
                version_id=record.version_id,
                state=RunState.RUNNING,
                owner_execution_id=record.execution_id,
                fencing=1,
                created_at=record.started_at,
                expires_at=run.expires_at,
                max_depth=run.max_depth,
                max_delegations=run.max_delegations,
                max_parallel=run.max_parallel,
                budget_micros=run.budget_micros,
            )
            self._runs[created.run_id] = created
            self._run_of_exec[record.execution_id] = created.run_id
            self._payloads[created.run_id] = {INPUT_CHECKPOINT: run.input_payload}
        return RootStart(RootStartKind.NEW, record.execution_id, record.status)

    async def get_run(self, run_id: UUID) -> RunRecord | None:
        return self._runs.get(run_id)

    async def run_of(self, execution_id: UUID) -> RunRecord | None:
        run_id = self._run_of_exec.get(execution_id)
        return None if run_id is None else self._runs.get(run_id)

    # --- resume -----------------------------------------------------------------------------

    async def claim_resume(
        self, run_id: UUID, record: ExecutionRecord, now: datetime
    ) -> ResumeClaim:
        run = self._runs.get(run_id)
        if run is None:
            return ResumeClaim(ClaimKind.NOT_RESUMABLE)
        if run.state is RunState.SUSPENDED and run.expires_at <= now:
            self._set_state(run, RunState.EXPIRED)
            return ResumeClaim(ClaimKind.NOT_RESUMABLE, self._runs[run_id])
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
        await self.record_started(record)  # type: ignore[attr-defined]
        # Only children count against the allowance, as in a live run: a refusal has no child.
        made = self._delegations.get(run.owner_execution_id, {}).values()
        used = run.delegations_used + sum(1 for d in made if d.child_execution_id is not None)
        claimed = replace(
            run,
            state=RunState.RUNNING,
            fencing=run.fencing + 1,
            owner_execution_id=record.execution_id,
            resumed_from=run.owner_execution_id,
            ordinal=run.ordinal + 1,
            delegations_used=used,
        )
        self._runs[run_id] = claimed
        self._run_of_exec[record.execution_id] = run_id
        return ResumeClaim(ClaimKind.CLAIMED, claimed)

    async def load_checkpoints(self, run_id: UUID) -> RunCheckpoints:
        stored = self._payloads.get(run_id, {})
        outputs = {k: v for k, v in stored.items() if k != INPUT_CHECKPOINT and v is not None}
        return RunCheckpoints(stored.get(INPUT_CHECKPOINT), outputs)

    async def reservations(self, run_id: UUID) -> dict[tuple[str, int], int]:
        return dict(self._reserved.get(run_id, {}))

    async def expire_runs(self) -> int:
        now = self._clock()  # type: ignore[operator]
        changed = 0
        for run in tuple(self._runs.values()):
            if run.expires_at <= now and run.state in (RunState.SUSPENDED, RunState.BLOCKED):
                self._set_state(run, RunState.EXPIRED)
                changed += 1
        return changed

    async def roots(self, run_id: UUID) -> tuple[UUID, ...]:
        return tuple(e for e, r in self._run_of_exec.items() if r == run_id)

    async def block_run(self, run_id: UUID) -> bool:
        run = self._runs.get(run_id)
        if run is None or run.state is not RunState.SUSPENDED:
            return False
        self._set_state(run, RunState.BLOCKED)
        return True

    # --- hooks used by the history writes ---------------------------------------------------

    def _set_state(self, run: RunRecord, state: RunState) -> None:
        self._runs[run.run_id] = replace(run, state=state)
        if state in CLEARED_STATES:
            payloads = self._payloads.get(run.run_id, {})
            for name in payloads:
                payloads[name] = None

    def _owns(self, execution_id: UUID) -> RunRecord | None:
        """The run whose *current owner* this execution is, while that run is running."""
        run = self._runs.get(self._run_of_exec.get(execution_id, execution_id))
        if (
            run is None
            or run.owner_execution_id != execution_id
            or run.state is not RunState.RUNNING
        ):
            return None
        return run

    def _may_write(self, parent_execution_id: UUID) -> bool:
        """A root execution of a run may start work only while it is the run's current owner."""
        run_id = self._run_of_exec.get(parent_execution_id)
        if run_id is None:
            return True
        return self._owns(parent_execution_id) is not None

    def _fenced(self, checkpoint: StepCheckpoint, execution_id: UUID) -> bool:
        run = self._runs.get(checkpoint.run_id)
        return (
            run is not None
            and run.state is RunState.RUNNING
            and run.fencing == checkpoint.fencing
            and self._run_of_exec.get(run.owner_execution_id) == run.run_id
            and self._records.get(execution_id) is not None
        )

    def _store_checkpoint(self, checkpoint: StepCheckpoint) -> None:
        self._payloads.setdefault(checkpoint.run_id, {})[checkpoint.step_id] = checkpoint.payload

    def _reserve(self, execution_id: UUID, number: int, reservation: AttemptReservation) -> bool:
        run = self._runs.get(reservation.run_id)
        if run is None or run.state is not RunState.RUNNING:
            return False
        held = self._reserved.setdefault(reservation.run_id, {})
        key = (str(execution_id), number)
        total = sum(v for k, v in held.items() if k != key) + reservation.micros
        if run.budget_micros is not None and total > run.budget_micros:
            return False
        held[key] = reservation.micros
        return True

    def _settle_reservations(self, execution_id: UUID, attempts: tuple[AttemptRecord, ...]) -> None:
        for held in self._reserved.values():
            for attempt in attempts:
                key = (str(execution_id), attempt.number)
                if key not in held:
                    continue
                if not attempt.dispatched:
                    held[key] = 0
                elif attempt.estimated_cost_micros is not None:
                    held[key] = attempt.estimated_cost_micros

    def _settle_run(self, execution_id: UUID) -> None:
        run = self._owns(execution_id)
        if run is None:
            return
        record = self._records[execution_id]
        siblings = self._delegations.get(execution_id, {})
        delegations = tuple(siblings[s] for s in sorted(siblings))
        payloads = self._payloads.get(run.run_id, {})
        retained = {k for k, v in payloads.items() if v is not None and k != INPUT_CHECKPOINT}
        self._set_state(run, settle_state(record.status, delegations, retained))

    def _settle_ended_runs(self) -> None:
        for run in tuple(self._runs.values()):
            owner = self._records.get(run.owner_execution_id)
            if run.state is RunState.RUNNING and owner is not None and not owner.is_running:
                self._settle_run(run.owner_execution_id)
