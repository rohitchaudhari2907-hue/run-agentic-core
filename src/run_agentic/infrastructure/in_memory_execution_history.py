"""Bounded in-memory :class:`ExecutionHistoryRepository` adapter.

**Data is lost when the process stops and is not shared between processes.** It exists for tests,
demonstrations and memory mode; PostgreSQL (M3, later phases) provides the durable adapter that
passes the same contract suite (``tests/contract/execution_history_contract.py``).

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
from run_agentic.domain.errors import ExecutionHistoryCapacityError, ExecutionIdConflictError
from run_agentic.domain.executions import (
    ExecutionOutcome,
    ExecutionQuery,
    ExecutionRecord,
    ExecutionRecordStatus,
    page_of,
)
from run_agentic.domain.llm import AttemptOutcome, AttemptRecord, ModelRef, close_unresolved

DEFAULT_CAPACITY = 1000
DEFAULT_PRESSURE_GRACE = timedelta(seconds=300)


class InMemoryExecutionHistory:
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
        self._evicted = 0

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
        self._records[execution_id] = record.finish(outcome)  # keeps the record's position
        stored = self._attempts.setdefault(execution_id, {})
        for attempt in outcome.attempts:  # only the compare-and-swap winner reaches this point
            stored[attempt.number] = attempt
        for number, attempt in close_unresolved_items(stored):
            stored[number] = attempt  # an announced attempt the caller did not resolve
        if not stored:
            del self._attempts[execution_id]
        return True

    async def record_attempt_started(
        self, execution_id: UUID, number: int, model: ModelRef, started_at: datetime
    ) -> bool:
        record = self._records.get(execution_id)
        if record is None or not record.is_running:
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
            stored = self._attempts.get(execution_id, {})
            attempts = tuple(stored[n] for n in sorted(stored))
            record, resolved = self._records[execution_id].interrupted(now, attempts)
            self._records[execution_id] = record
            if resolved:
                self._attempts[execution_id] = {a.number: a for a in resolved}
        return len(stale)

    async def count_stale(self, grace: timedelta) -> int:
        return len(self._stale_ids(grace))

    async def reconcile_stale(self, grace: timedelta) -> int:
        return self._reconcile(grace)


def close_unresolved_items(
    stored: dict[int, AttemptRecord],
) -> list[tuple[int, AttemptRecord]]:
    """Attempts still ``in_flight`` once an execution is finalised, resolved as unknown."""
    pending = tuple(a for a in stored.values() if a.outcome is AttemptOutcome.IN_FLIGHT)
    return [(a.number, a) for a in close_unresolved(pending, "ATTEMPT_UNRESOLVED")]
