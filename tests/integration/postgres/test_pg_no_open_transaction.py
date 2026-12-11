"""No database transaction (and so no lock) is open while an agent runs (acceptance criterion 8).

A trusted handler is held open on an event while ``pg_stat_activity`` and the history table are
inspected from independent connections. Real PostgreSQL, application role.
"""

import asyncio
from dataclasses import replace
from uuid import UUID

from sqlalchemy import Connection, Engine, text
from support.wiring import build_stack, python_command

from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.execution_history import PostgresExecutionHistoryRepository

NAME = "no-open-tx"


async def test_no_transaction_is_open_while_the_agent_runs(
    pg_config: PostgresConfig, clean_tables: None, app_engine: Engine, owner_connection: Connection
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def gate(request: HandlerRequest) -> HandlerResult:
        started.set()
        await release.wait()
        return HandlerResult({"text": "done"})

    database = PostgresDatabase(replace(pg_config, application_name=NAME))
    try:
        stack = build_stack(
            repository=PostgresAgentRepository(database),
            history=PostgresExecutionHistoryRepository(database),
            handlers={"gate": gate},
            default_timeout=30,
        )
        agent_id = await stack.publish_new(
            python_command("gate-agent", runtime_config={"handler": "gate"})
        )
        run = asyncio.ensure_future(
            stack.executor.execute(agent_id, None, {"text": "x"}, correlation_id="corr-no-tx-001")
        )
        await asyncio.wait_for(started.wait(), 10)

        def observe() -> tuple[list[tuple[str, str]], list[str]]:
            with app_engine.connect() as probe:
                open_transactions = probe.execute(
                    text(
                        "SELECT state, application_name FROM pg_stat_activity "
                        "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                        "AND application_name = :n AND xact_start IS NOT NULL"
                    ),
                    {"n": NAME},
                ).all()
            statuses = owner_connection.execute(
                text("SELECT status FROM run_core.agent_executions WHERE agent_id = :a"),
                {"a": UUID(str(agent_id))},
            ).scalars().all()  # fmt: skip
            owner_connection.rollback()
            return [tuple(r) for r in open_transactions], list(statuses)

        open_transactions, statuses = await asyncio.to_thread(observe)
        assert open_transactions == []  # nothing open, nothing locked, while the agent is running
        assert statuses == ["running"]  # the start record is already committed and visible

        release.set()
        report = await asyncio.wait_for(run, 10)
        assert report.output == {"text": "done"}
        _, statuses = await asyncio.to_thread(observe)
        assert statuses == ["completed"]
    finally:
        release.set()
        await database.aclose()
