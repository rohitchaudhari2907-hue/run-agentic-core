"""Reusable ExecutionHistoryRepository contract suite.

Subclass :class:`ExecutionHistoryContract` and provide a ``history`` fixture returning a fresh,
empty repository. The PostgreSQL adapter (M3 phase 5) must pass this exact suite. Runs against
whichever adapter the subclass supplies; the subclass name states which one.
"""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from support.executions import T0, S, completed, failed, make_record

from run_agentic.application.ports import ExecutionHistoryRepository
from run_agentic.domain.errors import ExecutionIdConflictError
from run_agentic.domain.executions import ExecutionQuery


class ExecutionHistoryContract:
    @pytest.fixture
    def history(self) -> ExecutionHistoryRepository:
        raise NotImplementedError

    async def test_started_record_round_trips(self, history: ExecutionHistoryRepository) -> None:
        record = make_record()
        await history.record_started(record)
        assert await history.get(record.execution_id) == record

    async def test_unknown_id_returns_none(self, history: ExecutionHistoryRepository) -> None:
        assert await history.get(uuid4()) is None

    async def test_duplicate_execution_id_is_rejected(
        self, history: ExecutionHistoryRepository
    ) -> None:
        record = make_record()
        await history.record_started(record)
        with pytest.raises(ExecutionIdConflictError):
            await history.record_started(record)

    async def test_finish_applies_the_outcome_once(
        self, history: ExecutionHistoryRepository
    ) -> None:
        record = make_record()
        await history.record_started(record)
        assert await history.record_finished(record.execution_id, completed()) is True
        stored = await history.get(record.execution_id)
        assert stored is not None
        assert stored.status is S.COMPLETED
        assert stored.usage is not None
        assert stored.usage.output_tokens == 2

    async def test_terminal_state_is_immutable(self, history: ExecutionHistoryRepository) -> None:
        record = make_record()
        await history.record_started(record)
        await history.record_finished(record.execution_id, completed())
        assert await history.record_finished(record.execution_id, failed()) is False
        stored = await history.get(record.execution_id)
        assert stored is not None
        assert stored.status is S.COMPLETED

    async def test_finishing_an_unknown_record_returns_false(
        self, history: ExecutionHistoryRepository
    ) -> None:
        assert await history.record_finished(uuid4(), completed()) is False

    async def test_concurrent_finalisation_has_exactly_one_winner(
        self, history: ExecutionHistoryRepository
    ) -> None:
        record = make_record()
        await history.record_started(record)
        results = await asyncio.gather(
            *(history.record_finished(record.execution_id, completed()) for _ in range(20))
        )
        assert results.count(True) == 1

    async def test_list_is_newest_first_with_id_tie_break(
        self, history: ExecutionHistoryRepository
    ) -> None:
        older = make_record(started_at=T0)
        newer = make_record(started_at=T0 + timedelta(seconds=5))
        tie_a = make_record(started_at=T0 + timedelta(seconds=9))
        tie_b = make_record(started_at=T0 + timedelta(seconds=9))
        for record in (older, tie_a, newer, tie_b):
            await history.record_started(record)
        page = await history.list(ExecutionQuery())
        tied = sorted([tie_a, tie_b], key=lambda r: r.execution_id, reverse=True)
        assert [r.execution_id for r in page.items] == [
            tied[0].execution_id,
            tied[1].execution_id,
            newer.execution_id,
            older.execution_id,
        ]
        assert page.total == 4

    async def test_filters_combine(self, history: ExecutionHistoryRepository) -> None:
        agent = uuid4()
        keep = make_record(agent_id=agent, version_number=2)
        await history.record_started(keep)
        await history.record_finished(keep.execution_id, completed())
        await history.record_started(make_record(agent_id=agent, version_number=1))
        await history.record_started(make_record())
        by_agent = await history.list(ExecutionQuery(agent_id=agent))
        assert by_agent.total == 2
        by_version = await history.list(ExecutionQuery(agent_id=agent, version=2))
        assert [r.execution_id for r in by_version.items] == [keep.execution_id]
        by_status = await history.list(ExecutionQuery(status=S.COMPLETED))
        assert by_status.total == 1

    async def test_pagination_and_empty_page_report_the_true_total(
        self, history: ExecutionHistoryRepository
    ) -> None:
        for i in range(5):
            await history.record_started(make_record(started_at=T0 + timedelta(seconds=i)))
        first = await history.list(ExecutionQuery(limit=2))
        second = await history.list(ExecutionQuery(limit=2, offset=2))
        beyond = await history.list(ExecutionQuery(limit=2, offset=50))
        assert (len(first.items), len(second.items)) == (2, 2)
        assert not {r.execution_id for r in first.items} & {r.execution_id for r in second.items}
        assert beyond.items == ()
        assert beyond.total == 5  # an empty page still reports the real total

    async def test_stale_reconciliation_marks_interrupted_and_is_repeatable(
        self, history: ExecutionHistoryRepository
    ) -> None:
        stale = make_record(started_at=T0 - timedelta(hours=1), deadline_seconds=30)
        fresh = make_record(started_at=T0 + timedelta(days=3650), deadline_seconds=30)
        done = make_record(started_at=T0 - timedelta(hours=1))
        for record in (stale, fresh, done):
            await history.record_started(record)
        await history.record_finished(done.execution_id, completed(T0 - timedelta(minutes=59)))
        grace = timedelta(seconds=60)
        assert await history.count_stale(grace) == 1
        assert await history.reconcile_stale(grace) == 1
        assert await history.reconcile_stale(grace) == 0  # repeatable, nothing left to do
        marked = await history.get(stale.execution_id)
        assert marked is not None
        assert marked.status is S.INTERRUPTED
        assert marked.error_code == "EXECUTION_INTERRUPTED"
        assert marked.usage is None
        untouched = await history.get(fresh.execution_id)
        assert untouched is not None
        assert untouched.status is S.RUNNING

    async def test_a_late_finish_cannot_overwrite_an_interrupted_record(
        self, history: ExecutionHistoryRepository
    ) -> None:
        stale = make_record(started_at=T0 - timedelta(hours=1))
        await history.record_started(stale)
        await history.reconcile_stale(timedelta(seconds=1))
        assert await history.record_finished(stale.execution_id, completed()) is False
