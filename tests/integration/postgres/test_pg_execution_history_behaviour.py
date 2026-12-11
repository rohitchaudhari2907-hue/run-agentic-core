"""PostgreSQL-only behaviour of the execution-history adapter (application role).

Real PostgreSQL 17 (``run_agentic_test``) unless a test says it injects a fault: those use a
listener that raises a *fake* driver error before the statement reaches the server, and are
labelled "fault injection". Races use independent engines (like separate application instances)
and a deterministic lock queue: a separate connection holds the row lock until both contenders
are provably waiting, then releases it.
"""

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.exc import OperationalError
from support.builders import NOW, make_agent, make_version
from support.executions import T0, S, completed, failed, make_record
from support.handlers import CALLS
from support.pg_concurrency import (
    ExecutionLockHolder,
    count_sessions,
    wait_until,
    wait_until_blocked,
)
from support.pg_history import HistoryWithFixtures
from support.wiring import build_stack, python_command

from run_agentic.domain.agents import TokenUsage
from run_agentic.domain.errors import (
    CommitOutcomeUnknownError,
    ExecutionIdConflictError,
    PersistenceError,
    PersistenceUnavailableError,
    TransactionAbortedError,
)
from run_agentic.domain.executions import ExecutionOutcome, ExecutionQuery, ExecutionRecord
from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.execution_history import PostgresExecutionHistoryRepository

GRACE = timedelta(seconds=60)
STALE_START = T0 - timedelta(hours=1)  # its deadline is long past on the database clock


class Instances:
    """Independent 'application instances': separate engines, pools and application names."""

    def __init__(self, base: PostgresConfig) -> None:
        self._base = base
        self.databases: list[PostgresDatabase] = []

    def new(self, name: str, **overrides: object) -> HistoryWithFixtures:
        clock = overrides.pop("clock", None)
        database = PostgresDatabase(replace(self._base, application_name=name, **overrides))  # type: ignore[arg-type]
        self.databases.append(database)
        history = PostgresExecutionHistoryRepository(database, clock=clock)  # type: ignore[arg-type]
        return HistoryWithFixtures(database, history)

    async def close(self) -> None:
        for database in self.databases:
            await database.aclose()


@pytest.fixture
async def instances(pg_config: PostgresConfig, clean_tables: None):  # type: ignore[no-untyped-def]
    holder = Instances(pg_config)
    yield holder
    await holder.close()


def row_of(connection: Connection, execution_id: UUID) -> tuple[object, ...]:
    result = connection.execute(
        text(
            "SELECT status, completed_at, duration_ms, input_tokens, output_tokens, error_code "
            "FROM run_core.agent_executions WHERE execution_id = :i"
        ),
        {"i": execution_id},
    )
    connection.rollback()
    return tuple(result.one())


# --- preservation of every field -----------------------------------------------------------------


async def test_every_field_survives_a_round_trip_with_microsecond_precision(
    instances: Instances,
) -> None:
    history = instances.new("fields")
    started = datetime(2026, 3, 4, 5, 6, 7, 123456, tzinfo=UTC)
    record = replace(
        make_record(started_at=started, deadline_seconds=12.5, version_number=3),
        correlation_id="Req_Id-9.x-0123",
        runtime_type="mock",
    )
    await history.record_started(record)
    assert await history.get(record.execution_id) == record

    done = ExecutionOutcome(
        status=S.COMPLETED,
        completed_at=started + timedelta(microseconds=987654),
        duration_ms=987.654,
        usage=TokenUsage(input_tokens=11, output_tokens=22),
    )
    assert await history.record_finished(record.execution_id, done) is True
    stored = await history.get(record.execution_id)
    assert stored == replace(
        record,
        status=S.COMPLETED,
        completed_at=done.completed_at,
        duration_ms=987.654,
        usage=TokenUsage(11, 22),
    )
    assert stored is not None
    assert stored.started_at.utcoffset() == timedelta(0)  # always timezone-aware UTC


@pytest.mark.parametrize(
    ("outcome", "columns"),
    [
        pytest.param(
            ExecutionOutcome(S.COMPLETED, T0, 1.0, usage=None), (None, None), id="unknown-usage"
        ),
        pytest.param(
            ExecutionOutcome(S.COMPLETED, T0, 1.0, usage=TokenUsage(0, 0)),
            (0, 0),
            id="zero-usage",
        ),
        pytest.param(
            ExecutionOutcome(S.COMPLETED, T0, 1.0, usage=TokenUsage(7, 0)), (7, 0), id="partial"
        ),
    ],
)
async def test_unknown_usage_is_null_and_zero_usage_is_zero(
    instances: Instances,
    owner_connection: Connection,
    outcome: ExecutionOutcome,
    columns: tuple[int | None, int | None],
) -> None:
    history = instances.new("usage")
    record = make_record()
    await history.record_started(record)
    await history.record_finished(record.execution_id, outcome)
    stored = row_of(owner_connection, record.execution_id)
    assert stored[3:5] == columns
    read_back = await history.get(record.execution_id)
    assert read_back is not None
    assert read_back.usage == outcome.usage  # None stays None, TokenUsage(0, 0) stays zero
    assert (read_back.usage is None) == (columns[0] is None)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (S.FAILED, "AGENT_EXECUTION_FAILED"),
        (S.TIMED_OUT, "AGENT_TIMEOUT"),
        (S.CANCELLED, "EXECUTION_CANCELLED"),
    ],
)
async def test_safe_error_codes_are_preserved_and_carry_no_usage(
    instances: Instances, status: S, code: str
) -> None:
    history = instances.new("codes")
    record = make_record()
    await history.record_started(record)
    assert await history.record_finished(record.execution_id, failed(status=status, code=code))
    stored = await history.get(record.execution_id)
    assert stored is not None
    assert (stored.status, stored.error_code, stored.usage) == (status, code, None)
    assert stored.duration_ms == 5.0


async def test_each_record_keeps_its_exact_agent_version(instances: Instances) -> None:
    history = instances.new("versions")
    agent_id = uuid4()
    v1 = make_record(agent_id=agent_id, version_number=1)
    v2 = make_record(agent_id=agent_id, version_number=2)
    assert v1.version_id != v2.version_id
    for record in (v1, v2):
        await history.record_started(record)
    for record in (v1, v2):
        stored = await history.get(record.execution_id)
        assert stored is not None
        assert (stored.version_id, stored.version_number) == (
            record.version_id,
            record.version_number,
        )


async def test_a_record_for_a_version_that_does_not_exist_is_refused_opaquely(
    instances: Instances, caplog: pytest.LogCaptureFixture
) -> None:
    raw = instances.new("no-parent")._inner
    record = make_record()
    with caplog.at_level(logging.DEBUG), pytest.raises(PersistenceError) as excinfo:
        await raw.record_started(record)  # type: ignore[attr-defined]
    assert type(excinfo.value) is PersistenceError
    assert excinfo.value.__cause__ is None
    surfaced = f"{excinfo.value!s} {excinfo.value!r} {caplog.text}"
    assert "fk_agent_executions" not in surfaced
    assert str(record.execution_id) not in surfaced
    assert await raw.get(record.execution_id) is None  # type: ignore[attr-defined]


async def test_a_duplicate_start_is_a_conflict_and_does_not_change_the_stored_record(
    instances: Instances,
) -> None:
    history = instances.new("dup")
    record = make_record()
    await history.record_started(record)
    await history.record_finished(record.execution_id, completed())
    before = await history.get(record.execution_id)
    with pytest.raises(ExecutionIdConflictError):
        await history.record_started(record)
    assert await history.get(record.execution_id) == before


async def test_only_running_records_can_be_started(instances: Instances) -> None:
    history = instances.new("running-only")
    finished = replace(make_record(), status=S.FAILED, completed_at=T0, error_code="X_FAILED")
    with pytest.raises(ValueError, match="RUNNING"):
        await history.record_started(finished)


# --- atomic finalisation: completion versus stale reconciliation ----------------------------------


@pytest.mark.parametrize("finish_first", [True, False])
async def test_completion_versus_reconciliation_has_one_winner_in_either_lock_order(
    instances: Instances, app_engine: Engine, finish_first: bool
) -> None:
    finisher = instances.new("hist-finisher")
    reconciler = instances.new("hist-reconciler")
    names = ["hist-finisher", "hist-reconciler"]
    record = make_record(started_at=STALE_START)
    await finisher.record_started(record)
    outcome = completed(T0)

    def finish() -> asyncio.Future[bool]:
        return asyncio.ensure_future(finisher.record_finished(record.execution_id, outcome))

    def reconcile() -> asyncio.Future[int]:
        return asyncio.ensure_future(reconciler.reconcile_stale(GRACE))

    with ExecutionLockHolder(app_engine, record.execution_id) as holder:
        # Queue the contenders on the row lock one at a time: PostgreSQL grants it first come,
        # first served, so the queue order *is* the commit order.
        first = finish() if finish_first else reconcile()
        await wait_until_blocked(app_engine, names, 1)
        second = reconcile() if finish_first else finish()
        await wait_until_blocked(app_engine, names, 2)
        holder.release()
        finish_result, reconcile_result = (
            (await first, await second) if finish_first else (await second, await first)
        )
    stored = await finisher.get(record.execution_id)
    assert stored is not None
    if finish_first:
        assert (finish_result, reconcile_result) == (True, 0)
        assert stored.status is S.COMPLETED
        assert stored.usage == TokenUsage(1, 2)
        assert stored.error_code is None
    else:
        assert (finish_result, reconcile_result) == (False, 1)
        assert stored.status is S.INTERRUPTED
        assert stored.error_code == "EXECUTION_INTERRUPTED"
        assert stored.usage is None
        assert stored.duration_ms is None
    # whatever the loser tries afterwards, the stored terminal result never changes
    assert await finisher.record_finished(record.execution_id, failed()) is False
    assert await reconciler.reconcile_stale(GRACE) == 0
    assert await finisher.get(record.execution_id) == stored


async def test_unsynchronised_completion_versus_reconciliation_never_double_applies(
    instances: Instances,
) -> None:
    finisher = instances.new("hist-race-a")
    reconciler = instances.new("hist-race-b")
    for round_number in range(20):
        record = make_record(started_at=STALE_START)
        await finisher.record_started(record)
        finish = finisher.record_finished(record.execution_id, completed(T0))
        reconcile = reconciler.reconcile_stale(GRACE)
        if round_number % 2:
            reconciled, finished = await asyncio.gather(reconcile, finish)
        else:
            finished, reconciled = await asyncio.gather(finish, reconcile)
        assert (finished, reconciled) in {(True, 0), (False, 1)}  # exactly one transition
        stored = await finisher.get(record.execution_id)
        assert stored is not None
        assert stored.status is (S.COMPLETED if finished else S.INTERRUPTED)
        assert await finisher.get(record.execution_id) == stored


async def test_concurrent_reconcilers_split_the_work_without_deadlock_or_double_counting(
    instances: Instances,
) -> None:
    workers = [instances.new(f"hist-rec-{i}") for i in range(4)]
    records = [make_record(started_at=STALE_START) for _ in range(40)]
    for record in records:
        await workers[0].record_started(record)
    counts = await asyncio.gather(*(worker.reconcile_stale(GRACE) for worker in workers))
    assert sum(counts) == 40  # every record transitioned exactly once
    page = await workers[0].list(ExecutionQuery(status=S.INTERRUPTED, limit=100))
    assert page.total == 40
    assert await workers[1].reconcile_stale(GRACE) == 0


async def test_finalisation_waits_for_a_competing_writer_and_then_loses(
    instances: Instances, app_engine: Engine
) -> None:
    finisher = instances.new("hist-wait")
    record = make_record()
    await finisher.record_started(record)
    with ExecutionLockHolder(app_engine, record.execution_id) as holder:
        task = asyncio.ensure_future(finisher.record_finished(record.execution_id, completed()))
        await wait_until_blocked(app_engine, ["hist-wait"], 1)
        assert not task.done()  # blocked on the row lock, not failing
        holder.release()
        assert await task is True


# --- stale reconciliation: before and after deadline + grace -------------------------------------


async def test_reconciliation_respects_the_deadline_plus_grace_boundary(
    instances: Instances,
) -> None:
    now = [T0]
    history = instances.new("boundary", clock=lambda: now[0])
    record = make_record(started_at=T0, deadline_seconds=30)  # deadline T0+30s, grace 60s
    await history.record_started(record)
    boundary = T0 + timedelta(seconds=90)
    for moment in (T0, T0 + timedelta(seconds=30), boundary):  # before and exactly at the limit
        now[0] = moment
        assert await history.count_stale(GRACE) == 0
        assert await history.reconcile_stale(GRACE) == 0
    untouched = await history.get(record.execution_id)
    assert untouched is not None
    assert untouched.status is S.RUNNING
    assert untouched.completed_at is None

    now[0] = boundary + timedelta(microseconds=1)  # one tick past deadline + grace
    assert await history.count_stale(GRACE) == 1
    assert await history.count_stale(GRACE) == 1  # counting is read-only
    assert (await history.get(record.execution_id)) == untouched
    assert await history.reconcile_stale(GRACE) == 1
    marked = await history.get(record.execution_id)
    assert marked is not None
    assert marked.status is S.INTERRUPTED
    assert marked.error_code == "EXECUTION_INTERRUPTED"
    assert marked.completed_at == now[0]
    assert marked.usage is None
    assert marked.duration_ms is None  # an unknown outcome has no invented duration
    for _ in range(3):  # repeated calls change nothing
        assert await history.reconcile_stale(GRACE) == 0
        assert await history.count_stale(GRACE) == 0
    assert await history.get(record.execution_id) == marked


async def test_default_reconciliation_uses_the_database_clock(instances: Instances) -> None:
    history = instances.new("db-clock")
    now = datetime.now(UTC)
    overdue = make_record(started_at=now - timedelta(seconds=40), deadline_seconds=10)
    running = make_record(started_at=now, deadline_seconds=3600)
    for record in (overdue, running):
        await history.record_started(record)
    assert await history.count_stale(timedelta(seconds=300)) == 0  # within the grace period
    assert await history.count_stale(timedelta(seconds=5)) == 1  # 30 s overdue, 5 s grace
    assert await history.reconcile_stale(timedelta(seconds=5)) == 1
    done = await history.get(overdue.execution_id)
    assert done is not None
    assert done.status is S.INTERRUPTED
    assert done.completed_at is not None
    assert abs((done.completed_at - datetime.now(UTC)).total_seconds()) < 30
    still = await history.get(running.execution_id)
    assert still is not None
    assert still.status is S.RUNNING


async def test_terminal_records_are_never_reconciled(instances: Instances) -> None:
    history = instances.new("terminal")
    records = [make_record(started_at=STALE_START) for _ in range(3)]
    for record in records:
        await history.record_started(record)
    await history.record_finished(records[0].execution_id, completed(T0))
    await history.record_finished(records[1].execution_id, failed(T0))
    assert await history.reconcile_stale(GRACE) == 1
    first = await history.get(records[0].execution_id)
    second = await history.get(records[1].execution_id)
    assert first is not None
    assert second is not None
    assert (first.status, second.status) == (S.COMPLETED, S.FAILED)


async def test_reconciliation_never_invokes_an_agent(
    instances: Instances, pg_config: PostgresConfig
) -> None:
    history = instances.new("never-run")
    database = instances.databases[-1]
    stack = build_stack(
        repository=PostgresAgentRepository(database),
        history=PostgresExecutionHistoryRepository(database),
    )
    agent_id = await stack.publish_new(python_command())
    resolved = await stack.repository.resolve_executable(agent_id, None)
    stale = ExecutionRecord(
        execution_id=uuid4(),
        correlation_id="corr-stale-0001",
        agent_id=agent_id,
        agent_key=resolved.agent.key,
        version_id=resolved.version.version_id,
        version_number=resolved.version.number,
        runtime_type=resolved.agent.runtime_type,
        status=S.RUNNING,
        started_at=STALE_START,
        deadline_at=STALE_START + timedelta(seconds=30),
    )
    await history.record_started(stale)
    CALLS.clear()
    assert await history.reconcile_stale(GRACE) == 1
    assert await history.reconcile_stale(GRACE) == 0
    assert CALLS == []  # the handler never ran: no replay, no fabricated result
    stored = await history.get(stale.execution_id)
    assert stored is not None
    assert (stored.status, stored.usage, stored.duration_ms) == (S.INTERRUPTED, None, None)


async def test_a_real_execution_is_recorded_through_the_use_case(instances: Instances) -> None:
    instances.new("use-case")
    database = instances.databases[-1]
    history = PostgresExecutionHistoryRepository(database)
    stack = build_stack(repository=PostgresAgentRepository(database), history=history)
    agent_id = await stack.publish_new(python_command())
    report = await stack.executor.execute(
        agent_id, None, {"text": "hi"}, correlation_id="corr-usecase-1"
    )
    assert report.output["text"] == "hi"
    page = await history.list(ExecutionQuery(agent_id=agent_id))
    assert page.total == 1
    record = page.items[0]
    assert (record.status, record.version_number, record.agent_key) == (
        S.COMPLETED,
        1,
        "echo-agent",
    )
    assert record.correlation_id == "corr-usecase-1"
    assert record.usage is not None


# --- get / list ----------------------------------------------------------------------------------


async def test_list_filters_ordering_and_totals(instances: Instances) -> None:
    history = instances.new("listing")
    agent_a, agent_b = uuid4(), uuid4()
    plan = [
        (agent_a, 1, 0),
        (agent_a, 1, 1),
        (agent_a, 2, 2),
        (agent_b, 1, 3),
        (agent_b, 1, 3),  # same timestamp: the id breaks the tie
    ]
    records = [
        make_record(agent_id=a, version_number=v, started_at=T0 + timedelta(seconds=s))
        for a, v, s in plan
    ]
    for record in records:
        await history.record_started(record)
    await history.record_finished(records[0].execution_id, completed())
    await history.record_finished(records[3].execution_id, failed())

    everything = await history.list(ExecutionQuery(limit=100))
    expected = sorted(records, key=lambda r: (r.started_at, r.execution_id), reverse=True)
    assert [r.execution_id for r in everything.items] == [r.execution_id for r in expected]
    assert everything.total == 5

    only_a = await history.list(ExecutionQuery(agent_id=agent_a))
    assert only_a.total == 3
    assert {r.agent_id for r in only_a.items} == {agent_a}
    a_v2 = await history.list(ExecutionQuery(agent_id=agent_a, version=2))
    assert [r.execution_id for r in a_v2.items] == [records[2].execution_id]
    a_done = await history.list(ExecutionQuery(agent_id=agent_a, status=S.COMPLETED))
    assert [r.execution_id for r in a_done.items] == [records[0].execution_id]
    none = await history.list(ExecutionQuery(agent_id=agent_b, version=2))
    assert (none.items, none.total) == ((), 0)

    pages = [await history.list(ExecutionQuery(limit=2, offset=o)) for o in (0, 2, 4)]
    assert [len(p.items) for p in pages] == [2, 2, 1]
    walked = [r.execution_id for p in pages for r in p.items]
    assert walked == [r.execution_id for r in expected]  # deterministic, no gaps, no repeats
    beyond = await history.list(ExecutionQuery(limit=2, offset=500))
    assert (beyond.items, beyond.total) == ((), 5)  # empty page, true total
    assert (beyond.limit, beyond.offset) == (2, 500)


async def test_items_and_total_come_from_one_snapshot(
    instances: Instances, app_engine: Engine
) -> None:
    history = instances.new("snapshot")
    database = instances.databases[-1]
    seed = [make_record(started_at=T0 + timedelta(seconds=i)) for i in range(3)]
    for record in seed:
        await history.record_started(record)
    intruder = replace(
        seed[0],
        execution_id=uuid4(),
        started_at=T0 + timedelta(hours=1),
        deadline_at=T0 + timedelta(hours=2),
    )
    fired: list[int] = []

    def commit_a_new_record_between_the_two_statements(  # type: ignore[no-untyped-def]
        conn, cursor, statement, parameters, context, executemany
    ):
        if statement.lstrip().upper().startswith("SELECT COUNT") and not fired:
            fired.append(1)
            with app_engine.begin() as other:  # a different connection commits mid-read
                other.execute(
                    text(
                        "INSERT INTO run_core.agent_executions (execution_id, correlation_id, "
                        "agent_id, version_id, agent_version, runtime_type, status, started_at, "
                        "deadline_at) VALUES (:e, :c, :a, :v, :n, :r, 'running', :s, :d)"
                    ),
                    {
                        "e": intruder.execution_id,
                        "c": intruder.correlation_id,
                        "a": intruder.agent_id,
                        "v": intruder.version_id,
                        "n": intruder.version_number,
                        "r": intruder.runtime_type,
                        "s": intruder.started_at,
                        "d": intruder.deadline_at,
                    },
                )

    event.listen(
        database.engine.sync_engine,
        "before_cursor_execute",
        commit_a_new_record_between_the_two_statements,
    )
    page = await history.list(ExecutionQuery(limit=100))
    assert fired == [1]
    assert page.total == len(page.items) == 3  # the mid-read commit is invisible to both
    after = await history.list(ExecutionQuery(limit=100))
    assert after.total == len(after.items) == 4  # and visible to the next read


# --- reopening the database ----------------------------------------------------------------------


async def test_history_is_readable_after_closing_and_reopening_the_database(
    instances: Instances, pg_config: PostgresConfig, app_engine: Engine
) -> None:
    first = PostgresDatabase(replace(pg_config, application_name="reopen-1"))
    history = HistoryWithFixtures(first, PostgresExecutionHistoryRepository(first))
    done, running = make_record(started_at=T0), make_record(started_at=T0 + timedelta(seconds=1))
    await history.record_started(done)
    await history.record_started(running)
    await history.record_finished(done.execution_id, completed())
    before_done = await history.get(done.execution_id)
    before_page = await history.list(ExecutionQuery())
    await first.aclose()
    await first.aclose()  # closing twice is safe
    await wait_until(lambda: count_sessions(app_engine, ["reopen-1"]) == 0)  # connections gone

    second = PostgresDatabase(replace(pg_config, application_name="reopen-2"))
    try:
        reopened = PostgresExecutionHistoryRepository(second)
        assert await reopened.get(done.execution_id) == before_done
        assert await reopened.list(ExecutionQuery()) == before_page
        assert (await reopened.get(running.execution_id)).status is S.RUNNING  # type: ignore[union-attr]
        # a record that was still running when the first process "died" can now be reconciled
        assert await reopened.reconcile_stale(timedelta(0)) == 1
    finally:
        await second.aclose()


async def test_archiving_an_agent_preserves_its_history(
    instances: Instances,
) -> None:
    instances.new("archive")
    database = instances.databases[-1]
    agents = PostgresAgentRepository(database)
    history = PostgresExecutionHistoryRepository(database)
    agent = make_agent("history-agent", last_version_number=1)
    await agents.add_agent(agent, make_version(agent, 1))
    await agents.publish_version(agent.agent_id, 1, expected_revision=1, now=NOW)
    resolved = await agents.resolve_executable(agent.agent_id, None)
    record = ExecutionRecord(
        execution_id=uuid4(),
        correlation_id="corr-archive-1",
        agent_id=agent.agent_id,
        agent_key=agent.key,
        version_id=resolved.version.version_id,
        version_number=1,
        runtime_type=agent.runtime_type,
        status=S.RUNNING,
        started_at=T0,
        deadline_at=T0 + timedelta(seconds=30),
    )
    await history.record_started(record)
    await history.record_finished(record.execution_id, completed())
    before = await history.get(record.execution_id)
    snapshot = await agents.get_snapshot(agent.agent_id)
    assert snapshot is not None
    await agents.archive_agent(
        agent.agent_id, expected_agent_revision=snapshot.agent.revision, now=NOW
    )
    assert (await agents.get_snapshot(agent.agent_id)).agent.archived_at is not None  # type: ignore[union-attr]
    assert await history.get(record.execution_id) == before
    page = await history.list(ExecutionQuery(agent_id=agent.agent_id))
    assert [r.execution_id for r in page.items] == [record.execution_id]
    assert page.items[0].agent_key == "history-agent"


# --- failures: real lock contention, real cancellation -------------------------------------------


async def test_lock_timeout_is_unavailable_and_leaves_the_record_running(
    instances: Instances, app_engine: Engine
) -> None:
    patient = instances.new("hist-seed")
    impatient = instances.new(
        "hist-timeout", lock_timeout_ms=300, statement_timeout_ms=2000, idle_in_transaction_timeout_ms=5000
    )  # fmt: skip
    record = make_record()
    await patient.record_started(record)
    with (
        ExecutionLockHolder(app_engine, record.execution_id),
        pytest.raises(PersistenceUnavailableError),
    ):
        await impatient.record_finished(record.execution_id, completed())
    stored = await patient.get(record.execution_id)
    assert stored is not None
    assert stored.status is S.RUNNING  # nothing applied: reconciliation will resolve it later
    assert await patient.record_finished(record.execution_id, completed()) is True


async def test_cancelling_a_blocked_finalisation_releases_the_connection(
    instances: Instances, app_engine: Engine
) -> None:
    history = instances.new("hist-cancel")
    database = instances.databases[-1]
    record = make_record()
    await history.record_started(record)
    pool = database.engine.sync_engine.pool
    with ExecutionLockHolder(app_engine, record.execution_id) as holder:
        task = asyncio.ensure_future(history.record_finished(record.execution_id, completed()))
        await wait_until_blocked(app_engine, ["hist-cancel"], 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await wait_until(lambda: pool.checkedout() == 0)
        await wait_until(
            lambda: count_sessions(app_engine, ["hist-cancel"], waiting_on_lock=True) == 0
        )
        holder.release()
    stored = await history.get(record.execution_id)
    assert stored is not None
    assert stored.status is S.RUNNING  # the cancelled write left no trace
    assert await history.record_finished(record.execution_id, completed()) is True


async def test_connection_lost_during_commit_has_an_unknown_outcome(
    instances: Instances, app_engine: Engine
) -> None:
    history = instances.new("hist-commit-loss")
    database = instances.databases[-1]
    record = make_record()
    await history.record_started(record)

    async def finish_then_lose_the_connection() -> None:
        async with database.write_tx() as session:
            await session.execute(
                text(
                    "UPDATE run_core.agent_executions SET status = 'failed', completed_at = now(), "
                    "error_code = 'LOST_AT_COMMIT' WHERE execution_id = :i AND status = 'running'"
                ),
                {"i": record.execution_id},
            )
            pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            with app_engine.connect() as other:  # the server connection dies before COMMIT
                other.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})

    with pytest.raises(CommitOutcomeUnknownError) as excinfo:
        await finish_then_lose_the_connection()
    assert excinfo.value.__cause__ is None
    stored = await history.get(record.execution_id)
    assert stored is not None
    assert stored.status is S.RUNNING  # the server rolled it back; the reader can tell either way
    assert await history.record_finished(record.execution_id, completed()) is True


# --- fault injection (fake driver errors; the server never sees the statement) --------------------


class _Driver(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("host=10.9.8.7 password=Sup3rS3cret")
        self.sqlstate = sqlstate


def inject(database: PostgresDatabase, statement_prefix: str, error: Exception) -> None:
    """Fail the first statement starting with ``statement_prefix`` before it reaches the server."""
    fired: list[int] = []

    def listener(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        if statement.lstrip().startswith(statement_prefix) and not fired:
            fired.append(1)
            raise error

    event.listen(database.engine.sync_engine, "before_cursor_execute", listener)


@pytest.mark.parametrize(
    ("sqlstate", "expected"),
    [
        ("08006", PersistenceUnavailableError),
        ("55P03", PersistenceUnavailableError),
        ("40001", TransactionAbortedError),
        ("40P01", TransactionAbortedError),
        ("42501", PersistenceError),
    ],
)
async def test_fault_injection_start_failures_are_translated_and_store_nothing(
    instances: Instances, caplog: pytest.LogCaptureFixture, sqlstate: str, expected: type[Exception]
) -> None:
    history = instances.new("inject-start")
    record = make_record()
    await history.record_started(make_record())  # creates parents; unrelated record
    raw = history._inner
    boom = OperationalError("INSERT secret VALUES (:p)", {"p": "Sup3rS3cret"}, _Driver(sqlstate))
    inject(instances.databases[-1], "INSERT INTO run_core.agent_executions", boom)
    with caplog.at_level(logging.DEBUG), pytest.raises(expected) as excinfo:
        await history.record_started(record)
    assert type(excinfo.value) is expected
    assert excinfo.value.__cause__ is None
    surfaced = f"{excinfo.value!s} {excinfo.value!r} {caplog.text}"
    for leaked in ("Sup3rS3cret", "10.9.8.7", "INSERT secret"):
        assert leaked not in surfaced
    assert await raw.get(record.execution_id) is None  # type: ignore[attr-defined]


async def test_fault_injection_a_failed_terminal_write_leaves_the_record_running(
    instances: Instances,
) -> None:
    history = instances.new("inject-finish")
    record = make_record()
    await history.record_started(record)
    boom = OperationalError("UPDATE secret", {}, _Driver("57014"))
    inject(instances.databases[-1], "UPDATE run_core.agent_executions", boom)
    with pytest.raises(PersistenceUnavailableError):
        await history.record_finished(record.execution_id, completed())
    stored = await history.get(record.execution_id)
    assert stored is not None
    assert stored.status is S.RUNNING
    assert await history.record_finished(record.execution_id, completed()) is True  # retry works


async def test_fault_injection_a_failed_reconciliation_changes_nothing(
    instances: Instances,
) -> None:
    history = instances.new("inject-reconcile")
    records = [make_record(started_at=STALE_START) for _ in range(3)]
    for record in records:
        await history.record_started(record)
    boom = OperationalError("UPDATE secret", {}, _Driver("40001"))
    inject(instances.databases[-1], "UPDATE run_core.agent_executions", boom)
    with pytest.raises(TransactionAbortedError):
        await history.reconcile_stale(GRACE)
    assert await history.count_stale(GRACE) == 3
    assert await history.reconcile_stale(GRACE) == 3
