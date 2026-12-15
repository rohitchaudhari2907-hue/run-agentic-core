"""Delegation writes under real concurrency (M6 Phase 4), against ``run_agentic_test``.

Every contender uses its own :class:`PostgresDatabase` (its own connection pool and sessions), so
the interleaving happens inside PostgreSQL and not inside one connection. Nothing is injected.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest
from delegation_contract import child_of
from sqlalchemy import Connection, Engine, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.delegation import Handlers, body, workflow_supervisor
from support.executions import T0, completed, make_record
from support.pg_history import ensure_parents
from test_pg_supervisors import settings_for

from run_agentic.application.agent_registry import AgentConfigInput, RegisterAgentCommand
from run_agentic.domain.agent_registry import AgentRef, AgentRole
from run_agentic.domain.agents import ParentLink
from run_agentic.domain.errors import ExecutionIdConflictError
from run_agentic.domain.executions import ExecutionRecord
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.execution_history import (
    PostgresExecutionHistoryRepository,
)
from run_agentic.main import create_app

CONTENDERS = 10


class Contenders(list[PostgresExecutionHistoryRepository]):
    """Independent repositories (separate pools, so separate database sessions)."""

    def __init__(self, databases: list[PostgresDatabase]) -> None:
        super().__init__(PostgresExecutionHistoryRepository(d) for d in databases)
        self.databases = databases

    async def ensure(self, record: ExecutionRecord) -> None:
        await ensure_parents(self.databases[0], record)  # before the race, never during it


@pytest.fixture
async def contenders(pg_config: PostgresConfig, clean_tables: None) -> AsyncIterator[Contenders]:
    databases = [PostgresDatabase(replace(pg_config, pool_size=1)) for _ in range(CONTENDERS)]
    try:
        yield Contenders(databases)
    finally:
        for database in databases:
            await database.aclose()


async def parent_running(contenders: Contenders) -> ExecutionRecord:
    parent = make_record()
    await contenders.ensure(parent)
    await contenders[0].record_started(parent)
    return parent


def count(owner: Connection, sql: str, **parameters: object) -> int:
    value = owner.execute(text(sql), parameters).scalar_one()
    owner.rollback()
    return int(value)


async def test_simultaneous_siblings_get_unique_sequences_and_one_child_each(
    contenders: Contenders, owner_connection: Connection
) -> None:
    parent = await parent_running(contenders)
    pairs = [child_of(parent, sequence) for sequence in range(1, CONTENDERS + 1)]
    for child, _ in pairs:  # one agent/version per child fixture, created before the race
        await contenders.ensure(child)
    start = asyncio.Event()

    async def attempt(index: int) -> bool:
        await start.wait()
        child, delegation = pairs[index]
        return await contenders[index].create_child(child, delegation)

    tasks = [asyncio.ensure_future(attempt(i)) for i in range(CONTENDERS)]
    start.set()
    assert await asyncio.gather(*tasks) == [True] * CONTENDERS

    delegations = await contenders[0].list_delegations(parent.execution_id)
    assert [d.sequence for d in delegations] == list(range(1, CONTENDERS + 1))
    assert {d.child_execution_id for d in delegations} == {child.execution_id for child, _ in pairs}
    assert (
        count(owner_connection, "SELECT count(*) FROM run_core.agent_executions") == 1 + CONTENDERS
    )
    sequence_of = {d.child_execution_id: d.sequence for d in delegations}
    for child, delegation in pairs:  # exactly one RUNNING record and one link per delegation
        found = await contenders[0].get(child.execution_id)
        assert found is not None
        assert found.status.value == "running"
        assert found.parent is not None
        assert (found.parent.execution_id, found.parent.sequence) == (
            parent.execution_id,
            delegation.sequence,
        )
        assert sequence_of[child.execution_id] == delegation.sequence


async def test_contenders_for_one_sequence_produce_exactly_one_child(
    contenders: Contenders, owner_connection: Connection
) -> None:
    parent = await parent_running(contenders)
    pairs = [child_of(parent, 1) for _ in range(CONTENDERS)]  # ten children, the same sequence
    for child, _ in pairs:
        await contenders.ensure(child)
    start = asyncio.Event()

    async def attempt(index: int) -> bool | BaseException:
        await start.wait()
        child, delegation = pairs[index]
        try:
            return await contenders[index].create_child(child, delegation)
        except ExecutionIdConflictError as error:
            return error

    tasks = [asyncio.ensure_future(attempt(i)) for i in range(CONTENDERS)]
    start.set()
    results = await asyncio.gather(*tasks)

    winners = [i for i, result in enumerate(results) if result is True]
    assert len(winners) == 1
    assert all(
        isinstance(r, ExecutionIdConflictError) for i, r in enumerate(results) if i not in winners
    )
    # All or nothing: the losers left neither a delegation nor a child record behind.
    assert count(owner_connection, "SELECT count(*) FROM run_core.agent_delegations") == 1
    assert count(owner_connection, "SELECT count(*) FROM run_core.agent_executions") == 2
    (delegation,) = await contenders[0].list_delegations(parent.execution_id)
    assert delegation.child_execution_id == pairs[winners[0]][0].execution_id


async def test_one_child_cannot_be_claimed_by_two_delegations(
    contenders: Contenders, owner_connection: Connection
) -> None:
    parent = await parent_running(contenders)
    child, first = child_of(parent, 1)
    second = replace(first, sequence=2)
    twin = replace(child, parent=ParentLink(parent.execution_id, 2, 1))  # the same child, seq 2
    await contenders.ensure(child)
    start = asyncio.Event()

    async def attempt(
        index: int, record: ExecutionRecord, delegation: object
    ) -> bool | BaseException:
        await start.wait()
        try:
            return await contenders[index].create_child(record, delegation)  # type: ignore[arg-type]
        except ExecutionIdConflictError as error:
            return error

    tasks = [
        asyncio.ensure_future(attempt(0, child, first)),
        asyncio.ensure_future(attempt(1, twin, second)),
    ]
    start.set()
    results = await asyncio.gather(*tasks)
    assert sorted(type(r).__name__ for r in results) == ["ExecutionIdConflictError", "bool"]
    assert count(owner_connection, "SELECT count(*) FROM run_core.agent_delegations") == 1
    assert count(owner_connection, "SELECT count(*) FROM run_core.agent_executions") == 2


async def test_a_parent_that_ends_while_children_start_leaves_no_orphan_link(
    contenders: Contenders, owner_connection: Connection
) -> None:
    parent = await parent_running(contenders)
    pairs = [child_of(parent, sequence) for sequence in range(1, CONTENDERS)]
    for child, _ in pairs:
        await contenders.ensure(child)
    start = asyncio.Event()

    async def attempt(index: int) -> bool:
        await start.wait()
        child, delegation = pairs[index]
        return await contenders[index].create_child(child, delegation)

    async def finish() -> bool:
        await start.wait()
        return await contenders[-1].record_finished(parent.execution_id, completed(T0))

    tasks = [asyncio.ensure_future(attempt(i)) for i in range(len(pairs))]
    closing = asyncio.ensure_future(finish())
    start.set()
    accepted = await asyncio.gather(*tasks)
    assert await closing is True

    links = count(owner_connection, "SELECT count(*) FROM run_core.agent_delegations")
    children = count(owner_connection, "SELECT count(*) FROM run_core.agent_executions") - 1
    assert links == children == sum(accepted)  # an accepted child has a link; a refused one none


async def test_no_transaction_is_open_while_a_child_runs(
    pg_settings: IntegrationTestDatabaseSettings,
    clean_tables: None,
    app_engine: Engine,
    owner_connection: Connection,
) -> None:
    """A supervisor delegates to a child held open on an event: no database session has a
    transaction open, and the child's RUNNING record and started link are already committed."""
    handlers = Handlers()
    app = create_app(settings_for(pg_settings), python_handlers=handlers.registry())
    container = app.state.container
    try:
        leaf_body = body("gated-leaf", "specialist", "python", handler="gated")
        boss_body = workflow_supervisor("gated-boss", "gated-leaf")
        ids = {}
        for payload in (leaf_body, boss_body):
            config = payload["config"]
            command = RegisterAgentCommand(
                payload["key"],
                payload["runtime_type"],
                AgentRole(payload["role"]),
                AgentConfigInput(
                    display_name=config["display_name"],
                    description="",
                    input_schema=config["input_schema"],
                    output_schema=config["output_schema"],
                    runtime_config=config["runtime_config"],
                    delegates=tuple(AgentRef(**pin) for pin in config.get("delegates", [])),
                ),
            )
            agent_id = (await container.registry.register(command)).agent.agent_id
            await container.registry.publish(agent_id, 1, expected_revision=1)
            ids[payload["key"]] = agent_id
        run = asyncio.ensure_future(
            container.executor.execute(
                ids["gated-boss"], None, {"metric": "x"}, correlation_id="delegation-no-tx-01"
            )
        )
        await asyncio.wait_for(handlers.entry("gated-leaf").wait(), 15)

        def observe() -> tuple[list[tuple[str, ...]], list[str], list[str]]:
            with app_engine.connect() as probe:
                open_transactions = probe.execute(
                    text(
                        "SELECT state, application_name FROM pg_stat_activity "
                        "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                        "AND usename = current_user AND xact_start IS NOT NULL"
                    )
                ).all()
            statuses = owner_connection.execute(
                text("SELECT status FROM run_core.agent_executions ORDER BY started_at")
            ).scalars().all()  # fmt: skip
            links = owner_connection.execute(
                text("SELECT state FROM run_core.agent_delegations")
            ).scalars().all()  # fmt: skip
            owner_connection.rollback()
            return [tuple(r) for r in open_transactions], list(statuses), list(links)

        open_transactions, statuses, links = await asyncio.to_thread(observe)
        assert open_transactions == []  # no transaction and so no lock while the child's code runs
        assert statuses == ["running", "running"]  # parent and child, both already committed
        assert links == ["started"]  # the start mark was committed before the handler ran

        handlers.gate("gated-leaf").set()
        report = await asyncio.wait_for(run, 15)
        assert report.output == {"answer": {"metric": "x"}}
        _, statuses, links = await asyncio.to_thread(observe)
        assert (statuses, links) == (["completed", "completed"], ["resolved"])
    finally:
        handlers.gate("gated-leaf").set()
        await container.aclose()
