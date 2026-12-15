"""Bounded in-memory :class:`ExecutionHistoryRepository`, :class:`ToolInvocationRepository` and
:class:`DelegationRepository`.

Tool invocation records live with their execution: they are refused once it has stopped running,
closed as ``outcome_unknown`` when it is finalised or reconciled, and evicted with it.

**Data is lost when the process stops and is not shared between processes.** It exists for tests,
demonstrations and memory mode; PostgreSQL (M3, later phases) provides the durable adapter that
passes the same contract suite (``tests/contract/execution_history_contract.py``).

Delegations (M6) live with their **parent** execution. A child record and its parent link are
stored in one step, and the step that finishes a child also resolves its delegation. A child is an
ordinary record for capacity purposes, so either side can be evicted once it is terminal.

Capacity policy
---------------
The history holds at most ``capacity`` records.

* **Terminal records are evictable, oldest first.** When a new execution starts and the history
  is full, the oldest terminal record is dropped to make room.
* **RUNNING records are never evicted.** An active execution must always be able to write its
  terminal state; evicting it would silently lose the outcome.
* **If every slot is RUNNING**, the adapter first runs stale-run reconciliation (records past
  deadline plus grace are marked INTERRUPTED and become evictable). If that frees nothing,
  ``record_started`` raises :class:`ExecutionHistoryCapacityError` (HTTP 503) and the execution does
  **not** start (fail closed): at most ``capacity`` executions can run concurrently in memory mode.

Concurrency: every method runs without awaiting, so each is atomic with respect to the event loop
and reads are consistent snapshots; no lock is required.
"""

from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID

from run_agentic.domain.agent_registry import Page, utc_now
from run_agentic.domain.delegation import (
    ERROR_NOT_STARTED,
    DelegationRecord,
    DelegationState,
    delegation_outcome,
    links_consistent,
)
from run_agentic.domain.errors import (
    ExecutionHistoryCapacityError,
    ExecutionIdConflictError,
    ToolInvocationConflictError,
)
from run_agentic.domain.executions import (
    ExecutionOutcome,
    ExecutionQuery,
    ExecutionRecord,
    ExecutionRecordStatus,
    page_of,
)
from run_agentic.domain.llm import AttemptOutcome, AttemptRecord, ModelRef, close_unresolved
from run_agentic.domain.runs import AttemptReservation
from run_agentic.domain.tools import (
    InvocationOutcome,
    ToolInvocationRecord,
    close_unresolved_call,
)
from run_agentic.infrastructure.in_memory_runs import InMemoryRuns

DEFAULT_CAPACITY = 1000
DEFAULT_PRESSURE_GRACE = timedelta(seconds=300)


class InMemoryExecutionHistory(InMemoryRuns):
    def __init__(
        self,
        *,
        capacity: int = DEFAULT_CAPACITY,
        pressure_grace: timedelta = DEFAULT_PRESSURE_GRACE,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        if capacity < 1:
            msg = "capacity must be at least 1."
            raise ValueError(msg)
        self._capacity = capacity
        self._pressure_grace = pressure_grace
        self._clock = clock
        self._records: OrderedDict[UUID, ExecutionRecord] = OrderedDict()
        self._attempts: dict[UUID, dict[int, AttemptRecord]] = {}
        self._tool_calls: dict[UUID, dict[int, ToolInvocationRecord]] = {}
        self._delegations: dict[UUID, dict[int, DelegationRecord]] = {}  # by parent
        self._evicted = 0
        self._init_runs()

    # --- introspection (tests, diagnostics) -------------------------------------------------

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def size(self) -> int:
        return len(self._records)

    @property
    def evicted_count(self) -> int:
        """Terminal records dropped to make room since the process started."""
        return self._evicted

    def running_count(self) -> int:
        return sum(1 for r in self._records.values() if r.is_running)

    # --- capacity ---------------------------------------------------------------------------

    def _evict_oldest_terminal(self) -> bool:
        for execution_id, record in self._records.items():
            if not record.is_running:
                del self._records[execution_id]
                self._attempts.pop(execution_id, None)
                self._tool_calls.pop(execution_id, None)
                self._delegations.pop(execution_id, None)
                self._evicted += 1
                return True
        return False

    def _make_room(self) -> None:
        if len(self._records) < self._capacity:
            return
        if self._evict_oldest_terminal():
            return
        # Every slot is RUNNING. Stale ones (crashed or never finalised) cannot be live any more.
        if self._reconcile(self._pressure_grace) and self._evict_oldest_terminal():
            return
        raise ExecutionHistoryCapacityError

    # --- writes -----------------------------------------------------------------------------

    async def record_started(self, record: ExecutionRecord) -> None:
        if record.status is not ExecutionRecordStatus.RUNNING:
            msg = "record_started requires a RUNNING record."
            raise ValueError(msg)
        if record.execution_id in self._records:
            raise ExecutionIdConflictError
        self._make_room()
        self._records[record.execution_id] = record

    async def record_finished(self, execution_id: UUID, outcome: ExecutionOutcome) -> bool:
        record = self._records.get(execution_id)
        if record is None or not record.is_running:
            return False
        if outcome.checkpoint is not None and not self._fenced(outcome.checkpoint, execution_id):
            return False  # a stale owner writes nothing: the child stays running
        self._records[execution_id] = record.finish(outcome)  # keeps the record's position
        if outcome.checkpoint is not None:
            self._store_checkpoint(outcome.checkpoint)  # the same step as the terminal state
        self._settle_reservations(execution_id, outcome.attempts)
        stored = self._attempts.setdefault(execution_id, {})
        for attempt in outcome.attempts:  # only the compare-and-swap winner reaches this point
            stored[attempt.number] = attempt
        for number, attempt in close_unresolved_items(stored):
            stored[number] = attempt  # an announced attempt the caller did not resolve
        if not stored:
            del self._attempts[execution_id]
        self._close_tool_calls(execution_id)
        self._resolve_delegation(execution_id)
        self._settle_run(execution_id)
        return True

    # --- delegations (M6) -------------------------------------------------------------------

    def _parent_running(self, parent_execution_id: UUID) -> bool:
        parent = self._records.get(parent_execution_id)
        return parent is not None and parent.is_running

    def _undone(
        self, delegation: DelegationRecord, siblings: dict[int, DelegationRecord]
    ) -> DelegationRecord | None:
        """The forward delegation a compensation undoes: a sibling, or one of an earlier owner."""
        if delegation.compensates is None:
            return None
        if delegation.compensates_execution_id is None:
            return siblings.get(delegation.compensates)
        return self._delegations.get(delegation.compensates_execution_id, {}).get(
            delegation.compensates
        )

    def _free_slot(self, delegation: DelegationRecord) -> dict[int, DelegationRecord]:
        siblings = self._delegations.setdefault(delegation.parent_execution_id, {})
        if delegation.sequence in siblings:
            raise ExecutionIdConflictError
        if not links_consistent(
            delegation,
            siblings.get(delegation.retry_of) if delegation.retry_of is not None else None,
            self._undone(delegation, siblings),
        ):
            msg = "A retry or compensation must name an earlier delegation of this parent."
            raise ValueError(msg)
        return siblings

    async def create_child(self, child: ExecutionRecord, delegation: DelegationRecord) -> bool:
        link = child.parent
        if (
            child.status is not ExecutionRecordStatus.RUNNING
            or link is None
            or delegation.child_execution_id != child.execution_id
            or (link.execution_id, link.sequence)
            != (delegation.parent_execution_id, delegation.sequence)
            or delegation.state is not DelegationState.CREATED
        ):
            msg = "A child needs a RUNNING record that matches its new delegation."
            raise ValueError(msg)
        if not self._parent_running(delegation.parent_execution_id) or not self._may_write(
            delegation.parent_execution_id
        ):
            return False
        if child.execution_id in self._records:
            raise ExecutionIdConflictError
        self._make_room()  # may raise: then neither the record nor the link exists
        self._free_slot(delegation)[delegation.sequence] = delegation
        self._records[child.execution_id] = child
        return True

    async def mark_delegation_started(self, child_execution_id: UUID, started_at: datetime) -> bool:
        found = self._delegation_of(child_execution_id)
        if found is None:
            return False
        record, siblings, delegation = found
        if not record.is_running or delegation.state is not DelegationState.CREATED:
            return False
        siblings[delegation.sequence] = delegation.started(started_at)
        return True

    async def record_refusal(self, delegation: DelegationRecord) -> bool:
        if delegation.child_execution_id is not None or delegation.dispatched:
            msg = "A refusal has no child."
            raise ValueError(msg)
        if not self._parent_running(delegation.parent_execution_id) or not self._may_write(
            delegation.parent_execution_id
        ):
            return False
        self._free_slot(delegation)[delegation.sequence] = delegation
        return True

    async def list_delegations(self, parent_execution_id: UUID) -> tuple[DelegationRecord, ...]:
        siblings = self._delegations.get(parent_execution_id, {})
        return tuple(siblings[sequence] for sequence in sorted(siblings))

    def _delegation_of(
        self, child_execution_id: UUID
    ) -> tuple[ExecutionRecord, dict[int, DelegationRecord], DelegationRecord] | None:
        record = self._records.get(child_execution_id)
        if record is None or record.parent is None:
            return None
        siblings = self._delegations.get(record.parent.execution_id, {})
        delegation = siblings.get(record.parent.sequence)
        return None if delegation is None else (record, siblings, delegation)

    def _resolve_delegation(self, child_execution_id: UUID) -> None:
        found = self._delegation_of(child_execution_id)
        if found is None:
            return
        record, siblings, delegation = found
        if delegation.state is DelegationState.RESOLVED:
            return
        outcome = delegation_outcome(
            record.status,
            started=delegation.dispatched,
            attempts=tuple(self._attempts.get(child_execution_id, {}).values()),
            tool_calls=tuple(self._tool_calls.get(child_execution_id, {}).values()),
        )
        siblings[delegation.sequence] = delegation.resolved(
            outcome, record.error_code, self._clock()
        )

    # --- tool invocations -------------------------------------------------------------------

    def _running(self, execution_id: str) -> UUID | None:
        key = _as_uuid(execution_id)
        record = None if key is None else self._records.get(key)
        return key if record is not None and record.is_running else None

    async def record_call_started(self, record: ToolInvocationRecord) -> bool:
        record.ensure_announcement()
        key = self._running(record.execution_id)
        if key is None:
            return False
        calls = self._tool_calls.setdefault(key, {})
        if record.sequence in calls:
            raise ToolInvocationConflictError
        calls[record.sequence] = record
        return True

    async def record_call_resolved(self, record: ToolInvocationRecord) -> None:
        if record.in_flight:
            msg = "A resolution has an outcome."
            raise ValueError(msg)
        key = _as_uuid(record.execution_id)
        calls = {} if key is None else self._tool_calls.get(key, {})
        current = calls.get(record.sequence)
        if current is None or not current.in_flight:
            raise ToolInvocationConflictError
        calls[record.sequence] = record

    async def record_call_denied(self, record: ToolInvocationRecord) -> bool:
        if record.outcome is not InvocationOutcome.NOT_DISPATCHED:
            msg = "A denial is not_dispatched."
            raise ValueError(msg)
        key = _as_uuid(record.execution_id)
        current = None if key is None else self._tool_calls.get(key, {}).get(record.sequence)
        if current is not None and not current.in_flight:
            raise ToolInvocationConflictError
        running = self._running(record.execution_id)
        if running is None:
            return False
        self._tool_calls.setdefault(running, {})[record.sequence] = record
        return True

    async def list_calls(self, execution_id: str) -> tuple[ToolInvocationRecord, ...]:
        key = _as_uuid(execution_id)
        calls = {} if key is None else self._tool_calls.get(key, {})
        return tuple(calls[sequence] for sequence in sorted(calls))

    def _close_tool_calls(self, execution_id: UUID) -> None:
        calls = self._tool_calls.get(execution_id, {})
        now = self._clock()
        for sequence, call in calls.items():
            if call.in_flight:
                calls[sequence] = close_unresolved_call(call, now)

    async def record_attempt_started(
        self,
        execution_id: UUID,
        number: int,
        model: ModelRef,
        started_at: datetime,
        *,
        reservation: AttemptReservation | None = None,
    ) -> bool:
        record = self._records.get(execution_id)
        if record is None or not record.is_running:
            return False
        if reservation is not None and not self._reserve(execution_id, number, reservation):
            return False
        stored = self._attempts.setdefault(execution_id, {})
        stored.setdefault(
            number,
            AttemptRecord(
                number=number,
                model=model,
                dispatched=True,  # sent or possibly sent: never "not dispatched" by default
                outcome=AttemptOutcome.IN_FLIGHT,
                started_at=started_at,
                duration_ms=None,
            ),
        )
        return True

    async def get_attempts(self, execution_id: UUID) -> tuple[AttemptRecord, ...]:
        stored = self._attempts.get(execution_id, {})
        return tuple(stored[number] for number in sorted(stored))

    # --- reads ------------------------------------------------------------------------------

    async def get(self, execution_id: UUID) -> ExecutionRecord | None:
        return self._records.get(execution_id)

    async def list(self, query: ExecutionQuery) -> Page[ExecutionRecord]:
        return page_of(list(self._records.values()), query)

    # --- reconciliation ---------------------------------------------------------------------

    def _stale_ids(self, grace: timedelta) -> tuple[UUID, ...]:
        now = self._clock()
        return tuple(i for i, r in self._records.items() if r.is_stale(now, grace))

    def _reconcile(self, grace: timedelta) -> int:
        now = self._clock()
        stale = self._stale_ids(grace)
        for execution_id in stale:
            found = self._delegation_of(execution_id)
            if found is not None and not found[2].dispatched:  # the delegate never ran
                self._records[execution_id] = found[0].finish(
                    ExecutionOutcome(
                        status=ExecutionRecordStatus.FAILED,
                        completed_at=now,
                        error_code=ERROR_NOT_STARTED,
                    )
                )
            else:
                stored = self._attempts.get(execution_id, {})
                attempts = tuple(stored[n] for n in sorted(stored))
                record, resolved = self._records[execution_id].interrupted(now, attempts)
                self._records[execution_id] = record
                if resolved:
                    self._attempts[execution_id] = {a.number: a for a in resolved}
                self._close_tool_calls(execution_id)
            self._resolve_delegation(execution_id)
        self._settle_ended_runs()
        return len(stale)

    async def count_stale(self, grace: timedelta) -> int:
        return len(self._stale_ids(grace))

    async def reconcile_stale(self, grace: timedelta) -> int:
        return self._reconcile(grace)


def _as_uuid(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None


def close_unresolved_items(
    stored: dict[int, AttemptRecord],
) -> list[tuple[int, AttemptRecord]]:
    """Attempts still ``in_flight`` once an execution is finalised, resolved as unknown."""
    pending = tuple(a for a in stored.values() if a.outcome is AttemptOutcome.IN_FLIGHT)
    return [(a.number, a) for a in close_unresolved(pending, "ATTEMPT_UNRESOLVED")]
