"""Downgrade and re-upgrade of the whole chain on the disposable PostgreSQL test database.

Every test here depends on ``disposable_guard``: the connected database name, the test login role
and the disposable marker must agree before anything is dropped. The database is left at head.
"""

from collections.abc import Iterator
from dataclasses import replace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError
from support.postgres import alembic_config

from run_agentic.infrastructure.postgres.disposable_guard import (
    DISPOSABLE_TEST_DATABASE_MARKER,
    UnsafeTestDatabaseError,
    ensure_destructive_allowed,
)
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

pytestmark = pytest.mark.usefixtures("disposable_guard")


def revisions(connection: Connection) -> list[str]:
    return [
        r[0] for r in connection.execute(text("SELECT version_num FROM run_core.alembic_version"))
    ]


def relations(connection: Connection) -> set[str]:
    rows = connection.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'run_core'"))
    return {r[0] for r in rows}


def functions(connection: Connection) -> set[str]:
    rows = connection.execute(
        text("SELECT proname FROM pg_proc WHERE pronamespace = 'run_core'::regnamespace")
    )
    return {r[0] for r in rows}


@pytest.fixture
def at_head_afterwards(alembic_cfg: Config) -> Iterator[None]:
    """Whatever a test does, leave the test database at head."""
    command.upgrade(alembic_cfg, "head")
    yield
    command.upgrade(alembic_cfg, "head")


def test_the_guard_refuses_any_mismatch_without_touching_data(
    migrator_engine: Engine, target: MigrationTarget
) -> None:
    with migrator_engine.connect() as connection:
        ensure_destructive_allowed(connection, target)  # the real identity passes
        for wrong in (
            replace(target, user="someone_else"),  # different login role
            replace(target, database="run_agentic_db"),  # dev database name
            replace(target, database="some_other_test"),  # another disposable name
        ):
            with pytest.raises(UnsafeTestDatabaseError):
                ensure_destructive_allowed(connection, wrong)


def test_offline_downgrade_is_refused(alembic_cfg: Config) -> None:
    with pytest.raises(RuntimeError, match="offline"):
        command.downgrade(alembic_cfg, "0002:base", sql=True)


def test_a_missing_disposable_marker_blocks_the_downgrade_and_keeps_head(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    target: MigrationTarget,
) -> None:
    owner_connection.execute(text(f'COMMENT ON DATABASE "{target.database}" IS NULL'))
    owner_connection.commit()
    try:
        with pytest.raises(UnsafeTestDatabaseError):
            command.downgrade(alembic_cfg, "base")
        assert revisions(owner_connection) == ["0006"]
        assert {
            "agents",
            "agent_versions",
            "agent_executions",
            "agent_execution_attempts",
        } <= relations(owner_connection)
    finally:
        owner_connection.rollback()
        owner_connection.execute(
            text(
                f"COMMENT ON DATABASE \"{target.database}\" IS '{DISPOSABLE_TEST_DATABASE_MARKER}'"
            )
        )
        owner_connection.commit()


def test_downgrade_to_base_then_upgrade_to_head(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    app_engine: Engine,
    target: MigrationTarget,
) -> None:
    command.downgrade(alembic_cfg, "base")
    assert revisions(owner_connection) == []  # metadata table stays, with no revision
    assert relations(owner_connection) == {"alembic_version"}
    assert functions(owner_connection) == set()  # trigger functions are gone too
    # read access to the metadata table is revoked together with the downgrade
    with (
        app_engine.connect() as app,
        pytest.raises(DBAPIError, match="permission denied"),
    ):
        app.execute(text("SELECT 1 FROM run_core.alembic_version"))

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
    assert relations(owner_connection) == {
        "agents",
        "agent_delegations",
        "agent_versions",
        "agent_executions",
        "agent_execution_attempts",
        "prompts",
        "prompt_versions",
        "tools",
        "tool_versions",
        "tool_invocations",
        "workflow_runs",
        "workflow_run_executions",
        "workflow_checkpoints",
        "execution_requests",
        "run_budget_reservations",
        "alembic_version",
    }
    assert functions(owner_connection) == {
        "guard_agents_update",
        "guard_agent_versions_update",
        "guard_agent_executions_update",
        "guard_agent_execution_attempts_update",
        "guard_prompts_update",
        "guard_prompt_versions_update",
        "guard_tools_update",
        "guard_tool_versions_update",
        "guard_agent_delegations_update",
        "guard_tool_invocations_update",
        "guard_workflow_runs_update",
        "guard_workflow_checkpoints_update",
    }
    command.check(alembic_cfg)  # the re-created schema matches the models again
    with app_engine.connect() as app:
        assert (
            app.execute(text("SELECT version_num FROM run_core.alembic_version")).scalar_one()
            == "0006"
        )
        for table in ("agents", "agent_versions", "agent_executions", "agent_execution_attempts"):
            assert app.execute(
                text(f"SELECT has_table_privilege(current_user, 'run_core.{table}', 'INSERT')")
            ).scalar_one()


def test_upgrade_is_idempotent_at_head(alembic_cfg: Config, owner_connection: Connection) -> None:
    command.upgrade(alembic_cfg, "head")
    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]


def test_a_fresh_config_object_reaches_the_same_head(target: MigrationTarget) -> None:
    command.check(alembic_config(target))


def test_the_database_ends_at_head(alembic_cfg: Config, owner_connection: Connection) -> None:
    """Last in this module: leave the disposable database at head, verified."""
    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
