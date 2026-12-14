"""Record-before-dispatch on real PostgreSQL: concurrency, recording failures and recovery.

Contention is created with real row locks held by separate connections, and waiting is observed in
``pg_stat_activity``. The tool is an in-process Python function; nothing else is faked.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, Engine, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.pg_concurrency import ExecutionLockHolder, count_sessions, wait_until
from support.pg_history import HistoryWithFixtures
from support.tools import NOW, make_tool_config, start_execution
from test_pg_registry_contracts import publish_tool
from tool_invocation_contract import PinnedTool, finished, started

from run_agentic.application.tool_invoker import ToolInvoker
from run_agentic.core.config import Settings
from run_agentic.domain.agents import ExecutionContext
from run_agentic.domain.errors import (
    PersistenceUnavailableError,
    ToolInvocationConflictError,
    ToolLimitExceededError,
)
from run_agentic.domain.executions import ExecutionOutcome, ExecutionRecordStatus
from run_agentic.domain.lifecycle import utc_now
from run_agentic.domain.tools import InvocationOutcome as Outcome
from run_agentic.domain.tools import ToolKind, ToolRef
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.execution_history import (
    PostgresExecutionHistoryRepository,
)
from run_agentic.main import create_app

SESSIONS = ["run-agentic-test"]  # the application name of the `database` fixture
STALE = timedelta(seconds=-600)  # every running execution counts as stale


class Tool:
    def __init__(self) -> None:
        self.calls = 0
        self.behave: Callable[[], Awaitable[None]] | None = None

    async def __call__(self, arguments: Any) -> object:
        self.calls += 1
        if self.behave is not None:
            await self.behave()
        return {"sum": arguments["a"] + arguments["b"]}


class World:
    """The application's invoker over the PostgreSQL adapters it wires itself."""

    def __init__(self, settings: Settings, database: PostgresDatabase) -> None:
        self.tool = Tool()
        app = create_app(settings, python_tools={"add-numbers": self.tool})
        self.container = app.state.container
        factory = self.container.tool_invokers
        assert factory is not None
        self.factory = factory
        self.records = factory.invocations
        assert isinstance(self.records, PostgresExecutionHistoryRepository)
        self.parents = HistoryWithFixtures(database, self.records)

    async def publish(self) -> ToolRef:
        registry = self.container.tool_registry
        snapshot = await registry.register("add-numbers", ToolKind.PYTHON, make_tool_config())
        await registry.publish(snapshot.tool.tool_id, 1, expected_revision=1)
        return ToolRef("add-numbers", 1)

    async def invoker(self, pin: ToolRef) -> tuple[ToolInvoker, ExecutionContext]:
        context = ExecutionContext.create(correlation_id="correlation-1", timeout_seconds=20)
        await start_execution(self.parents, context.execution_id)  # type: ignore[arg-type]
        return self.factory.create(context, [pin]), context


@pytest.fixture
async def world(
    pg_settings: IntegrationTestDatabaseSettings, database: PostgresDatabase
) -> AsyncIterator[World]:
    settings = Settings(
        _env_file=None,
        environment="test",
        log_format="console",
        repository_backend="postgresql",
        database_host=pg_settings.host,
        database_port=pg_settings.port,
        database_name=pg_settings.name,
        database_user=pg_settings.app_user,
        database_password=pg_settings.app_password.get_secret_value(),
        tools_enabled_kinds="python",
        tools_min_invocation_seconds=0.05,
    )
    built = World(settings, database)
    yield built
    await built.container.aclose()


def outcomes(records: Any) -> list[tuple[Any, ...]]:
    return [(r.sequence, r.outcome, r.dispatched, r.error_code) for r in records]


async def complete(history: PostgresExecutionHistoryRepository, execution_id: str) -> bool:
    outcome = ExecutionOutcome(status=ExecutionRecordStatus.COMPLETED, completed_at=utc_now())
    return await history.record_finished(UUID(execution_id), outcome)


async def test_concurrent_calls_get_distinct_numbers_and_respect_the_limit(world: World) -> None:
    invoker, context = await world.invoker(await world.publish())
    results = await asyncio.gather(
        *(invoker.invoke("add-numbers", {"a": n, "b": 0}) for n in range(12)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ToolLimitExceededError) for r in results) == 4
    assert world.tool.calls == 8
    records = await world.records.list_calls(context.execution_id)
    assert [r.sequence for r in records] == list(range(1, 13))
    assert [r.outcome for r in records] == [Outcome.SUCCEEDED] * 8 + [Outcome.NOT_DISPATCHED] * 4


async def test_no_transaction_is_open_while_the_tool_runs_and_the_record_is_committed(
    world: World, app_engine: Engine
) -> None:
    invoker, _ = await world.invoker(await world.publish())
    seen: list[Any] = []

    async def observe() -> None:
        def look() -> None:
            with app_engine.connect() as probe:
                seen.append(
                    probe.execute(
                        text(
                            "SELECT state FROM pg_stat_activity "
                            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                            "AND xact_start IS NOT NULL AND application_name LIKE 'run-agentic%'"
                        )
                    ).all()
                )
                seen.append(
                    probe.execute(
                        text("SELECT state, dispatched FROM run_core.tool_invocations")
                    ).all()
                )

        await asyncio.to_thread(look)

    world.tool.behave = observe
    await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert seen == [[], [("in_flight", True)]]


async def test_if_the_announcement_cannot_be_stored_nothing_is_sent(
    world: World, app_engine: Engine
) -> None:
    invoker, context = await world.invoker(await world.publish())
    # The insert waits for the execution row until PostgreSQL's lock timeout: a real failure.
    lock = ExecutionLockHolder(app_engine, UUID(context.execution_id))
    with lock, pytest.raises(PersistenceUnavailableError):
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert world.tool.calls == 0
    assert all(not r.dispatched for r in await world.records.list_calls(context.execution_id))


@pytest.mark.parametrize("how", ["reconciled", "finished"])
async def test_a_late_completion_cannot_overwrite_a_closed_call(world: World, how: str) -> None:
    invoker, context = await world.invoker(await world.publish())
    running, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        running.set()
        await release.wait()

    world.tool.behave = hold
    call = asyncio.ensure_future(invoker.invoke("add-numbers", {"a": 1, "b": 2}))
    await asyncio.wait_for(running.wait(), 10)
    if how == "reconciled":
        assert await world.records.reconcile_stale(STALE) == 1
    else:
        assert await complete(world.records, context.execution_id)
    closed = await world.records.list_calls(context.execution_id)
    assert outcomes(closed) == [(1, Outcome.OUTCOME_UNKNOWN, True, "TOOL_OUTCOME_UNKNOWN")]
    release.set()
    with pytest.raises(PersistenceUnavailableError):  # the success cannot be recorded
        await asyncio.wait_for(call, 10)
    assert await world.records.list_calls(context.execution_id) == closed
    assert await world.records.reconcile_stale(STALE) == 0
    assert world.tool.calls == 1  # never replayed


# --- real lock ordering between adapters ----------------------------------------------------------


@pytest.fixture
async def announced(
    database: PostgresDatabase, history: HistoryWithFixtures
) -> tuple[HistoryWithFixtures, str, PinnedTool]:
    execution_id = str(uuid4())
    await start_execution(history, execution_id)  # type: ignore[arg-type]
    pin = await publish_tool(database)
    assert await history.record_call_started(started(execution_id, pin))
    return history, execution_id, pin


async def test_concurrent_announcements_and_resolutions_have_one_winner(
    announced: tuple[HistoryWithFixtures, str, PinnedTool],
) -> None:
    history, execution_id, pin = announced
    second = started(execution_id, pin, 2)
    results = await asyncio.gather(
        history.record_call_started(second),
        history.record_call_started(second),
        return_exceptions=True,
    )
    assert sorted(type(r).__name__ for r in results) == ["ToolInvocationConflictError", "bool"]
    done = finished(second, Outcome.SUCCEEDED)
    results = await asyncio.gather(
        history.record_call_resolved(done),
        history.record_call_resolved(finished(second, Outcome.OUTCOME_UNKNOWN)),
        return_exceptions=True,
    )
    assert sorted(type(r).__name__ for r in results) == ["NoneType", "ToolInvocationConflictError"]


def _held_update(engine: Engine, execution_id: str, outcome: str, code: str | None) -> Connection:
    """An uncommitted resolution of call 1 by another connection."""
    connection = engine.connect()
    connection.execute(
        text(
            "UPDATE run_core.tool_invocations SET state = 'resolved', outcome = :o, "
            "error_code = :c, resolved_at = now() WHERE execution_id = :id AND sequence = 1"
        ),
        {"o": outcome, "c": code, "id": UUID(execution_id)},
    )
    return connection


async def _blocked(engine: Engine) -> None:
    await wait_until(lambda: count_sessions(engine, SESSIONS, waiting_on_lock=True) == 1)


async def test_reconciliation_waits_for_a_resolution_in_progress_and_keeps_it(
    announced: tuple[HistoryWithFixtures, str, PinnedTool], app_engine: Engine
) -> None:
    history, execution_id, _ = announced
    writer = _held_update(app_engine, execution_id, "succeeded", None)
    try:
        reconcile = asyncio.ensure_future(history.reconcile_stale(STALE))
        await _blocked(app_engine)
        writer.commit()
    finally:
        writer.close()
    assert await asyncio.wait_for(reconcile, 10) == 1
    (call,) = await history.list_calls(execution_id)
    assert call.outcome is Outcome.SUCCEEDED


async def test_a_resolution_waits_for_reconciliation_in_progress_and_is_refused(
    announced: tuple[HistoryWithFixtures, str, PinnedTool], app_engine: Engine
) -> None:
    history, execution_id, pin = announced
    writer = _held_update(app_engine, execution_id, "outcome_unknown", "TOOL_OUTCOME_UNKNOWN")
    try:
        record = replace(finished(started(execution_id, pin), Outcome.SUCCEEDED), resolved_at=NOW)
        late = asyncio.ensure_future(history.record_call_resolved(record))
        await _blocked(app_engine)
        writer.commit()
    finally:
        writer.close()
    with pytest.raises(ToolInvocationConflictError):
        await asyncio.wait_for(late, 10)
    (call,) = await history.list_calls(execution_id)
    assert call.outcome is Outcome.OUTCOME_UNKNOWN


async def test_an_announcement_waits_for_a_finishing_execution_and_is_then_refused(
    database: PostgresDatabase, history: HistoryWithFixtures, app_engine: Engine
) -> None:
    execution_id = str(uuid4())
    await start_execution(history, execution_id)  # type: ignore[arg-type]
    pin = await publish_tool(database)
    with app_engine.connect() as writer:
        writer.execute(
            text(
                "UPDATE run_core.agent_executions SET status = 'completed', completed_at = now() "
                "WHERE execution_id = :id"
            ),
            {"id": UUID(execution_id)},
        )
        late = asyncio.ensure_future(history.record_call_started(started(execution_id, pin)))
        await _blocked(app_engine)
        writer.commit()
    assert await asyncio.wait_for(late, 10) is False
    assert await history.list_calls(execution_id) == ()
