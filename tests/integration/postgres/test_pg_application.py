"""The FastAPI application wired to both PostgreSQL repositories (Starlette ``TestClient``).

These tests run the real application object in-process against the disposable test database as the
application role. They are **not** live-server evidence (see ``test_pg_live_server.py``). Outages
are produced with a real TCP proxy (no driver or database is faked); privilege and schema
conditions are produced by really changing the disposable database and restoring it afterwards.
"""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, event, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.executions import make_record
from support.pg_concurrency import count_sessions
from support.pg_history import ensure_parents
from support.postgres import run_async
from support.tcp_proxy import TcpProxy

from run_agentic.api.container import PersistenceBundle
from run_agentic.core.config import Settings
from run_agentic.domain.errors import StartupFailedError
from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.execution_history import PostgresExecutionHistoryRepository
from run_agentic.infrastructure.postgres.startup import (
    PostgresReadinessProbe,
    verify_database_startup,
)
from run_agentic.loops import selector_loop_factory
from run_agentic.main import create_app

BASE = "/api/v1"
APP_NAME = "run-agentic-core"  # the application_name the application's engine uses


def settings_for(
    pg: IntegrationTestDatabaseSettings,
    *,
    host: str | None = None,
    port: int | None = None,
    **extra: Any,
) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "log_format": "console",
        "repository_backend": "postgresql",
        "database_host": host or pg.host,
        "database_port": port or pg.port,
        "database_name": pg.name,
        "database_user": pg.app_user,
        "database_password": pg.app_password.get_secret_value(),
        "database_connect_timeout_seconds": 2,
        "database_pool_timeout_seconds": 3,
        "readiness_timeout_seconds": 1.0,
    }
    return Settings(_env_file=None, **{**values, **extra})


@contextmanager
def serving(settings: Settings) -> Iterator[TestClient]:
    app = create_app(settings)
    with TestClient(
        app, raise_server_exceptions=False, backend_options={"loop_factory": selector_loop_factory}
    ) as client:
        yield client


def mock_agent_body(key: str = "pg-mock-agent") -> dict[str, Any]:
    schema = {"type": "object"}
    return {
        "key": key,
        "runtime_type": "mock",
        "role": "standalone",
        "config": {
            "display_name": "PG mock",
            "description": "d",
            "input_schema": schema,
            "output_schema": schema,
            "runtime_config": {},
            "execution": {},
        },
    }


def register_and_publish(client: TestClient, key: str = "pg-mock-agent") -> dict[str, Any]:
    created = client.post(f"{BASE}/agents", json=mock_agent_body(key))
    assert created.status_code == 201, created.text
    data = created.json()
    published = client.post(
        f"{BASE}/agents/{data['agent']['id']}/versions/1/publish",
        json={"expected_revision": data["version"]["revision"]},
    )
    assert published.status_code == 200, published.text
    return data


def execute(client: TestClient, agent_id: str, **extra: Any) -> dict[str, Any]:
    response = client.post(
        f"{BASE}/agents/{agent_id}/execute",
        json={"input": {"q": 1}, **extra},
        headers={"X-Correlation-ID": "corr-app-test-1"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def seed_stale(pg_config: PostgresConfig, *, overdue_seconds: float, count: int = 1) -> list[UUID]:
    """Insert RUNNING records whose deadline passed ``overdue_seconds`` ago (test app role)."""

    async def seed() -> list[UUID]:
        database = PostgresDatabase(replace(pg_config, application_name="seed"))
        try:
            history = PostgresExecutionHistoryRepository(database)
            ids = []
            now = datetime.now(UTC)
            for _ in range(count):
                record = make_record(
                    started_at=now - timedelta(seconds=overdue_seconds + 30), deadline_seconds=30
                )
                await ensure_parents(database, record)
                await history.record_started(record)
                ids.append(record.execution_id)
            return ids
        finally:
            await database.aclose()

    return run_async(seed())


def status_of(connection: Connection, execution_id: UUID) -> str:
    value = connection.execute(
        text("SELECT status FROM run_core.agent_executions WHERE execution_id = :i"),
        {"i": execution_id},
    ).scalar_one()
    connection.rollback()
    return str(value)


# --- backend selection and the normal request path -----------------------------------------------


def test_the_application_serves_the_whole_flow_from_postgresql(
    pg_settings: IntegrationTestDatabaseSettings, clean_tables: None, owner_connection: Connection
) -> None:
    settings = settings_for(pg_settings)
    with serving(settings) as client:
        container = client.app.state.container  # type: ignore[attr-defined]
        assert isinstance(container.repository, PostgresAgentRepository)
        assert isinstance(container.persistence.history, PostgresExecutionHistoryRepository)
        created = register_and_publish(client)
        agent_id = created["agent"]["id"]
        ran = execute(client, agent_id)
        assert ran["version_id"] == created["version"]["version_id"]
        record = client.get(f"{BASE}/executions/{ran['execution_id']}").json()
        assert (record["status"], record["version"], record["agent_key"]) == (
            "completed",
            1,
            "pg-mock-agent",
        )
        assert record["version_id"] == ran["version_id"]
        assert record["correlation_id"] == "corr-app-test-1"
        listed = client.get(f"{BASE}/executions", params={"agent_id": agent_id}).json()
        assert [i["execution_id"] for i in listed["items"]] == [ran["execution_id"]]
        # the rows really are in PostgreSQL (not in a memory repository)
        stored = owner_connection.execute(
            text("SELECT count(*) FROM run_core.agent_executions")
        ).scalar_one()
        owner_connection.rollback()
        assert stored == 1


def test_the_legacy_m1_mock_endpoint_stays_unrecorded(
    pg_settings: IntegrationTestDatabaseSettings, clean_tables: None
) -> None:
    with serving(settings_for(pg_settings)) as client:
        before = client.get(f"{BASE}/executions").json()["total"]
        response = client.post(f"{BASE}/agents/mock/execute", json={"message": "hello"})
        assert response.status_code == 200, response.text
        assert client.get(f"{BASE}/executions").json()["total"] == before == 0


def test_data_survives_a_restart_of_the_application(
    pg_settings: IntegrationTestDatabaseSettings, clean_tables: None
) -> None:
    with serving(settings_for(pg_settings)) as first:
        created = register_and_publish(first)
        ran = execute(first, created["agent"]["id"])
    with serving(settings_for(pg_settings)) as second:  # a new application object and engine
        agent = second.get(f"{BASE}/agents/{created['agent']['id']}").json()
        assert agent["key"] == "pg-mock-agent"
        assert (
            second.get(f"{BASE}/executions/{ran['execution_id']}").json()["status"] == "completed"
        )


def test_shutdown_releases_every_connection(
    pg_settings: IntegrationTestDatabaseSettings, clean_tables: None, app_engine: Engine
) -> None:
    with serving(settings_for(pg_settings)) as client:
        register_and_publish(client)
        assert count_sessions(app_engine, [APP_NAME]) >= 1
        executor = client.app.state.container.validation_executor  # type: ignore[attr-defined]
    assert executor.closed
    assert count_sessions(app_engine, [APP_NAME]) == 0


# --- startup checks ------------------------------------------------------------------------------


def start_expecting(settings: Settings) -> StartupFailedError:
    app = create_app(settings)
    with pytest.raises(StartupFailedError) as excinfo:
        TestClient(app, backend_options={"loop_factory": selector_loop_factory}).__enter__()
    assert excinfo.value.__cause__ is None
    assert app.state.container.validation_executor.closed  # partial startup was cleaned up
    return excinfo.value


def test_wrong_password_is_reported_as_auth_failed_without_leaking(
    pg_settings: IntegrationTestDatabaseSettings,
    clean_tables: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    password = pg_settings.app_password.get_secret_value()
    settings = settings_for(pg_settings, database_password=password + "x")
    with caplog.at_level(logging.DEBUG):
        error = start_expecting(settings)
    assert error.reason == "DATABASE_AUTH_FAILED"
    surfaced = f"{error!s} {error!r} {caplog.text}"
    for secret in (password, pg_settings.app_user, pg_settings.name):
        assert secret not in surfaced


def test_unreachable_database_is_reported_as_unavailable(
    pg_settings: IntegrationTestDatabaseSettings, clean_tables: None
) -> None:
    assert start_expecting(settings_for(pg_settings, port=1)).reason == "DATABASE_UNAVAILABLE"


@contextmanager
def altered_revision(connection: Connection, statement: str, restore: str) -> Iterator[None]:
    connection.execute(text(statement))
    connection.commit()
    try:
        yield
    finally:
        connection.rollback()
        connection.execute(text(restore))
        connection.commit()


@pytest.mark.parametrize(
    ("statement", "restore", "reason"),
    [
        pytest.param(
            "UPDATE run_core.alembic_version SET version_num = '0005'",
            "UPDATE run_core.alembic_version SET version_num = '0004'",
            "DATABASE_SCHEMA_INCOMPATIBLE",
            id="newer-schema",
        ),
        pytest.param(
            "UPDATE run_core.alembic_version SET version_num = '0002'",
            "UPDATE run_core.alembic_version SET version_num = '0004'",
            "DATABASE_SCHEMA_INCOMPATIBLE",
            id="old-schema-needs-the-0004-migration",
        ),
        pytest.param(
            "UPDATE run_core.alembic_version SET version_num = '0000'",
            "UPDATE run_core.alembic_version SET version_num = '0004'",
            "DATABASE_SCHEMA_INCOMPATIBLE",
            id="older-schema",
        ),
        pytest.param(
            "DELETE FROM run_core.alembic_version",
            "INSERT INTO run_core.alembic_version (version_num) VALUES ('0004')",
            "DATABASE_SCHEMA_MISSING",
            id="no-revision-row",
        ),
        pytest.param(
            "ALTER TABLE run_core.alembic_version RENAME TO alembic_version_hidden",
            "ALTER TABLE run_core.alembic_version_hidden RENAME TO alembic_version",
            "DATABASE_SCHEMA_MISSING",
            id="no-version-table",
        ),
    ],
)
def test_incompatible_schema_refuses_startup_and_runs_no_recovery(
    pg_settings: IntegrationTestDatabaseSettings,
    pg_config: PostgresConfig,
    clean_tables: None,
    owner_connection: Connection,
    statement: str,
    restore: str,
    reason: str,
) -> None:
    (stale,) = seed_stale(pg_config, overdue_seconds=3600)
    with altered_revision(owner_connection, statement, restore):
        assert start_expecting(settings_for(pg_settings)).reason == reason
    # verification precedes recovery: the stale record was not touched
    assert status_of(owner_connection, stale) == "running"


def test_an_overprivileged_runtime_role_is_refused(
    pg_settings: IntegrationTestDatabaseSettings,
    pg_config: PostgresConfig,
    target: Any,
    owner_connection: Connection,
) -> None:
    """Real evidence: the connection acts as the schema/database *owner* role (via ``SET ROLE``
    on the test migrator login), which can CREATE in the schema and database."""

    async def verify() -> None:
        config = replace(
            pg_config,
            user=pg_settings.migrator_user,
            password=pg_settings.migrator_password.get_secret_value(),
        )
        database = PostgresDatabase(config)

        def become_owner(dbapi_connection: Any, record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute(f'SET ROLE "{target.owner_role}"')
            cursor.close()

        event.listen(database.engine.sync_engine, "connect", become_owner)
        try:
            await verify_database_startup(database, timeout_seconds=10)
        finally:
            await database.aclose()

    with pytest.raises(StartupFailedError) as excinfo:
        run_async(verify())
    assert excinfo.value.reason == "DATABASE_ROLE_TOO_PRIVILEGED"


def test_the_runtime_role_passes_the_startup_checks(
    pg_config: PostgresConfig, clean_tables: None
) -> None:
    async def verify() -> None:
        database = PostgresDatabase(pg_config)
        try:
            await verify_database_startup(database, timeout_seconds=10)
        finally:
            await database.aclose()

    run_async(verify())  # no exception: not a superuser, no CREATE anywhere, revision 0004


def test_startup_reconciles_only_after_verification_and_uses_the_grace_period(
    pg_settings: IntegrationTestDatabaseSettings,
    pg_config: PostgresConfig,
    clean_tables: None,
    owner_connection: Connection,
) -> None:
    long_gone, recent = (
        seed_stale(pg_config, overdue_seconds=3600)[0],
        seed_stale(pg_config, overdue_seconds=100)[0],  # inside the 300 s default grace
    )
    with serving(settings_for(pg_settings)):
        pass
    assert status_of(owner_connection, long_gone) == "interrupted"
    assert status_of(owner_connection, recent) == "running"


# --- liveness and readiness through a real outage ------------------------------------------------


@pytest.fixture
def proxy(pg_settings: IntegrationTestDatabaseSettings) -> Iterator[TcpProxy]:
    forwarder = TcpProxy(pg_settings.host, pg_settings.port)
    yield forwarder
    forwarder.stop()


@pytest.mark.usefixtures("clean_tables")
def test_a_silent_network_partition_fails_startup_within_the_connect_timeout(
    pg_settings: IntegrationTestDatabaseSettings, proxy: TcpProxy
) -> None:
    proxy.blackhole()  # accepts connections and never answers
    started = time.monotonic()
    error = start_expecting(settings_for(pg_settings, host="127.0.0.1", port=proxy.port))
    assert error.reason == "DATABASE_UNAVAILABLE"
    assert time.monotonic() - started < 10  # bounded by the 2 s connect timeout, not forever


@pytest.mark.usefixtures("clean_tables")
def test_the_overall_startup_timeout_bounds_startup_and_cleans_up(
    pg_settings: IntegrationTestDatabaseSettings,
    pg_config: PostgresConfig,
    proxy: TcpProxy,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The driver's own connect timeout is set far longer (30 s) than the startup bound (0.5 s),
    so only the overall bound can end the attempt. The silent partition is a real network fault."""
    proxy.blackhole()
    config = replace(
        pg_config, host="127.0.0.1", port=proxy.port, connect_timeout_seconds=30,
        application_name="startup-timeout",
    )  # fmt: skip
    database = PostgresDatabase(config)
    closed: list[bool] = []

    async def verify() -> None:
        await verify_database_startup(database, timeout_seconds=0.5)

    async def release() -> None:
        await database.aclose()
        closed.append(True)

    bundle = PersistenceBundle(
        repository=PostgresAgentRepository(database),
        history=PostgresExecutionHistoryRepository(database),
        readiness=PostgresReadinessProbe(database),
        verify_startup=verify,
        aclose=release,
    )
    app = create_app(settings_for(pg_settings), persistence=bundle)
    started = time.monotonic()
    with caplog.at_level(logging.DEBUG), pytest.raises(StartupFailedError) as excinfo:
        TestClient(app, backend_options={"loop_factory": selector_loop_factory}).__enter__()
    elapsed = time.monotonic() - started
    assert excinfo.value.reason == "DATABASE_UNAVAILABLE"
    assert elapsed < 5  # bounded by 0.5 s, not by the 30 s connect timeout
    assert excinfo.value.__cause__ is None
    surfaced = f"{excinfo.value!s} {excinfo.value!r} {caplog.text}"
    for secret in (
        pg_settings.app_password.get_secret_value(),
        pg_settings.app_user,
        pg_settings.name,
        str(proxy.port),
    ):
        assert secret not in surfaced
    assert [r.reason for r in caplog.records if getattr(r, "reason", None)] == [
        "DATABASE_UNAVAILABLE"
    ]
    # resources released: validation executor stopped, engine disposed, nothing checked out
    assert app.state.container.validation_executor.closed
    assert closed == [True]
    assert database.engine.sync_engine.pool.checkedout() == 0


def assert_not_ready(client: TestClient, *, within: float) -> dict[str, Any]:
    started = time.monotonic()
    response = client.get(f"{BASE}/health/ready")
    elapsed = time.monotonic() - started
    assert response.status_code == 503, response.text
    assert elapsed < within, elapsed
    payload = response.json()
    assert set(payload) == {"error"}
    assert payload["error"]["code"] == "NOT_READY"
    assert payload["error"]["correlation_id"] == response.headers["X-Correlation-ID"]
    return payload["error"]


@pytest.mark.parametrize("outage", ["drop", "blackhole"])
def test_liveness_stays_up_and_readiness_reports_and_recovers_from_an_outage(
    pg_settings: IntegrationTestDatabaseSettings,
    clean_tables: None,
    proxy: TcpProxy,
    outage: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = settings_for(pg_settings, host="127.0.0.1", port=proxy.port)  # timeout 1.0 s
    with serving(settings) as client, caplog.at_level(logging.DEBUG):
        ready = client.get(f"{BASE}/health/ready")
        assert ready.status_code == 200
        assert ready.json()["checks"] == {"repository": "ok", "database": "ok", "schema": "ok"}

        getattr(proxy, outage)()  # the database becomes unreachable while the process is healthy
        started = time.monotonic()
        live = client.get(f"{BASE}/health")
        assert live.status_code == 200
        assert live.json()["status"] == "ok"
        assert time.monotonic() - started < 1.0  # liveness never touches the database

        error = assert_not_ready(client, within=settings.readiness_timeout_seconds + 1.0)
        assert {d["loc"][0] for d in error["details"]} <= {
            "database",
            "readiness",
            "repository",
            "schema",
        }
        surfaced = f"{error} {caplog.text}"
        for secret in (
            pg_settings.app_password.get_secret_value(),
            pg_settings.app_user,
            pg_settings.name,
        ):
            assert secret not in surfaced
        assert client.get(f"{BASE}/health").status_code == 200  # still alive after the failed probe

        proxy.allow()  # connectivity returns
        deadline = time.monotonic() + 15
        recovered = client.get(f"{BASE}/health/ready")
        while recovered.status_code != 200 and time.monotonic() < deadline:
            time.sleep(0.25)
            recovered = client.get(f"{BASE}/health/ready")
        assert recovered.status_code == 200, recovered.text
        assert register_and_publish(client)["agent"]["key"] == "pg-mock-agent"  # and it works


def test_readiness_reports_an_incompatible_schema_while_the_service_stays_live(
    pg_settings: IntegrationTestDatabaseSettings,
    clean_tables: None,
    owner_connection: Connection,
) -> None:
    with serving(settings_for(pg_settings)) as client:
        with altered_revision(
            owner_connection,
            "UPDATE run_core.alembic_version SET version_num = '0002'",
            "UPDATE run_core.alembic_version SET version_num = '0004'",
        ):
            error = assert_not_ready(client, within=3.0)
            assert [(d["loc"][0], d["msg"]) for d in error["details"]] == [
                ("repository", "unavailable"),
                ("schema", "schema_incompatible"),
            ]
            assert client.get(f"{BASE}/health").status_code == 200
        assert client.get(f"{BASE}/health/ready").status_code == 200


def test_the_terminal_write_is_stored_before_shutdown_completes(
    pg_settings: IntegrationTestDatabaseSettings, clean_tables: None, owner_connection: Connection
) -> None:
    with serving(settings_for(pg_settings)) as client:
        ran = execute(client, register_and_publish(client)["agent"]["id"])
    row = owner_connection.execute(
        text("SELECT status FROM run_core.agent_executions WHERE execution_id = :i"),
        {"i": UUID(ran["execution_id"])},
    ).scalar_one()
    owner_connection.rollback()
    assert row == "completed"
