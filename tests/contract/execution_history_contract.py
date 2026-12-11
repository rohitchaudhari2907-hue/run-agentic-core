"""Reusable ExecutionHistoryRepository contract suite.

Subclass :class:`ExecutionHistoryContract` and provide a ``history`` fixture returning a fresh,
empty repository. The PostgreSQL adapter (M3 phase 5) must pass this exact suite. Runs against
whichever adapter the subclass supplies; the subclass name states which one.
"""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from support.executions import (
    PRICE_TABLE,
    ROUTE_A,
    ROUTE_B,
    T0,
    A,
    S,
    attempt,
    completed,
    failed,
    llm_outcome,
    make_record,
)

from run_agentic.application.ports import ExecutionHistoryRepository
from run_agentic.domain.errors import ExecutionIdConflictError
from run_agentic.domain.executions import ExecutionQuery
from run_agentic.domain.llm import AttemptOutcome, UsageReport, UsageStatus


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


class ExecutionAttemptContract(ExecutionHistoryContract):
    """M4: durable model attempts. Subclassing this runs the base contract too."""

    @staticmethod
    async def start(history: ExecutionHistoryRepository) -> UUID:
        record = make_record()
        await history.record_started(record)
        return record.execution_id

    async def test_an_announced_attempt_is_durable_and_in_flight_before_any_result(
        self, history: ExecutionHistoryRepository
    ) -> None:
        execution_id = await self.start(history)
        assert await history.record_attempt_started(execution_id, 1, ROUTE_A, T0) is True
        (stored,) = await history.get_attempts(execution_id)
        assert stored.number == 1
        assert stored.model == ROUTE_A
        assert stored.outcome is AttemptOutcome.IN_FLIGHT
        assert stored.dispatched is True  # sent or possibly sent; never "not dispatched" by default
        assert stored.duration_ms is None
        assert not stored.usage.known
        assert stored.estimated_cost_micros is None
        assert stored.started_at == T0
        record = await history.get(execution_id)
        assert record is not None
        assert record.status is S.RUNNING
        assert record.model_run is None  # totals exist only once the execution has ended

    async def test_announcing_is_idempotent(self, history: ExecutionHistoryRepository) -> None:
        execution_id = await self.start(history)
        assert await history.record_attempt_started(execution_id, 1, ROUTE_A, T0)
        assert await history.record_attempt_started(execution_id, 1, ROUTE_A, T0)
        assert len(await history.get_attempts(execution_id)) == 1

    async def test_nothing_can_be_announced_for_an_unknown_or_finished_execution(
        self, history: ExecutionHistoryRepository
    ) -> None:
        assert await history.record_attempt_started(uuid4(), 1, ROUTE_A, T0) is False
        execution_id = await self.start(history)
        await history.record_finished(execution_id, completed())
        assert await history.record_attempt_started(execution_id, 1, ROUTE_A, T0) is False
        assert await history.get_attempts(execution_id) == ()

    async def test_finalisation_resolves_attempts_in_order_with_exact_totals(
        self, history: ExecutionHistoryRepository
    ) -> None:
        execution_id = await self.start(history)
        await history.record_attempt_started(execution_id, 1, ROUTE_A, T0)
        await history.record_attempt_started(execution_id, 2, ROUTE_B, T0 + timedelta(seconds=1))
        first = attempt(1, A.UNAVAILABLE, usage=UsageReport(7, 0), cost=7, model=ROUTE_A)
        second = attempt(
            2,
            A.SUCCEEDED,
            model=ROUTE_B,
            usage=UsageReport(100, 10),
            cost=120,
            response_model="beta-2026",
            started_at=T0 + timedelta(seconds=1),
        )
        assert await history.record_finished(
            execution_id, llm_outcome(S.COMPLETED, [first, second])
        )
        assert await history.get_attempts(execution_id) == (first, second)
        record = await history.get(execution_id)
        assert record is not None
        run = record.model_run
        assert run is not None
        assert (run.model, run.response_model, run.attempt_count) == (ROUTE_B, "beta-2026", 2)
        assert run.fallback_used is True
        assert run.usage == UsageReport(107, 10)  # each attempt counted exactly once
        assert run.usage_status is UsageStatus.REPORTED
        assert (run.estimated_cost_micros, run.price_table_id) == (127, PRICE_TABLE)
        assert record.usage is not None
        assert (record.usage.input_tokens, record.usage.output_tokens) == (107, 10)

    async def test_a_failed_attempt_with_known_usage_is_stored_and_counted_once(
        self, history: ExecutionHistoryRepository
    ) -> None:
        execution_id = await self.start(history)
        refused = attempt(1, A.REFUSED, usage=UsageReport(50, 5), cost=60, error_code="LLM_REFUSED")
        outcome = llm_outcome(S.FAILED, [refused], error_code="LLM_REFUSED")
        assert await history.record_finished(execution_id, outcome)
        record = await history.get(execution_id)
        assert record is not None
        assert record.status is S.FAILED
        assert record.usage is not None
        assert (record.usage.input_tokens, record.usage.output_tokens) == (50, 5)
        assert record.model_run is not None
        assert record.model_run.estimated_cost_micros == 60
        assert await history.get_attempts(execution_id) == (refused,)

    async def test_unknown_usage_stays_unknown_and_measured_zero_stays_zero(
        self, history: ExecutionHistoryRepository
    ) -> None:
        unknown_id, zero_id = await self.start(history), await self.start(history)
        await history.record_finished(
            unknown_id, llm_outcome(S.COMPLETED, [attempt(1, usage=UsageReport())])
        )
        await history.record_finished(
            zero_id, llm_outcome(S.COMPLETED, [attempt(1, usage=UsageReport(0, 0), cost=0)])
        )
        unknown, zero = await history.get(unknown_id), await history.get(zero_id)
        assert unknown is not None and zero is not None  # noqa: PT018
        assert unknown.usage is None
        assert unknown.model_run is not None
        assert unknown.model_run.usage_status is UsageStatus.UNKNOWN
        assert unknown.model_run.estimated_cost_micros is None
        assert zero.usage is not None
        assert (zero.usage.input_tokens, zero.usage.output_tokens) == (0, 0)
        assert zero.model_run is not None
        assert zero.model_run.usage_status is UsageStatus.REPORTED
        assert zero.model_run.estimated_cost_micros == 0
        assert (await history.get_attempts(unknown_id))[0].usage == UsageReport()
        assert (await history.get_attempts(zero_id))[0].usage == UsageReport(0, 0)

    async def test_not_dispatched_is_recorded_only_when_the_caller_knows_it(
        self, history: ExecutionHistoryRepository
    ) -> None:
        execution_id = await self.start(history)
        await history.record_attempt_started(execution_id, 1, ROUTE_A, T0)
        refused = attempt(
            1, A.NOT_DISPATCHED, dispatched=False, error_code="PERSISTENCE_UNAVAILABLE"
        )
        await history.record_finished(
            execution_id, llm_outcome(S.FAILED, [refused], error_code="PERSISTENCE_UNAVAILABLE")
        )
        (stored,) = await history.get_attempts(execution_id)
        assert stored.dispatched is False
        record = await history.get(execution_id)
        assert record is not None
        assert record.model_run is not None
        assert record.model_run.usage_status is UsageStatus.NONE
        assert record.usage is None

    async def test_repeated_finalisation_cannot_duplicate_attempts_or_charges(
        self, history: ExecutionHistoryRepository
    ) -> None:
        execution_id = await self.start(history)
        await history.record_attempt_started(execution_id, 1, ROUTE_A, T0)
        done = attempt(1, usage=UsageReport(10, 2), cost=14)
        assert await history.record_finished(execution_id, llm_outcome(S.COMPLETED, [done]))
        again = llm_outcome(
            S.COMPLETED, [attempt(1, usage=UsageReport(999, 999), cost=1998), attempt(2)]
        )
        assert await history.record_finished(execution_id, again) is False
        assert await history.get_attempts(execution_id) == (done,)
        record = await history.get(execution_id)
        assert record is not None
        assert record.model_run is not None
        assert record.model_run.usage == UsageReport(10, 2)
        assert record.model_run.estimated_cost_micros == 14

    async def test_concurrent_finalisation_stores_each_attempt_once(
        self, history: ExecutionHistoryRepository
    ) -> None:
        execution_id = await self.start(history)
        await history.record_attempt_started(execution_id, 1, ROUTE_A, T0)
        outcome = llm_outcome(S.COMPLETED, [attempt(1, usage=UsageReport(10, 2), cost=14)])
        results = await asyncio.gather(
            *(history.record_finished(execution_id, outcome) for _ in range(12))
        )
        assert results.count(True) == 1
        assert len(await history.get_attempts(execution_id)) == 1
        record = await history.get(execution_id)
        assert record is not None
        assert record.model_run is not None
        assert record.model_run.usage == UsageReport(10, 2)

    async def test_an_announced_attempt_the_caller_never_resolved_becomes_unknown(
        self, history: ExecutionHistoryRepository
    ) -> None:
        execution_id = await self.start(history)
        await history.record_attempt_started(execution_id, 1, ROUTE_A, T0)
        await history.record_finished(execution_id, failed())  # no attempts supplied
        (stored,) = await history.get_attempts(execution_id)
        assert stored.outcome is AttemptOutcome.OUTCOME_UNKNOWN
        assert stored.dispatched is True
        assert not stored.usage.known
        assert stored.duration_ms is None  # never invented

    async def test_attempts_of_other_executions_and_plain_runs_are_separate(
        self, history: ExecutionHistoryRepository
    ) -> None:
        plain, llm = await self.start(history), await self.start(history)
        await history.record_finished(plain, completed())
        await history.record_finished(llm, llm_outcome(S.COMPLETED, [attempt(1)]))
        assert await history.get_attempts(plain) == ()
        assert len(await history.get_attempts(llm)) == 1
        stored = await history.get(plain)
        assert stored is not None
        assert stored.model_run is None
        assert stored.usage is not None  # the M3 mock/Python usage is untouched
        assert (stored.usage.input_tokens, stored.usage.output_tokens) == (1, 2)

    async def test_reconciliation_closes_announced_attempts_without_replay_or_invention(
        self, history: ExecutionHistoryRepository
    ) -> None:
        crashed = make_record(started_at=T0 - timedelta(hours=1), deadline_seconds=30)
        await history.record_started(crashed)
        await history.record_attempt_started(crashed.execution_id, 1, ROUTE_A, T0)
        await history.record_attempt_started(crashed.execution_id, 2, ROUTE_B, T0)
        assert await history.reconcile_stale(timedelta(seconds=60)) == 1
        assert await history.reconcile_stale(timedelta(seconds=60)) == 0  # repeatable
        record = await history.get(crashed.execution_id)
        assert record is not None
        assert record.status is S.INTERRUPTED
        assert record.usage is None  # unknown, not zero
        assert record.model_run is not None
        assert record.model_run.usage_status is UsageStatus.UNKNOWN
        assert record.model_run.attempt_count == 2
        assert record.model_run.estimated_cost_micros is None
        attempts = await history.get_attempts(crashed.execution_id)
        assert [a.number for a in attempts] == [1, 2]
        for stored in attempts:
            assert stored.outcome is AttemptOutcome.OUTCOME_UNKNOWN
            assert stored.dispatched is True  # never inferred "not dispatched" from silence
            assert stored.error_code == "EXECUTION_INTERRUPTED"
            assert not stored.usage.known
            assert stored.duration_ms is None
        # a late finalisation of the crashed run cannot change anything
        late = llm_outcome(S.COMPLETED, [attempt(1, usage=UsageReport(5, 5)), attempt(2)])
        assert await history.record_finished(crashed.execution_id, late) is False
        assert await history.get_attempts(crashed.execution_id) == attempts

    async def test_reconciliation_of_an_execution_without_attempts_invents_none(
        self, history: ExecutionHistoryRepository
    ) -> None:
        stale = make_record(started_at=T0 - timedelta(hours=1))
        await history.record_started(stale)
        await history.reconcile_stale(timedelta(seconds=1))
        record = await history.get(stale.execution_id)
        assert record is not None
        assert record.model_run is None
        assert await history.get_attempts(stale.execution_id) == ()

    async def test_a_crash_between_announcement_and_invocation_stays_uncertain(
        self, history: ExecutionHistoryRepository
    ) -> None:
        """The announcement is durable *before* the provider is called, so a process that dies in
        the window between the two leaves exactly the history of one that died while the provider
        was answering. Reconciliation cannot tell them apart and must not pretend to: the attempt
        stays "sent or possibly sent", with unknown usage and cost, and nothing is replayed."""
        before_call = make_record(started_at=T0 - timedelta(hours=1), deadline_seconds=30)
        after_call = make_record(started_at=T0 - timedelta(hours=1), deadline_seconds=30)
        for record in (before_call, after_call):
            await history.record_started(record)
            assert await history.record_attempt_started(record.execution_id, 1, ROUTE_A, T0)
        # (the first process died before invoking the provider, the second one after sending)
        assert await history.reconcile_stale(timedelta(seconds=60)) == 2

        (first,) = await history.get_attempts(before_call.execution_id)
        (second,) = await history.get_attempts(after_call.execution_id)
        assert first == second  # indistinguishable: neither side invents a dispatch verdict
        assert first.dispatched is True  # never "not dispatched", though the call may not have left
        assert first.outcome is AttemptOutcome.OUTCOME_UNKNOWN
        assert first.error_code == "EXECUTION_INTERRUPTED"
        assert not first.usage.known
        assert first.estimated_cost_micros is None
        assert first.price_table_id is None
        assert first.duration_ms is None
        for record in (before_call, after_call):
            stored = await history.get(record.execution_id)
            assert stored is not None
            assert stored.status is S.INTERRUPTED  # the execution's outcome is unknown ...
            assert stored.usage is None
            assert stored.model_run is not None
            assert stored.model_run.usage_status is UsageStatus.UNKNOWN
            assert stored.model_run.estimated_cost_micros is None

        # Nothing re-runs: a second reconciliation finds nothing, and a late finalisation or a late
        # announcement of the crashed execution is refused.
        assert await history.reconcile_stale(timedelta(seconds=60)) == 0
        assert not await history.record_attempt_started(before_call.execution_id, 2, ROUTE_B, T0)
        assert await history.get_attempts(before_call.execution_id) == (first,)
