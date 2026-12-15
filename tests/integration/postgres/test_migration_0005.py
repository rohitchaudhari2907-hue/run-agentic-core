"""Revision 0005 (M6 Phase 5: retry and compensation links) on the disposable PostgreSQL database.

* Upgrade from a populated 0004 database: every row survives unchanged and reads as an original
  forward delegation, through the repositories as well.
* Columns, constraints (including the two composite foreign keys), the trigger and the runtime
  role's privileges; drift against the models.
* Downgrade 0005 -> 0004 and re-upgrade, only behind the disposable-database guard.

The database is left at head (0006, which only adds tables).
"""

from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, text
from test_migration_0001 import AGENT, E1, EXECUTION, VERSION, insert, run, scalar
from test_migration_0001 import attempt as rejected_by_database
from test_migration_0002 import revisions
from test_migration_0004 import (
    CREATED,
    E2,
    E3,
    REFUSAL,
    RESOLVED,
    TABLE,
    snapshot_all,
    update,
)
from test_migration_0004 import app as _app
from test_migration_0004 import at_head_afterwards as _at_head_afterwards
from test_migration_0004 import seeded as _seeded

from run_agentic.domain.delegation import DelegationMode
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

app = _app  # the fixtures of revision 0004's test, shared under the same names
at_head_afterwards = _at_head_afterwards
seeded = _seeded

NEW_CONSTRAINTS = {
    f"ck_agent_delegations_{name}"
    for name in [
        "attempt_range",
        "retry_shape",
        "retry_order",
        "mode",
        "compensation_shape",
        "compensation_order",
        "compensation_not_retried",
    ]
} | {"fk_agent_delegations_retry_of", "fk_agent_delegations_compensates"}
FIRST = REFUSAL | {"sequence": "1"}  # attempt 1 of the step: refused, no child
RETRY = CREATED | {"sequence": "2", "attempt": "2", "retry_of": "1"}
UNDO = CREATED | {
    "sequence": "3",
    "mode": "'compensation'",
    "compensates": "2",
    "child_execution_id": f"'{E3}'",
}


# --- the catalogue --------------------------------------------------------------------------------


def test_the_new_columns_have_no_default_and_the_right_types(owner_connection: Connection) -> None:
    found = {
        row[0]: row[1:]
        for row in owner_connection.execute(
            text(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema = 'run_core' AND table_name = :t "
                "AND column_name IN ('attempt', 'retry_of', 'mode', 'compensates')"
            ),
            {"t": TABLE},
        )
    }
    owner_connection.rollback()
    assert found == {
        "attempt": ("smallint", "NO", None),
        "retry_of": ("integer", "YES", None),
        "mode": ("character varying", "NO", None),
        "compensates": ("integer", "YES", None),
    }


def test_the_new_constraints_exist_next_to_the_old_ones(owner_connection: Connection) -> None:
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
    owner_connection.rollback()
    assert found >= NEW_CONSTRAINTS
    # revision 0004's 19, then these, then the one check that revision 0006 adds
    assert len(found) == 5 + 14 + len(NEW_CONSTRAINTS) + 1


def test_alembic_check_reports_no_drift(alembic_cfg: Config) -> None:
    command.check(alembic_cfg)


def test_the_privileges_of_the_runtime_role_did_not_grow(app: Connection) -> None:
    held = {
        p
        for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
        if scalar(
            app, "SELECT has_table_privilege(current_user, :t, :p)", t=f"run_core.{TABLE}", p=p
        )
    }
    assert held == {"SELECT", "INSERT", "UPDATE"}
    assert rejected_by_database(app, f"DELETE FROM run_core.{TABLE}").sqlstate == "42501"


# --- the records ----------------------------------------------------------------------------------


def test_a_retry_and_a_compensation_are_accepted(seeded: Connection) -> None:
    run(seeded, insert(TABLE, CREATED, **FIRST))
    run(seeded, insert(TABLE, CREATED, **(RETRY | {"child_execution_id": f"'{E2}'"})))
    run(seeded, insert(TABLE, CREATED, **UNDO))
    assert scalar(seeded, f"SELECT count(*) FROM run_core.{TABLE} WHERE retry_of = 1") == 1
    assert scalar(seeded, f"SELECT count(*) FROM run_core.{TABLE} WHERE compensates = 2") == 1


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"attempt": "0"}, "ck_agent_delegations_attempt_range"),
        ({"attempt": "4", "retry_of": "1"}, "ck_agent_delegations_attempt_range"),
        ({"attempt": "2"}, "ck_agent_delegations_retry_shape"),  # a retry names its attempt
        ({"retry_of": "1"}, "ck_agent_delegations_retry_shape"),  # an original follows nothing
        ({"attempt": "2", "retry_of": "2"}, "ck_agent_delegations_retry_order"),
        ({"attempt": "2", "retry_of": "4", "sequence": "5"}, "fk_agent_delegations_retry_of"),
        ({"mode": "'undo'"}, "ck_agent_delegations_mode"),
        ({"mode": "'compensation'"}, "ck_agent_delegations_compensation_shape"),
        ({"compensates": "1"}, "ck_agent_delegations_compensation_shape"),
        (
            {"mode": "'compensation'", "compensates": "2", "sequence": "2"},
            "ck_agent_delegations_compensation_order",
        ),
        (
            {"mode": "'compensation'", "compensates": "1", "attempt": "2", "retry_of": "1",
             "sequence": "3"},
            "ck_agent_delegations_compensation_not_retried",
        ),
        (
            {"mode": "'compensation'", "compensates": "4", "sequence": "5"},
            "fk_agent_delegations_compensates",
        ),
    ],
)  # fmt: skip
def test_inconsistent_links_are_rejected(
    seeded: Connection, overrides: dict[str, str], constraint: str
) -> None:
    run(seeded, insert(TABLE, CREATED, **FIRST))  # sequence 1 exists
    rejected = rejected_by_database(
        seeded, insert(TABLE, CREATED, **({"sequence": "2"} | overrides))
    )
    assert rejected.constraint == constraint, (rejected.sqlstate, rejected.constraint)


def test_a_link_can_name_only_a_delegation_of_the_same_parent(seeded: Connection) -> None:
    other = EXECUTION | {"execution_id": "'00000000-0000-0000-0000-0000000000c9'"}
    run(seeded, insert("agent_executions", other))
    run(seeded, insert(TABLE, CREATED, **FIRST))  # sequence 1 of the first parent
    rejected = rejected_by_database(
        seeded,
        insert(
            TABLE,
            CREATED,
            **(RETRY | {"parent_execution_id": "'00000000-0000-0000-0000-0000000000c9'"}),
        ),
    )
    assert rejected.constraint == "fk_agent_delegations_retry_of"


def test_an_attempt_with_a_retry_cannot_be_deleted_even_by_the_owner(
    owner_connection: Connection, clean_tables: None
) -> None:
    for table, row in (
        ("agents", AGENT),
        ("agent_versions", VERSION),
        ("agent_executions", EXECUTION),
    ):
        run(owner_connection, insert(table, row))
    run(owner_connection, insert(TABLE, CREATED, **FIRST))
    run(
        owner_connection,
        insert(TABLE, CREATED, **(FIRST | {"sequence": "2", "attempt": "2", "retry_of": "1"})),
    )
    rejected = rejected_by_database(
        owner_connection, f"DELETE FROM run_core.{TABLE} WHERE sequence = 1"
    )
    assert rejected.sqlstate == "23503"
    owner_connection.rollback()


def test_the_new_columns_are_identity_columns(seeded: Connection) -> None:
    run(seeded, insert(TABLE, CREATED, **FIRST))
    run(seeded, insert(TABLE, CREATED, **(FIRST | {"sequence": "2"})))
    for change in (
        "attempt = 2, retry_of = 1",
        "mode = 'compensation', compensates = 1",
    ):
        assert rejected_by_database(seeded, update(change) + " WHERE sequence = 2").sqlstate in {
            "P0001"
        }, change


# --- upgrade from a populated 0004 database -------------------------------------------------------

OLD_COLUMNS = (
    "parent_execution_id, sequence, depth, step, agent_key, agent_version, version_id, "
    "child_execution_id, state, outcome, error_code, created_at, started_at, completed_at"
)


async def test_upgrade_from_0004_keeps_every_delegation_readable_as_an_original(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    pg_config: PostgresConfig,
    clean_tables: None,
) -> None:
    command.downgrade(alembic_cfg, "0004")  # guarded: removes only what revision 0005 added
    assert revisions(owner_connection) == ["0004"]
    old = {k: v for k, v in CREATED.items() if k not in {"attempt", "mode"}}
    done = {"status": "'completed'", "completed_at": "now()", "duration_ms": "2.5"}
    for statement in (
        insert("agents", AGENT),
        insert("agent_versions", VERSION),
        insert("agent_executions", EXECUTION, **done),
        insert("agent_executions", EXECUTION, execution_id=f"'{E2}'", **done),
        insert("agent_executions", EXECUTION, execution_id=f"'{E3}'"),
        insert(TABLE, old, **RESOLVED),  # a delegation that succeeded
        insert(
            TABLE,
            old,
            sequence="2",
            child_execution_id="NULL",
            version_id="NULL",
            **{k: v for k, v in REFUSAL.items() if k not in {"child_execution_id", "version_id"}},
        ),  # and a refusal, both written under 0004
    ):
        run(owner_connection, statement)
    owner_connection.commit()
    before = owner_connection.execute(
        text(f"SELECT {OLD_COLUMNS} FROM run_core.{TABLE} ORDER BY sequence")
    ).all()
    executions_before = snapshot_all(owner_connection)
    owner_connection.rollback()

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
    after = owner_connection.execute(
        text(f"SELECT {OLD_COLUMNS} FROM run_core.{TABLE} ORDER BY sequence")
    ).all()
    assert after == before  # not one existing value changed
    assert snapshot_all(owner_connection) == executions_before
    assert (
        owner_connection.execute(
            text(
                f"SELECT attempt, retry_of, mode, compensates FROM run_core.{TABLE} ORDER BY sequence"
            )
        ).all()
        == [(1, None, "forward", None)] * 2
    )
    owner_connection.rollback()
    command.check(alembic_cfg)

    database = PostgresDatabase(pg_config)  # the application role, through the repository
    try:
        history = PostgresExecutionHistoryRepository(database)
        first, refusal = await history.list_delegations(UUID(E1))
        assert (first.attempt, first.retry_of, first.mode, first.compensates) == (
            1,
            None,
            DelegationMode.FORWARD,
            None,
        )
        assert (refusal.child_execution_id, refusal.attempt) == (None, 1)
        child = await history.get(UUID(E2))
        assert child is not None
        assert child.status is ExecutionRecordStatus.COMPLETED
        assert child.parent is not None  # the 0004 parent link still resolves
        assert (child.parent.execution_id, child.parent.sequence) == (UUID(E1), 1)
    finally:
        await database.aclose()


# --- guarded downgrade ----------------------------------------------------------------------------


def test_offline_downgrade_is_refused(alembic_cfg: Config) -> None:
    with pytest.raises(RuntimeError, match="offline"):
        command.downgrade(alembic_cfg, "0005:0004", sql=True)


def test_the_guard_blocks_the_0005_downgrade_without_the_disposable_marker(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    target: MigrationTarget,
) -> None:
    owner_connection.execute(text(f'COMMENT ON DATABASE "{target.database}" IS NULL'))
    owner_connection.commit()
    try:
        with pytest.raises(UnsafeTestDatabaseError):
            command.downgrade(alembic_cfg, "0004")
        assert revisions(owner_connection) == ["0006"]
        assert scalar(owner_connection, "SELECT count(*) FROM pg_attribute WHERE attname = 'mode' "
                      "AND attrelid = 'run_core.agent_delegations'::regclass") == 1  # fmt: skip
    finally:
        owner_connection.rollback()
        owner_connection.execute(
            text(
                f"COMMENT ON DATABASE \"{target.database}\" IS '{DISPOSABLE_TEST_DATABASE_MARKER}'"
            )
        )
        owner_connection.commit()


def test_downgrade_keeps_the_rows_and_a_re_upgrade_reads_them_as_originals(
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
        (TABLE, CREATED | FIRST),
        (TABLE, CREATED | (RETRY | {"child_execution_id": f"'{E2}'"})),
    ):
        run(owner_connection, insert(table, row))
    owner_connection.commit()

    command.downgrade(alembic_cfg, "0004")
    assert revisions(owner_connection) == ["0004"]
    assert scalar(owner_connection, f"SELECT count(*) FROM run_core.{TABLE}") == 2  # rows stay
    columns = {
        name
        for (name,) in owner_connection.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'run_core' AND table_name = :t"
            ),
            {"t": TABLE},
        )
    }
    assert not {"attempt", "retry_of", "mode", "compensates"} & columns
    body = scalar(
        owner_connection,
        "SELECT pg_get_functiondef('run_core.guard_agent_delegations_update'::regproc)",
    )
    assert "retry_of" not in body  # revision 0004's trigger function is back
    owner_connection.rollback()

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
    assert (
        owner_connection.execute(
            text(f"SELECT attempt, retry_of, mode FROM run_core.{TABLE}")
        ).all()
        == [(1, None, "forward")] * 2
    )  # the links are not remembered
    owner_connection.rollback()
    command.check(alembic_cfg)


def test_the_database_ends_at_head(alembic_cfg: Config, owner_connection: Connection) -> None:
    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
