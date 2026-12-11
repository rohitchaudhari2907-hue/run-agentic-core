"""``python -m run_agentic reconcile-executions`` against real PostgreSQL (test database).

The command is called in-process (``cli.main``) with settings for the application role; the
live-process variant is in ``test_pg_live_server.py``.
"""

import pytest
from sqlalchemy import Connection, text
from support.database_settings import IntegrationTestDatabaseSettings
from test_pg_application import seed_stale, settings_for

from run_agentic.cli import main
from run_agentic.infrastructure.postgres.config import PostgresConfig


def statuses(connection: Connection) -> list[str]:
    rows = connection.execute(
        text("SELECT status FROM run_core.agent_executions ORDER BY execution_id")
    ).scalars()
    result = sorted(rows)
    connection.rollback()
    return result


def test_dry_run_counts_without_changing_and_the_real_run_reconciles_once(
    pg_settings: IntegrationTestDatabaseSettings,
    pg_config: PostgresConfig,
    clean_tables: None,
    owner_connection: Connection,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_stale(pg_config, overdue_seconds=3600, count=3)
    seed_stale(pg_config, overdue_seconds=-3600)  # not yet due: its deadline is in the future
    settings = settings_for(pg_settings)

    assert (
        main(["reconcile-executions", "--dry-run", "--grace-seconds", "60"], settings=settings) == 0
    )
    out = capsys.readouterr().out
    assert "dry run: 3 stale execution(s)" in out
    assert statuses(owner_connection) == ["running"] * 4  # nothing changed
    assert (
        main(["reconcile-executions", "--dry-run", "--grace-seconds", "60"], settings=settings) == 0
    )
    assert "3 stale" in capsys.readouterr().out  # counting is repeatable and still read-only
    assert statuses(owner_connection) == ["running"] * 4

    assert main(["reconcile-executions", "--grace-seconds", "60"], settings=settings) == 0
    assert "marked 3 stale execution(s) interrupted" in capsys.readouterr().out
    assert statuses(owner_connection) == ["interrupted"] * 3 + ["running"]

    assert main(["reconcile-executions", "--grace-seconds", "60"], settings=settings) == 0
    assert "marked 0 stale" in capsys.readouterr().out  # each row is reconciled exactly once


def test_operator_reconciliation_does_not_depend_on_application_startup(
    pg_settings: IntegrationTestDatabaseSettings,
    pg_config: PostgresConfig,
    clean_tables: None,
    owner_connection: Connection,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No application is running; the operator's own grace period is honoured (60 s here, while
    the application's startup recovery would use its configured 300 s)."""
    seed_stale(pg_config, overdue_seconds=100)
    assert (
        main(["reconcile-executions", "--grace-seconds", "60"], settings=settings_for(pg_settings))
        == 0
    )
    assert "marked 1 stale" in capsys.readouterr().out
    assert statuses(owner_connection) == ["interrupted"]


def test_the_command_reports_an_unreachable_database_without_leaking(
    pg_settings: IntegrationTestDatabaseSettings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(["reconcile-executions"], settings=settings_for(pg_settings, port=1))
    captured = capsys.readouterr()
    assert code == 2
    assert "PERSISTENCE_UNAVAILABLE" in captured.err
    for secret in (pg_settings.app_password.get_secret_value(), pg_settings.app_user):
        assert secret not in captured.err + captured.out
