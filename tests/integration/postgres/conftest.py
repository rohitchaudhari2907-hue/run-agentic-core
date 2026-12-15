"""Fixtures for tests that run against the real, disposable PostgreSQL test database.

Everything here is marked ``postgres`` automatically. Without a configured test database the tests
are **skipped with an explicit reason** (a skip is not a verification); ``--require-postgres`` turns
that into a failure. Credentials come from ``IntegrationTestDatabaseSettings`` (``.env.test`` or
``RUN_AGENTIC_TEST_DB_*`` variables) and are never printed.

The settings are captured when this module is imported, i.e. before the autouse fixture in
``tests/conftest.py`` strips ``RUN_AGENTIC_*`` variables from the process environment.
"""

from collections.abc import AsyncIterator, Iterator, Mapping

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import Connection, Engine, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.pg_history import HistoryWithFixtures
from support.postgres import alembic_config, migration_target, selector_loop_factory, sync_engine

from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.disposable_guard import ensure_destructive_allowed
from run_agentic.infrastructure.postgres.execution_history import PostgresExecutionHistoryRepository
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

try:
    _SETTINGS: IntegrationTestDatabaseSettings | None = IntegrationTestDatabaseSettings()  # type: ignore[call-arg]
    _SETTINGS_PROBLEM: str | None = None
except ValidationError as exc:  # field names only; values are never included
    _SETTINGS = None
    _fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
    _SETTINGS_PROBLEM = "invalid or missing test database settings: " + ", ".join(_fields)

_NOT_REACHABLE = "the disposable test database is not reachable"


def pytest_asyncio_loop_factories(config: pytest.Config, item: pytest.Item) -> Mapping[str, object]:
    """psycopg's async mode needs a selector loop on Windows: use the explicit factory here."""
    return {"selector": selector_loop_factory}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/integration/postgres" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.postgres)


def _unavailable(request: pytest.FixtureRequest, reason: str) -> None:
    if request.config.getoption("--require-postgres"):
        pytest.fail(f"--require-postgres: {reason}", pytrace=False)
    pytest.skip(reason)


@pytest.fixture(scope="session")
def pg_settings(request: pytest.FixtureRequest) -> IntegrationTestDatabaseSettings:
    if _SETTINGS is None:
        _unavailable(request, _SETTINGS_PROBLEM or "test database not configured")
    assert _SETTINGS is not None
    return _SETTINGS


@pytest.fixture(scope="session")
def target(pg_settings: IntegrationTestDatabaseSettings) -> MigrationTarget:
    return migration_target(pg_settings)


@pytest.fixture(scope="session")
def alembic_cfg(target: MigrationTarget) -> Config:
    return alembic_config(target)


@pytest.fixture(scope="session")
def migrator_engine(
    request: pytest.FixtureRequest, pg_settings: IntegrationTestDatabaseSettings
) -> Iterator[Engine]:
    engine = sync_engine(pg_settings, role="migrator")
    reachable = True
    try:
        with engine.connect() as probe:
            probe.execute(text("SELECT 1"))
    except Exception:
        reachable = False
    if not reachable:  # outside the except block, so no exception chain reaches the report
        engine.dispose()
        _unavailable(request, _NOT_REACHABLE)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def app_engine(
    request: pytest.FixtureRequest,
    pg_settings: IntegrationTestDatabaseSettings,
    migrator_engine: Engine,
) -> Iterator[Engine]:
    engine = sync_engine(pg_settings, role="app")
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def disposable_guard(migrator_engine: Engine, target: MigrationTarget) -> None:
    """Database name, login role and disposable marker must agree before anything destructive."""
    with migrator_engine.connect() as connection:
        ensure_destructive_allowed(connection, target)


@pytest.fixture(scope="session")
def schema_at_head(
    disposable_guard: None,
    alembic_cfg: Config,
) -> None:
    command.upgrade(alembic_cfg, "head")


@pytest.fixture
def owner_connection(
    migrator_engine: Engine, target: MigrationTarget, disposable_guard: None
) -> Iterator[Connection]:
    """Migrator login acting as the owner role (SET ROLE), guard already verified."""
    with migrator_engine.connect() as connection:
        connection.exec_driver_sql(f'SET ROLE "{target.owner_role}"')
        connection.commit()  # keep the role: a later rollback must not undo SET ROLE
        yield connection
        connection.rollback()


@pytest.fixture
def clean_tables(schema_at_head: None, owner_connection: Connection) -> Iterator[None]:
    """Empty the business tables before and after a test (owner role; the app cannot TRUNCATE)."""

    def truncate() -> None:
        owner_connection.rollback()
        owner_connection.execute(
            text(
                "TRUNCATE "
                "run_core.run_budget_reservations, run_core.workflow_checkpoints, "
                "run_core.workflow_run_executions, run_core.workflow_runs, "
                "run_core.execution_requests, run_core.agent_delegations, run_core.tool_invocations, run_core.agent_execution_attempts, "
                "run_core.agent_executions, run_core.agent_versions, run_core.agents, "
                "run_core.tool_versions, run_core.tools, "
                "run_core.prompt_versions, run_core.prompts"
            )
        )
        owner_connection.commit()

    truncate()
    yield
    truncate()


@pytest.fixture
def pg_config(pg_settings: IntegrationTestDatabaseSettings) -> PostgresConfig:
    """Runtime (application role) configuration with short timeouts suited to tests."""
    return PostgresConfig(
        host=pg_settings.host,
        port=pg_settings.port,
        database=pg_settings.name,
        user=pg_settings.app_user,
        password=pg_settings.app_password.get_secret_value(),
        pool_size=5,
        max_overflow=5,
        pool_timeout_seconds=10.0,
        connect_timeout_seconds=5,
        statement_timeout_ms=5000,
        lock_timeout_ms=2000,
        idle_in_transaction_timeout_ms=10_000,
        application_name="run-agentic-test",
    )


@pytest.fixture
async def database(
    pg_config: PostgresConfig, clean_tables: None
) -> AsyncIterator[PostgresDatabase]:
    db = PostgresDatabase(pg_config)
    yield db
    await db.aclose()


@pytest.fixture
async def repository(database: PostgresDatabase) -> PostgresAgentRepository:
    return PostgresAgentRepository(database)


@pytest.fixture
async def history_repository(database: PostgresDatabase) -> PostgresExecutionHistoryRepository:
    return PostgresExecutionHistoryRepository(database)


@pytest.fixture
async def history(
    database: PostgresDatabase, history_repository: PostgresExecutionHistoryRepository
) -> HistoryWithFixtures:
    """History adapter that first creates the real agent/version each record refers to."""
    return HistoryWithFixtures(database, history_repository)
