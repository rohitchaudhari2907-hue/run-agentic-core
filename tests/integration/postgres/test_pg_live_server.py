"""LIVE-PROCESS evidence: the real launcher, a real socket, real HTTP, real PostgreSQL.

``python -m run_agentic serve`` is started as a separate OS process on 127.0.0.1, configured only
through environment variables for the **test application role** on ``run_agentic_test`` (its
working directory is empty, so no ``.env`` is read). Nothing in this file uses TestClient or fakes.
"""

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.live_server import LiveServer, http, server_environment

API = "/api/v1"
CORRELATION = "live-corr-0001"
# uvicorn finishes its graceful shutdown and then re-raises the signal it was stopped with. On
# Windows (Ctrl+Break) the C runtime turns that into exit code 3; elsewhere it is a clean 0.
SIGNAL_EXIT_CODE = 3 if sys.platform == "win32" else 0


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    path = tmp_path / "cwd"
    path.mkdir()
    return path


@pytest.fixture
def servers() -> Iterator[list[LiveServer]]:
    started: list[LiveServer] = []
    yield started
    for server in started:
        server.kill()  # only processes this test started, and only if still running


def launch(
    servers: list[LiveServer],
    pg: IntegrationTestDatabaseSettings,
    workdir: Path,
    name: str,
    **env: str | None,
) -> LiveServer:
    server = LiveServer(server_environment(pg, **env), workdir, name)
    servers.append(server)
    return server.start()


def mock_agent() -> dict[str, Any]:
    schema = {"type": "object"}
    return {
        "key": "live-mock-agent",
        "runtime_type": "mock",
        "role": "standalone",
        "config": {
            "display_name": "Live mock",
            "description": "registered over HTTP",
            "input_schema": schema,
            "output_schema": schema,
            "runtime_config": {},
            "execution": {},
        },
    }


def test_register_execute_restart_and_read_back_over_real_http(
    pg_settings: IntegrationTestDatabaseSettings,
    clean_tables: None,
    owner_connection: Connection,
    workdir: Path,
    servers: list[LiveServer],
) -> None:
    password = pg_settings.app_password.get_secret_value()

    # --- process 1: register, publish, execute, read the history -------------------------------
    first = launch(servers, pg_settings, workdir, "first")
    first.wait_until_ready()
    status, live, _ = http("GET", f"{first.base}{API}/health")
    assert (status, live["status"]) == (200, "ok")
    status, ready, _ = http("GET", f"{first.base}{API}/health/ready")
    assert (status, ready["checks"]) == (
        200,
        {"repository": "ok", "database": "ok", "schema": "ok"},
    )

    status, created, _ = http("POST", f"{first.base}{API}/agents", mock_agent())
    assert status == 201, created
    agent_id = created["agent"]["id"]
    version_id = created["version"]["version_id"]
    status, published, _ = http(
        "POST",
        f"{first.base}{API}/agents/{agent_id}/versions/1/publish",
        {"expected_revision": created["version"]["revision"]},
    )
    assert status == 200, published
    status, executed, headers = http(
        "POST",
        f"{first.base}{API}/agents/{agent_id}/execute",
        {"input": {"question": "live"}},
        {"X-Correlation-ID": CORRELATION},
    )
    assert status == 200, executed
    execution_id = executed["execution_id"]
    assert (executed["version"], executed["version_id"]) == (1, version_id)
    assert executed["correlation_id"] == CORRELATION == headers["x-correlation-id"]

    status, record, _ = http("GET", f"{first.base}{API}/executions/{execution_id}")
    assert status == 200
    assert record["status"] == "completed"
    assert (record["agent_id"], record["version"], record["version_id"]) == (
        agent_id,
        1,
        version_id,
    )
    assert record["correlation_id"] == CORRELATION

    # the legacy M1 mock endpoint stays outside the history
    status, _, _ = http("POST", f"{first.base}{API}/agents/mock/execute", {"message": "legacy"})
    assert status == 200
    _, listing, _ = http("GET", f"{first.base}{API}/executions")
    assert [i["execution_id"] for i in listing["items"]] == [execution_id]
    assert listing["total"] == 1

    # the data is in PostgreSQL, owned by the exact version that ran
    stored = owner_connection.execute(
        text("SELECT version_id, agent_version, status FROM run_core.agent_executions")
    ).all()
    owner_connection.rollback()
    assert [(str(r[0]), r[1], r[2]) for r in stored] == [(version_id, 1, "completed")]

    code, graceful = first.stop()
    assert graceful, "the server had to be killed"
    assert code == SIGNAL_EXIT_CODE
    assert "application stopped" in first.log_text()  # the lifespan shutdown ran to completion
    assert http_is_down(first.base)

    # --- process 2: a fresh process sees the same agent, version and execution ------------------
    second = launch(servers, pg_settings, workdir, "second")
    second.wait_until_ready()
    status, agent, _ = http("GET", f"{second.base}{API}/agents/{agent_id}")
    assert (status, agent["key"], agent["default_version"]) == (200, "live-mock-agent", 1)
    status, version, _ = http("GET", f"{second.base}{API}/agents/{agent_id}/versions/1")
    assert (status, version["version_id"], version["status"]) == (200, version_id, "published")
    status, again, _ = http("GET", f"{second.base}{API}/executions/{execution_id}")
    assert status == 200
    assert again == record  # identical, field for field
    assert (again["version_id"], again["version"]) == (executed["version_id"], executed["version"])
    status, listing, _ = http("GET", f"{second.base}{API}/executions?agent_id={agent_id}&version=1")
    assert listing["total"] == 1

    code, graceful = second.stop()
    assert (code, graceful) == (SIGNAL_EXIT_CODE, True)

    # --- the process output is sanitised -------------------------------------------------------
    for server in (first, second):
        output = server.log_text()
        assert "application stopped" in output
        assert "startup failed" not in output
        for secret in (password, pg_settings.app_user, pg_settings.name):
            assert secret not in output


def http_is_down(base: str) -> bool:
    try:
        http("GET", f"{base}{API}/health")
    except OSError:
        return True
    return False


@pytest.mark.parametrize(
    ("env", "reason"),
    [
        pytest.param(
            {"database_password": "wrong-password-for-test"}, "DATABASE_AUTH_FAILED", id="auth"
        ),
        pytest.param({"database_port": "1"}, "DATABASE_UNAVAILABLE", id="unreachable"),
    ],
)
def test_the_live_process_refuses_to_start_with_a_sanitised_reason(
    pg_settings: IntegrationTestDatabaseSettings,
    clean_tables: None,
    workdir: Path,
    servers: list[LiveServer],
    env: dict[str, str],
    reason: str,
) -> None:
    server = launch(servers, pg_settings, workdir, "refused", **env)
    assert server.wait_for_exit() != 0  # it exits instead of serving or falling back to memory
    output = server.log_text()
    assert f'"reason": "{reason}"' in output
    for secret in (
        pg_settings.app_password.get_secret_value(),
        pg_settings.app_user,
        pg_settings.name,
    ):
        assert secret not in output


def test_the_live_process_serves_an_incompatible_schema_never(
    pg_settings: IntegrationTestDatabaseSettings,
    clean_tables: None,
    owner_connection: Connection,
    workdir: Path,
    servers: list[LiveServer],
) -> None:
    owner_connection.execute(text("UPDATE run_core.alembic_version SET version_num = '0003'"))
    owner_connection.commit()
    try:
        server = launch(servers, pg_settings, workdir, "schema")
        assert server.wait_for_exit() != 0
        assert '"reason": "DATABASE_SCHEMA_INCOMPATIBLE"' in server.log_text()
    finally:
        owner_connection.rollback()
        owner_connection.execute(text("UPDATE run_core.alembic_version SET version_num = '0002'"))
        owner_connection.commit()


def test_the_operator_command_runs_as_a_separate_process(
    pg_settings: IntegrationTestDatabaseSettings,
    pg_config: Any,
    clean_tables: None,
    owner_connection: Connection,
    workdir: Path,
) -> None:
    from test_pg_application import seed_stale

    seed_stale(pg_config, overdue_seconds=3600, count=2)
    env = server_environment(pg_settings)

    def run(*args: str) -> str:
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "run_agentic", "reconcile-executions", *args],
            env=env, cwd=workdir, capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        return done.stdout

    assert "dry run: 2 stale" in run("--dry-run", "--grace-seconds", "60")
    assert "marked 2 stale" in run("--grace-seconds", "60")
    assert "marked 0 stale" in run("--grace-seconds", "60")
    statuses = (
        owner_connection.execute(text("SELECT status FROM run_core.agent_executions"))
        .scalars()
        .all()
    )
    owner_connection.rollback()
    assert statuses == ["interrupted", "interrupted"]
