"""Revision 0004 (M6 delegation records) on the disposable PostgreSQL database.

Run at the current head (0005), which only adds columns and constraints to the same table (their
own tests: ``test_migration_0005.py``). What revision 0004 introduced is checked as a subset, and
every insert states the two columns revision 0005 made mandatory.

* Upgrade from 0003 with representative M3-M5 rows already present: every row survives unchanged,
  reads back through the repositories, and gains no invented delegation or parent link.
* Constraints, trigger and runtime-role privileges of ``agent_delegations``; drift against the
  models; the partial index reconciliation uses.
* Downgrade 0004 -> 0003 and re-upgrade, only behind the disposable-database guard.

The database is left at head.
"""

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, text
from test_migration_0001 import (
    A1,
    AGENT,
    E1,
    EXECUTION,
    V1,
    VERSION,
    insert,
    run,
    scalar,
)
from test_migration_0001 import (
    attempt as rejected_by_database,
)
from test_migration_0002 import revisions
from test_migration_0003 import CALL, TOOL, TOOL_VERSION, snapshot

from run_agentic.domain.executions import ExecutionRecordStatus
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.disposable_guard import (
    DISPOSABLE_TEST_DATABASE_MARKER,
    UnsafeTestDatabaseError,
)
from run_agentic.infrastructure.postgres.execution_history import (
    PostgresExecutionHistoryRepository,
)
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

pytestmark = pytest.mark.usefixtures("schema_at_head")

TABLE = "agent_delegations"
E2 = "00000000-0000-0000-0000-0000000000c2"
E3 = "00000000-0000-0000-0000-0000000000c3"
CREATED = {
    "parent_execution_id": f"'{E1}'", "sequence": "1", "depth": "1", "step": "'lookup'",
    "agent_key": "'datapoint-lookup'", "agent_version": "1", "version_id": f"'{V1}'",
    "child_execution_id": f"'{E2}'", "state": "'created'", "created_at": "now()",
    "attempt": "1", "mode": "'forward'",
}  # fmt: skip
STARTED = {"state": "'started'", "started_at": "now()"}
RESOLVED = {"state": "'resolved'", "outcome": "'succeeded'", "completed_at": "now()"}
REFUSAL = {
    "child_execution_id": "NULL", "version_id": "NULL", "state": "'resolved'",
    "outcome": "'not_dispatched'", "error_code": "'DELEGATE_NOT_PERMITTED'",
    "completed_at": "now()",
}  # fmt: skip


@pytest.fixture
def app(app_engine: Engine, clean_tables: None) -> Iterator[Connection]:
    """Application-role connection; tests never commit."""
    with app_engine.connect() as connection:
        yield connection
        connection.rollback()


@pytest.fixture
def seeded(app: Connection) -> Connection:
    for table, row in (
        ("agents", AGENT),
        ("agent_versions", VERSION),
        ("agent_executions", EXECUTION),  # the parent
        ("agent_executions", EXECUTION | {"execution_id": f"'{E2}'"}),  # a child
        ("agent_executions", EXECUTION | {"execution_id": f"'{E3}'"}),  # another
    ):
        run(app, insert(table, row))
    return app


@pytest.fixture
def at_head_afterwards(alembic_cfg: Config) -> Iterator[None]:
    command.upgrade(alembic_cfg, "head")
    yield
    command.upgrade(alembic_cfg, "head")


# --- catalogue ------------------------------------------------------------------------------------

EXPECTED_CONSTRAINTS = {
    "pk_agent_delegations",
    "uq_agent_delegations_child_execution_id",
    "fk_agent_delegations_parent_execution_id_agent_executions",
    "fk_agent_delegations_child_execution_id_agent_executions",
    "fk_agent_delegations_version_id_agent_versions",
    *{
        f"ck_agent_delegations_{name}"
        for name in [
            "sequence_positive",
            "depth_positive",
            "step_format",
            "agent_key_format",
            "agent_version_positive",
            "child_is_not_parent",
            "state",
            "outcome",
            "state_matches_outcome",
            "start_mark",
            "child_names_version",
            "refusal_shape",
            "error_code_matches_outcome",
            "error_code_format",
        ]
    },
}


def test_every_constraint_of_revision_0004_exists(owner_connection: Connection) -> None:
    found = {
        name
        for (name,) in owner_connection.execute(
            text(
                "SELECT con.conname FROM pg_constraint con JOIN pg_class c ON c.oid = con.conrelid "
                "WHERE c.relnamespace = 'run_core'::regnamespace AND c.relname = :t"
            ),
            {"t": TABLE},
        )
    }
    assert found >= EXPECTED_CONSTRAINTS  # revision 0005 adds its own (see its test)


def test_the_indexes_support_listing_and_reconciliation(owner_connection: Connection) -> None:
    rows = dict(
        owner_connection.execute(
            text(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = 'run_core' AND tablename = :t"
            ),
            {"t": TABLE},
        ).all()
    )
    assert set(rows) == {
        "pk_agent_delegations",  # parent -> children, in call order (also serves the 0005 links)
        "uq_agent_delegations_child_execution_id",  # child -> parent
        "ix_agent_delegations_open",
    }
    assert "state)::text <> 'resolved'" in rows["ix_agent_delegations_open"]


def test_alembic_check_reports_no_drift(alembic_cfg: Config) -> None:
    command.check(alembic_cfg)


def test_runtime_role_privileges(app: Connection) -> None:
    granted = {
        p: scalar(
            app, "SELECT has_table_privilege(current_user, :t, :p)", t=f"run_core.{TABLE}", p=p
        )
        for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
    }
    assert {p for p, has in granted.items() if has} == {"SELECT", "INSERT", "UPDATE"}
    for statement in (f"DELETE FROM run_core.{TABLE}", f"DROP TABLE run_core.{TABLE}"):
        assert rejected_by_database(app, statement).sqlstate == "42501", statement
    assert not scalar(
        app,
        "SELECT has_function_privilege(current_user, :f, 'EXECUTE')",
        f="run_core.guard_agent_delegations_update()",
    )


def test_migration_login_has_no_rights_of_its_own(migrator_engine: Engine) -> None:
    with migrator_engine.connect() as connection:
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert not scalar(
                connection,
                "SELECT has_table_privilege(current_user, c.oid, :p) FROM pg_class c "
                "WHERE c.relnamespace = 'run_core'::regnamespace AND c.relname = :t",
                t=TABLE,
                p=privilege,
            )


def test_the_table_has_no_column_that_could_hold_a_payload(owner_connection: Connection) -> None:
    columns = {
        name: kind
        for name, kind in owner_connection.execute(
            text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'run_core' AND table_name = :t"
            ),
            {"t": TABLE},
        )
    }
    assert not {"jsonb", "json"} & set(columns.values())
    assert not {"input", "output", "payload", "result", "arguments", "message"} & set(columns)


def test_agent_executions_gained_no_column(owner_connection: Connection) -> None:
    columns = {
        name
        for (name,) in owner_connection.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'run_core' AND table_name = 'agent_executions'"
            )
        )
    }
    assert not {name for name in columns if "parent" in name or "delegation" in name}


# --- the record -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {},  # created
        STARTED,
        {**STARTED, **RESOLVED},
        RESOLVED,  # never started (not dispatched, or resolved by reconciliation)
        {**RESOLVED, "outcome": "'failed'", "error_code": "'AGENT_EXECUTION_FAILED'"},
        REFUSAL,
        {**REFUSAL, "agent_version": "NULL", "agent_key": "'invalid-key'"},  # an unpinned key
    ],
    ids=["created", "started", "resolved", "unstarted", "failed", "refusal", "unpinned-refusal"],
)
def test_the_valid_record_shapes_are_accepted(
    seeded: Connection, overrides: dict[str, str]
) -> None:
    run(seeded, insert(TABLE, CREATED, **overrides))


@pytest.mark.parametrize(
    ("overrides", "sqlstate", "constraint"),
    [
        ({"sequence": "0"}, "23514", "ck_agent_delegations_sequence_positive"),
        ({"depth": "0"}, "23514", "ck_agent_delegations_depth_positive"),
        ({"step": "'Bad Step'"}, "23514", "ck_agent_delegations_step_format"),
        ({"agent_key": "'X'"}, "23514", "ck_agent_delegations_agent_key_format"),
        ({"agent_version": "0"}, "23514", "ck_agent_delegations_agent_version_positive"),
        ({"child_execution_id": f"'{E1}'"}, "23514", "ck_agent_delegations_child_is_not_parent"),
        ({"state": "'done'"}, "23514", "ck_agent_delegations_state"),
        ({**RESOLVED, "outcome": "'lost'", "error_code": "'SOME_CODE'"}, "23514", "ck_agent_delegations_outcome"),
        ({"outcome": "'succeeded'"}, "23514", "ck_agent_delegations_state_matches_outcome"),
        ({"state": "'resolved'"}, "23514", "ck_agent_delegations_state_matches_outcome"),
        ({**RESOLVED, "completed_at": "NULL"}, "23514",
         "ck_agent_delegations_state_matches_outcome"),
        ({"started_at": "now()"}, "23514", "ck_agent_delegations_start_mark"),  # created + mark
        ({"state": "'started'"}, "23514", "ck_agent_delegations_start_mark"),  # started, no mark
        ({"version_id": "NULL"}, "23514", "ck_agent_delegations_child_names_version"),
        ({"agent_version": "NULL"}, "23514", "ck_agent_delegations_child_names_version"),
        ({**REFUSAL, "version_id": f"'{V1}'"}, "23514", "ck_agent_delegations_child_names_version"),
        ({**REFUSAL, "state": "'created'", "outcome": "NULL", "completed_at": "NULL",
          "error_code": "NULL"}, "23514", "ck_agent_delegations_refusal_shape"),
        ({**REFUSAL, "outcome": "'failed'"}, "23514", "ck_agent_delegations_refusal_shape"),
        ({**REFUSAL, "error_code": "NULL"}, "23514",
         "ck_agent_delegations_error_code_matches_outcome"),
        ({**REFUSAL, "state": "'started'", "started_at": "now()"}, "23514",
         "ck_agent_delegations_refusal_shape"),
        ({**RESOLVED, "error_code": "'AGENT_EXECUTION_FAILED'"}, "23514",
         "ck_agent_delegations_error_code_matches_outcome"),
        ({**RESOLVED, "outcome": "'failed'"}, "23514",
         "ck_agent_delegations_error_code_matches_outcome"),
        ({**RESOLVED, "outcome": "'failed'", "error_code": "'bad code'"}, "23514",
         "ck_agent_delegations_error_code_format"),
        ({"parent_execution_id": "'00000000-0000-0000-0000-00000000dead'"}, "23503",
         "fk_agent_delegations_parent_execution_id_agent_executions"),
        ({"child_execution_id": "'00000000-0000-0000-0000-00000000dead'"}, "23503",
         "fk_agent_delegations_child_execution_id_agent_executions"),
        ({"version_id": "'00000000-0000-0000-0000-00000000dead'"}, "23503",
         "fk_agent_delegations_version_id_agent_versions"),
    ],
)  # fmt: skip
def test_invalid_records_are_rejected(
    seeded: Connection, overrides: dict[str, str], sqlstate: str, constraint: str
) -> None:
    rejected = rejected_by_database(seeded, insert(TABLE, CREATED, **overrides))
    assert (rejected.sqlstate, rejected.constraint) == (sqlstate, constraint)


def test_a_sequence_and_a_child_are_each_used_once(seeded: Connection) -> None:
    run(seeded, insert(TABLE, CREATED))
    again = rejected_by_database(
        seeded,
        insert(TABLE, CREATED, child_execution_id=f"'{E3}'"),  # same sequence, other child
    )
    assert (again.sqlstate, again.constraint) == ("23505", "pk_agent_delegations")
    twice = rejected_by_database(seeded, insert(TABLE, CREATED, sequence="2"))  # same child
    assert (twice.sqlstate, twice.constraint) == (
        "23505",
        "uq_agent_delegations_child_execution_id",
    )
    run(seeded, insert(TABLE, CREATED, **REFUSAL, sequence="3"))  # many childless rows are fine
    run(seeded, insert(TABLE, CREATED, **REFUSAL, sequence="4"))


def test_an_execution_with_delegations_cannot_be_deleted_even_by_the_owner(
    owner_connection: Connection, clean_tables: None
) -> None:
    for table, row in (
        ("agents", AGENT),
        ("agent_versions", VERSION),
        ("agent_executions", EXECUTION),
    ):
        run(owner_connection, insert(table, row))
    run(owner_connection, insert(TABLE, CREATED, **REFUSAL))
    rejected = rejected_by_database(
        owner_connection, f"DELETE FROM run_core.agent_executions WHERE execution_id = '{E1}'"
    )
    assert rejected.sqlstate == "23503"
    owner_connection.rollback()


# --- forward-only transitions ---------------------------------------------------------------------


def update(change: str) -> str:
    return f"UPDATE run_core.{TABLE} SET {change}"


def test_a_delegation_only_moves_forward_and_a_resolved_one_never_changes(
    seeded: Connection,
) -> None:
    run(seeded, insert(TABLE, CREATED))
    for change in (
        "agent_key = 'other-agent'", "sequence = 9", "depth = 2", "step = 'other'",
        "agent_version = 2", "created_at = now() - interval '1 s'",
        f"child_execution_id = '{E3}'", f"parent_execution_id = '{E3}'",
        f"version_id = '{V1}', agent_version = 1, step = 'x'",
        "state = 'created'",  # not a transition
    ):  # fmt: skip
        assert rejected_by_database(seeded, update(change)).sqlstate == "P0001", change
    run(seeded, update("state = 'started', started_at = now()"))
    for change in (
        "state = 'created', started_at = NULL",
        "started_at = now() - interval '1 h'",
        "state = 'started'",
    ):
        assert rejected_by_database(seeded, update(change)).sqlstate == "P0001", change
    run(seeded, update("state = 'resolved', outcome = 'outcome_unknown', "
                       "error_code = 'EXECUTION_INTERRUPTED', completed_at = now()"))  # fmt: skip
    for change in (
        "outcome = 'succeeded', error_code = NULL",
        "state = 'started'",
        "completed_at = now() + interval '1 s'",
        "error_code = 'OTHER_CODE'",
    ):
        assert rejected_by_database(seeded, update(change)).sqlstate == "P0001", change


def test_an_unstarted_delegation_can_be_resolved_directly(seeded: Connection) -> None:
    run(seeded, insert(TABLE, CREATED))
    run(
        seeded,
        update(
            "state = 'resolved', outcome = 'not_dispatched', "
            "error_code = 'DELEGATION_NOT_STARTED', completed_at = now()"
        ),
    )


# --- upgrade from a representative 0003 state -----------------------------------------------------

A2 = "00000000-0000-0000-0000-0000000000a2"
V2 = "00000000-0000-0000-0000-0000000000b2"
OLD_TABLES = (
    "agents", "agent_versions", "agent_executions", "agent_execution_attempts",
    "tools", "tool_versions", "tool_invocations", "prompts", "prompt_versions",
)  # fmt: skip


def snapshot_all(connection: Connection) -> dict[str, list[Any]]:
    found = {
        table: [
            r[0]
            for r in connection.execute(
                text(f"SELECT to_jsonb(t) FROM run_core.{table} t ORDER BY to_jsonb(t)::text")
            )
        ]
        for table in OLD_TABLES
    }
    connection.rollback()
    return found


async def test_upgrade_from_0003_keeps_every_row_readable_and_invents_nothing(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    pg_config: PostgresConfig,
    clean_tables: None,
) -> None:
    command.downgrade(alembic_cfg, "0003")  # guarded: drops only what revision 0004 added
    assert revisions(owner_connection) == ["0003"]
    done = {"status": "'completed'", "completed_at": "now()", "duration_ms": "2.5"}
    for statement in (
        insert("agents", AGENT),
        insert("agent_versions", VERSION),
        insert("agent_executions", EXECUTION, **done),
        insert("agent_executions", EXECUTION, execution_id=f"'{E2}'"),  # still running
        insert("tools", TOOL),
        insert("tool_versions", TOOL_VERSION),
        insert("tool_invocations", CALL),
    ):
        run(owner_connection, statement)
    owner_connection.commit()
    before = snapshot_all(owner_connection)
    assert snapshot(owner_connection)  # the 0003 helper agrees with this one on the old tables

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0005"]
    assert snapshot_all(owner_connection) == before  # not one existing value changed
    assert scalar(owner_connection, f"SELECT count(*) FROM run_core.{TABLE}") == 0
    owner_connection.rollback()
    command.check(alembic_cfg)

    database = PostgresDatabase(pg_config)  # the application role, through the repositories
    try:
        history = PostgresExecutionHistoryRepository(database)
        for execution_id, status in (
            (E1, ExecutionRecordStatus.COMPLETED),
            (E2, ExecutionRecordStatus.RUNNING),
        ):
            record = await history.get(UUID(execution_id))
            assert record is not None
            assert record.status is status
            assert record.parent is None  # no link is invented for an existing execution
            assert await history.list_delegations(UUID(execution_id)) == ()
        assert len(await history.list_calls(E1)) == 1
        assert await history.count_stale(__import__("datetime").timedelta(0)) >= 0
    finally:
        await database.aclose()


# --- guarded downgrade ----------------------------------------------------------------------------


def test_offline_downgrade_is_refused(alembic_cfg: Config) -> None:
    with pytest.raises(RuntimeError, match="offline"):
        command.downgrade(alembic_cfg, "0004:0003", sql=True)


def test_the_guard_blocks_the_0004_downgrade_without_the_disposable_marker(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    target: MigrationTarget,
) -> None:
    owner_connection.execute(text(f'COMMENT ON DATABASE "{target.database}" IS NULL'))
    owner_connection.commit()
    try:
        with pytest.raises(UnsafeTestDatabaseError):
            command.downgrade(alembic_cfg, "0003")
        assert revisions(owner_connection) == ["0005"]
        assert scalar(owner_connection, f"SELECT to_regclass('run_core.{TABLE}')")
    finally:
        owner_connection.rollback()
        owner_connection.execute(
            text(
                f"COMMENT ON DATABASE \"{target.database}\" IS '{DISPOSABLE_TEST_DATABASE_MARKER}'"
            )
        )
        owner_connection.commit()


def test_downgrade_with_data_keeps_the_older_rows_and_reupgrades_empty(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    clean_tables: None,
) -> None:
    for table, row in (
        ("agents", AGENT),
        ("agent_versions", VERSION),
        ("agent_executions", EXECUTION),
        ("agent_executions", EXECUTION | {"execution_id": f"'{E2}'"}),
        (TABLE, CREATED),
    ):
        run(owner_connection, insert(table, row))
    owner_connection.commit()
    before = snapshot_all(owner_connection)

    command.downgrade(alembic_cfg, "0003")
    assert revisions(owner_connection) == ["0003"]
    assert scalar(owner_connection, f"SELECT to_regclass('run_core.{TABLE}')") is None
    assert (
        scalar(
            owner_connection,
            "SELECT count(*) FROM pg_proc WHERE proname = 'guard_agent_delegations_update'",
        )
        == 0
    )
    owner_connection.rollback()
    assert snapshot_all(owner_connection) == before  # the executions keep their rows

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0005"]
    assert scalar(owner_connection, f"SELECT count(*) FROM run_core.{TABLE}") == 0
    owner_connection.rollback()
    command.check(alembic_cfg)


def test_the_database_ends_at_head(alembic_cfg: Config, owner_connection: Connection) -> None:
    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0005"]
    assert A1  # imported for the seeded rows
