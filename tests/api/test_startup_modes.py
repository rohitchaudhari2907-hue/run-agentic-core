"""Backend selection at startup: memory works without credentials; PostgreSQL never degrades."""

import logging

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from run_agentic.core.config import Settings
from run_agentic.domain.errors import StartupFailedError
from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository
from run_agentic.infrastructure.postgres.execution_history import PostgresExecutionHistoryRepository
from run_agentic.loops import selector_loop_factory
from run_agentic.main import create_app

PASSWORD = "Zq9!t3st/p@ss:w\"rd'%20\\x"


def test_memory_mode_starts_and_serves_without_any_database_credentials(
    client: TestClient,
) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    created = client.get("/api/v1/agents")
    assert created.status_code == 200


def test_production_refuses_to_start_in_memory_mode() -> None:
    """D12: the in-memory repository is never accepted for production."""
    with pytest.raises(ValidationError, match="postgresql"):
        create_app(Settings(_env_file=None, environment="production"))


def test_non_production_memory_mode_does_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(Settings(_env_file=None, environment="test"))
    with caplog.at_level(logging.WARNING), TestClient(app):
        pass
    assert "not durable" not in caplog.text


def postgres_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "repository_backend": "postgresql",
        "database_name": "run_agentic_db",
        "database_user": "run_agentic_app",
        "database_password": PASSWORD,
        "database_port": 1,  # nothing listens here: any attempt to connect fails fast
        "database_connect_timeout_seconds": 2,
        "readiness_timeout_seconds": 1.0,
    }
    return Settings(_env_file=None, **{**values, **overrides})  # type: ignore[arg-type]


def test_postgresql_mode_wires_both_postgres_repositories_on_one_database() -> None:
    """Injected failures only: nothing is reachable, and creating the app must not connect."""
    app = create_app(postgres_settings())
    container = app.state.container
    assert isinstance(container.repository, PostgresAgentRepository)
    assert isinstance(container.persistence.history, PostgresExecutionHistoryRepository)
    assert container.repository._db is container.persistence.history._db
    assert container.persistence.verify_startup is not None


def test_unreachable_database_fails_startup_with_a_sanitised_reason_and_never_uses_memory(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = create_app(postgres_settings())
    with caplog.at_level(logging.DEBUG), pytest.raises(StartupFailedError) as excinfo:
        TestClient(app, backend_options={"loop_factory": selector_loop_factory}).__enter__()
    assert excinfo.value.reason == "DATABASE_UNAVAILABLE"
    assert excinfo.value.__cause__ is None
    surfaced = f"{excinfo.value!s} {excinfo.value!r} {caplog.text}"
    for secret in (PASSWORD, "run_agentic_app", "run_agentic_db", "127.0.0.1"):
        assert secret not in surfaced
    assert [r.reason for r in caplog.records if getattr(r, "reason", None)] == [
        "DATABASE_UNAVAILABLE"
    ]
    # resources were released even though startup failed part-way
    assert app.state.container.validation_executor.closed
