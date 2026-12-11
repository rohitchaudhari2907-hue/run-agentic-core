"""Memory-backed checks only. Nothing here touches PostgreSQL."""

from datetime import timedelta
from uuid import uuid4

import pytest
from execution_history_contract import ExecutionAttemptContract
from support.executions import T0, S, completed, make_record

from run_agentic.application.ports import ExecutionHistoryRepository
from run_agentic.domain.errors import ExecutionHistoryCapacityError
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory


def _clock_at(now):
    return lambda: now


class TestInMemoryExecutionHistory(ExecutionAttemptContract):
    @pytest.fixture
    def history(self) -> ExecutionHistoryRepository:
        # Stale checks in the contract use dates around T0; pin "now" to T0.
        return InMemoryExecutionHistory(clock=_clock_at(T0))


class TestCapacityPolicy:
    def test_capacity_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="capacity"):
            InMemoryExecutionHistory(capacity=0)

    async def test_oldest_terminal_record_is_evicted_first(self) -> None:
        history = InMemoryExecutionHistory(capacity=2, clock=_clock_at(T0))
        first, second, third = make_record(), make_record(), make_record()
        for record in (first, second):
            await history.record_started(record)
            await history.record_finished(record.execution_id, completed())
        await history.record_started(third)
        assert await history.get(first.execution_id) is None
        assert await history.get(second.execution_id) is not None
        assert history.size == 2
        assert history.evicted_count == 1

    async def test_running_records_are_never_evicted(self) -> None:
        history = InMemoryExecutionHistory(capacity=2, clock=_clock_at(T0))
        active, finished = make_record(), make_record()
        await history.record_started(active)
        await history.record_started(finished)
        await history.record_finished(finished.execution_id, completed())
        await history.record_started(make_record())
        assert await history.get(active.execution_id) is not None
        assert await history.get(finished.execution_id) is None
        assert history.running_count() == 2

    async def test_when_every_slot_is_running_the_start_is_refused(self) -> None:
        history = InMemoryExecutionHistory(capacity=2, clock=_clock_at(T0))
        a, b = make_record(), make_record()
        await history.record_started(a)
        await history.record_started(b)
        with pytest.raises(ExecutionHistoryCapacityError):
            await history.record_started(make_record())
        # Nothing was lost and the active executions can still finish.
        assert history.size == 2
        assert await history.record_finished(a.execution_id, completed()) is True
        await history.record_started(make_record())  # a is terminal now, so there is room

    async def test_stale_running_records_are_reconciled_under_pressure(self) -> None:
        history = InMemoryExecutionHistory(
            capacity=1, pressure_grace=timedelta(seconds=10), clock=_clock_at(T0)
        )
        crashed = make_record(started_at=T0 - timedelta(hours=1), deadline_seconds=30)
        await history.record_started(crashed)
        newcomer = make_record()
        await history.record_started(newcomer)  # crashed is interrupted, then evicted
        assert await history.get(crashed.execution_id) is None
        assert await history.get(newcomer.execution_id) is not None
        assert history.evicted_count == 1

    async def test_live_running_records_are_not_reconciled_under_pressure(self) -> None:
        history = InMemoryExecutionHistory(capacity=1, clock=_clock_at(T0))
        live = make_record(started_at=T0, deadline_seconds=30)
        await history.record_started(live)
        with pytest.raises(ExecutionHistoryCapacityError):
            await history.record_started(make_record())
        stored = await history.get(live.execution_id)
        assert stored is not None
        assert stored.status is S.RUNNING

    async def test_record_started_requires_a_running_record(self) -> None:
        history = InMemoryExecutionHistory(clock=_clock_at(T0))
        record = make_record().finish(completed())
        with pytest.raises(ValueError, match="RUNNING"):
            await history.record_started(record)

    async def test_finishing_keeps_the_record_in_place(self) -> None:
        history = InMemoryExecutionHistory(capacity=2, clock=_clock_at(T0))
        first, second = make_record(), make_record()
        await history.record_started(first)
        await history.record_started(second)
        await history.record_finished(first.execution_id, completed())
        await history.record_finished(second.execution_id, completed())
        await history.record_started(make_record())
        assert await history.get(first.execution_id) is None  # oldest by insertion goes first
        assert await history.get(second.execution_id) is not None
        assert uuid4() != first.execution_id
