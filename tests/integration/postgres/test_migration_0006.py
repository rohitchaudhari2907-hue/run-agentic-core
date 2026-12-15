"""Revision 0006 (M6 Phase 6: runs, checkpoints, request keys, reservations) on the disposable DB.

* Upgrade from a populated 0005 database: every existing row survives unchanged and the history
  reads back through the repository.
* The catalogue (five tables, constraints, indexes, triggers), the runtime role's privileges and
  the immutability triggers; drift against the models.
* Downgrade 0006 -> 0005 and re-upgrade, only behind the disposable-database guard.

The database is left at head (0006).
"""

from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, text
from test_migration_0001 import A1, AGENT, E1, EXECUTION, V1, VERSION, insert, run, scalar
from test_migration_0001 import attempt as rejected_by_database
from test_migration_0002 import revisions
from test_migration_0004 import (
    CREATED,
    E2,
    E3,
    REFUSAL,
    RESOLVED,
    STARTED,
    snapshot_all,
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

app = _app
at_head_afterwards = _at_head_afterwards
seeded = _seeded

TABLES = (
    "workflow_runs",
    "workflow_run_executions",
    "workflow_checkpoints",
    "execution_requests",
    "run_budget_reservations",
)
E4 = "00000000-0000-0000-0000-0000000000e4"
HASH = "a" * 64
RUN = {
    "run_id": f"'{E1}'", "agent_id": f"'{A1}'", "version_id": f"'{V1}'", "state": "'running'",
    "owner_execution_id": f"'{E1}'", "resumed_from": "NULL", "fencing": "1", "ordinal": "1",
    "created_at": "now()", "updated_at": "now()", "expires_at": "now() + interval '1 day'",
    "max_depth": "3", "max_delegations": "10", "max_parallel": "2", "budget_micros": "1000",
    "delegations_used": "0",
}  # fmt: skip
CHECKPOINT = {
    "run_id": f"'{E1}'", "step_id": "'book'", "payload": "'{\"a\": 1}'::jsonb",
    "size_bytes": "8", "created_at": "now()", "cleared_at": "NULL",
}  # fmt: skip
REQUEST = {
    "agent_id": f"'{A1}'", "key_hash": f"'{HASH}'", "fingerprint": f"'{HASH}'",
    "execution_id": f"'{E1}'", "created_at": "now()", "expires_at": "now() + interval '1 day'",
}  # fmt: skip
RESERVATION = {
    "execution_id": f"'{E1}'", "attempt_number": "1", "run_id": f"'{E1}'", "micros": "10",
    "created_at": "now()", "updated_at": "now()",
}  # fmt: skip


def update(connection: Connection, table: str, change: str) -> str:
    return f"UPDATE run_core.{table} SET {change}"


# --- the catalogue --------------------------------------------------------------------------------


def test_the_five_tables_exist_with_their_triggers(owner_connection: Connection) -> None:
    found = {
        name
        for (name,) in owner_connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'run_core'")
        )
    }
    triggers = {
        name
        for (name,) in owner_connection.execute(
            text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")
        )
    }
    owner_connection.rollback()
    assert set(TABLES) <= found
    assert {"guard_workflow_runs_update", "guard_workflow_checkpoints_update"} <= triggers


def test_alembic_check_reports_no_drift(alembic_cfg: Config) -> None:
    command.check(alembic_cfg)


def test_the_runtime_role_can_read_insert_and_update_but_not_delete(app: Connection) -> None:
    for table in TABLES:
        held = {
            p
            for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
            if scalar(
                app, "SELECT has_table_privilege(current_user, :t, :p)", t=f"run_core.{table}", p=p
            )
        }
        assert held == {"SELECT", "INSERT", "UPDATE"}, table
        assert rejected_by_database(app, f"DELETE FROM run_core.{table}").sqlstate == "42501"


def test_the_trigger_functions_are_not_callable_by_the_public(app: Connection) -> None:
    for function in ("guard_workflow_runs_update", "guard_workflow_checkpoints_update"):
        assert not scalar(
            app, "SELECT has_function_privilege(current_user, :f, 'EXECUTE')",
            f=f"run_core.{function}()",
        )  # fmt: skip


# --- the rows -------------------------------------------------------------------------------------


def test_a_run_with_its_checkpoint_request_and_reservation_is_accepted(seeded: Connection) -> None:
    for table, row in (
        ("workflow_runs", RUN),
        ("workflow_run_executions", {"execution_id": f"'{E1}'", "run_id": f"'{E1}'",
                                     "ordinal": "1", "fencing": "1"}),
        ("workflow_checkpoints", CHECKPOINT),
        ("execution_requests", REQUEST),
        ("run_budget_reservations", RESERVATION),
    ):  # fmt: skip
        run(seeded, insert(table, row))
    assert scalar(seeded, "SELECT count(*) FROM run_core.workflow_checkpoints") == 1


@pytest.mark.parametrize(
    ("table", "base", "overrides", "constraint"),
    [
        ("workflow_runs", RUN, {"state": "'paused'"}, "ck_workflow_runs_state"),
        ("workflow_runs", RUN, {"fencing": "0", "ordinal": "0"}, "ck_workflow_runs_fencing_positive"),
        ("workflow_runs", RUN, {"ordinal": "2"}, "ck_workflow_runs_ordinal_matches_fencing"),
        (
            "workflow_runs", RUN, {"fencing": "2", "ordinal": "2"},
            "ck_workflow_runs_resume_shape",
        ),
        (
            "workflow_runs", RUN, {"expires_at": "now() - interval '1 day'"},
            "ck_workflow_runs_expiry_after_creation",
        ),
        ("workflow_runs", RUN, {"max_depth": "0"}, "ck_workflow_runs_limits_positive"),
        ("workflow_runs", RUN, {"budget_micros": "-1"}, "ck_workflow_runs_budget_non_negative"),
        (
            "workflow_checkpoints", CHECKPOINT, {"step_id": "'Bad Step'"},
            "ck_workflow_checkpoints_step_id_format",
        ),
        (
            "workflow_checkpoints", CHECKPOINT, {"payload": "NULL"},
            "ck_workflow_checkpoints_cleared_matches_payload",
        ),
        (
            "workflow_checkpoints", CHECKPOINT, {"cleared_at": "now()"},
            "ck_workflow_checkpoints_cleared_matches_payload",
        ),
        (
            "execution_requests", REQUEST, {"key_hash": "'plain-key-value'"},
            "ck_execution_requests_hashes_are_sha256",
        ),
        (
            "run_budget_reservations", RESERVATION, {"micros": "-1"},
            "ck_run_budget_reservations_micros_non_negative",
        ),
    ],
)  # fmt: skip
def test_inconsistent_rows_are_rejected(
    seeded: Connection, table: str, base: dict[str, str], overrides: dict[str, str], constraint: str
) -> None:
    run(seeded, insert("workflow_runs", RUN)) if table != "workflow_runs" else None
    rejected = rejected_by_database(seeded, insert(table, base, **overrides))
    assert rejected.constraint == constraint, (rejected.sqlstate, rejected.constraint)


def test_a_request_key_is_unique_per_agent_and_a_run_has_one_row(seeded: Connection) -> None:
    run(seeded, insert("workflow_runs", RUN))
    run(seeded, insert("execution_requests", REQUEST))
    assert (
        rejected_by_database(seeded, insert("execution_requests", REQUEST)).constraint
        == "pk_execution_requests"
    )
    assert (
        rejected_by_database(seeded, insert("workflow_runs", RUN)).constraint == "pk_workflow_runs"
    )


def test_run_identity_cannot_be_rewritten_and_a_closed_run_stays_closed(seeded: Connection) -> None:
    run(seeded, insert("workflow_runs", RUN))
    for change in ("max_depth = 4", "budget_micros = 5", f"agent_id = '{E2}'"):
        assert rejected_by_database(seeded, update(seeded, "workflow_runs", change)).sqlstate in {
            "P0001",
            "23503",
        }, change
    run(seeded, update(seeded, "workflow_runs", "state = 'suspended', updated_at = now()"))
    run(seeded, update(seeded, "workflow_runs", "state = 'completed', updated_at = now()"))
    rejected = rejected_by_database(seeded, update(seeded, "workflow_runs", "state = 'running'"))
    assert rejected.sqlstate == "P0001"
    assert "closed run" in rejected.message


def test_the_fencing_number_never_decreases(seeded: Connection) -> None:
    run(seeded, insert("workflow_runs", RUN))
    run(seeded, insert("workflow_run_executions", {"execution_id": f"'{E2}'", "run_id": f"'{E1}'",
                                                   "ordinal": "2", "fencing": "2"}))  # fmt: skip
    run(
        seeded,
        update(
            seeded, "workflow_runs",
            f"fencing = 2, ordinal = 2, resumed_from = '{E1}', owner_execution_id = '{E2}'",
        ),
    )  # fmt: skip
    rejected = rejected_by_database(
        seeded, update(seeded, "workflow_runs", "fencing = 1, ordinal = 1, resumed_from = NULL")
    )
    assert rejected.sqlstate == "P0001"
    assert "never decreases" in rejected.message


def test_a_checkpoint_can_be_cleared_once_and_then_stays_cleared(seeded: Connection) -> None:
    run(seeded, insert("workflow_runs", RUN))
    run(seeded, insert("workflow_checkpoints", CHECKPOINT))
    rejected = rejected_by_database(
        seeded, update(seeded, "workflow_checkpoints", "step_id = 'other'")
    )
    assert rejected.sqlstate == "P0001"
    run(seeded, update(seeded, "workflow_checkpoints", "payload = NULL, cleared_at = now()"))
    again = rejected_by_database(
        seeded, update(seeded, "workflow_checkpoints", "payload = '{}'::jsonb, cleared_at = NULL")
    )
    assert again.sqlstate == "P0001"
    assert "stays cleared" in again.message


# --- the cross-parent compensation link ------------------------------------------------------------

TABLE = "agent_delegations"
FORWARD = CREATED | STARTED | RESOLVED  # sequence 1 of E1, run by child E2
ELSEWHERE = (
    CREATED
    | REFUSAL
    | {  # a compensation of E1's step, recorded under another parent execution
        "parent_execution_id": f"'{E3}'",
        "sequence": "1",
        "step": "'lookup'",
        "mode": "'compensation'",
        "compensates": "1",
        "compensates_execution_id": f"'{E1}'",
    }
)


def test_a_compensation_may_name_a_forward_delegation_of_another_parent(seeded: Connection) -> None:
    run(seeded, insert(TABLE, FORWARD))
    run(seeded, insert(TABLE, ELSEWHERE))
    parents = [
        tuple(row)
        for row in seeded.execute(
            text(
                "SELECT parent_execution_id::text, compensates_parent::text "
                f"FROM run_core.{TABLE} ORDER BY parent_execution_id"
            )
        )
    ]
    assert parents == [(E1, E1), (E3, E1)]  # a forward row's own parent; a link's other one


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"compensates": "9"}, "fk_agent_delegations_compensates"),  # no such delegation there
        (
            {"compensates_execution_id": f"'{E2}'"},  # E2 holds no delegation 1
            "fk_agent_delegations_compensates",
        ),
        (
            {"compensates_execution_id": f"'{E3}'"},  # "elsewhere" is another parent
            "ck_agent_delegations_compensation_parent",
        ),
        (
            {"mode": "'forward'", "compensates": "NULL", "attempt": "1"},  # forward cannot name one
            "ck_agent_delegations_compensation_parent",
        ),
    ],
)
def test_an_inconsistent_cross_parent_link_is_rejected(
    seeded: Connection, overrides: dict[str, str], constraint: str
) -> None:
    run(seeded, insert(TABLE, FORWARD))
    rejected = rejected_by_database(seeded, insert(TABLE, ELSEWHERE | overrides))
    assert rejected.constraint == constraint, (rejected.sqlstate, rejected.constraint)


def test_the_link_cannot_be_rewritten_after_the_row_is_stored(seeded: Connection) -> None:
    run(seeded, insert(TABLE, FORWARD))
    run(seeded, insert("agent_executions", EXECUTION, execution_id=f"'{E4}'"))
    open_link = CREATED | {
        "parent_execution_id": f"'{E3}'",
        "sequence": "1",
        "mode": "'compensation'",
        "compensates": "1",
        "compensates_execution_id": f"'{E1}'",
        "child_execution_id": f"'{E4}'",
    }
    run(seeded, insert(TABLE, open_link))
    rejected = rejected_by_database(
        seeded,
        f"UPDATE run_core.{TABLE} SET compensates_execution_id = '{E2}' "
        f"WHERE parent_execution_id = '{E3}'",
    )
    assert rejected.sqlstate == "P0001"
    assert "immutable" in rejected.message


# --- upgrade from a populated 0005 database -------------------------------------------------------


async def test_upgrade_from_0005_keeps_every_existing_compensation_link_valid(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    pg_config: PostgresConfig,
    clean_tables: None,
) -> None:
    command.downgrade(alembic_cfg, "0005")
    done = {"status": "'completed'", "completed_at": "now()", "duration_ms": "2.5"}
    undo = FORWARD | {
        "sequence": "2",
        "mode": "'compensation'",
        "compensates": "1",
        "child_execution_id": f"'{E3}'",
    }
    for statement in (
        insert("agents", AGENT),
        insert("agent_versions", VERSION),
        insert("agent_executions", EXECUTION, **done),
        insert("agent_executions", EXECUTION, execution_id=f"'{E2}'"),
        insert("agent_executions", EXECUTION, execution_id=f"'{E3}'"),
        insert(TABLE, FORWARD),
        insert(TABLE, undo),
    ):
        run(owner_connection, statement)
    owner_connection.commit()
    legacy = (
        "SELECT parent_execution_id, sequence, mode, compensates, state, outcome "
        f"FROM run_core.{TABLE} ORDER BY sequence"
    )
    before = [tuple(row) for row in owner_connection.execute(text(legacy))]
    owner_connection.rollback()

    command.upgrade(alembic_cfg, "head")

    assert [tuple(row) for row in owner_connection.execute(text(legacy))] == before
    linked = [
        tuple(row)
        for row in owner_connection.execute(
            text(
                "SELECT compensates_execution_id IS NULL, compensates_parent = parent_execution_id "
                f"FROM run_core.{TABLE} ORDER BY sequence"
            )
        )
    ]
    owner_connection.rollback()
    assert linked == [(True, True), (True, True)]  # nothing rewritten; links stay in their parent
    command.check(alembic_cfg)
    database = PostgresDatabase(pg_config)
    try:
        history = PostgresExecutionHistoryRepository(database)
        stored = await history.list_delegations(UUID(E1))
        assert [(d.mode, d.compensates, d.compensates_execution_id) for d in stored] == [
            (DelegationMode.FORWARD, None, None),
            (DelegationMode.COMPENSATION, 1, None),
        ]
    finally:
        await database.aclose()


async def test_upgrade_from_0005_keeps_existing_history_readable(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    pg_config: PostgresConfig,
    clean_tables: None,
) -> None:
    command.downgrade(alembic_cfg, "0005")  # guarded: removes only what revision 0006 added
    assert revisions(owner_connection) == ["0005"]
    done = {"status": "'completed'", "completed_at": "now()", "duration_ms": "2.5"}
    for statement in (
        insert("agents", AGENT),
        insert("agent_versions", VERSION),
        insert("agent_executions", EXECUTION, **done),
        insert("agent_executions", EXECUTION, execution_id=f"'{E2}'"),
    ):
        run(owner_connection, statement)
    owner_connection.commit()
    before = snapshot_all(owner_connection)
    owner_connection.rollback()

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
    assert snapshot_all(owner_connection) == before  # not one existing value changed
    for table in TABLES:
        assert scalar(owner_connection, f"SELECT count(*) FROM run_core.{table}") == 0
    owner_connection.rollback()
    command.check(alembic_cfg)

    database = PostgresDatabase(pg_config)
    try:
        history = PostgresExecutionHistoryRepository(database)
        record = await history.get(UUID(E1))
        assert record is not None
        assert record.status is ExecutionRecordStatus.COMPLETED
        assert await history.get_run(UUID(E1)) is None  # an older supervisor has no run
    finally:
        await database.aclose()


# --- guarded downgrade ----------------------------------------------------------------------------


def test_offline_downgrade_is_refused(alembic_cfg: Config) -> None:
    with pytest.raises(RuntimeError, match="offline"):
        command.downgrade(alembic_cfg, "0006:0005", sql=True)


def test_the_guard_blocks_the_0006_downgrade_without_the_disposable_marker(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    target: MigrationTarget,
) -> None:
    owner_connection.execute(text(f'COMMENT ON DATABASE "{target.database}" IS NULL'))
    owner_connection.commit()
    try:
        with pytest.raises(UnsafeTestDatabaseError):
            command.downgrade(alembic_cfg, "0005")
        assert revisions(owner_connection) == ["0006"]
        assert scalar(owner_connection, "SELECT count(*) FROM pg_tables "
                      "WHERE schemaname = 'run_core' AND tablename = 'workflow_runs'") == 1  # fmt: skip
    finally:
        owner_connection.rollback()
        owner_connection.execute(
            text(
                f"COMMENT ON DATABASE \"{target.database}\" IS '{DISPOSABLE_TEST_DATABASE_MARKER}'"
            )
        )
        owner_connection.commit()


def test_downgrade_drops_only_the_new_tables_and_a_re_upgrade_restores_them(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    clean_tables: None,
) -> None:
    for table, row in (
        ("agents", AGENT),
        ("agent_versions", VERSION),
        ("agent_executions", EXECUTION),
        ("workflow_runs", RUN),
        ("workflow_checkpoints", CHECKPOINT),
    ):
        run(owner_connection, insert(table, row))
    owner_connection.commit()

    command.downgrade(alembic_cfg, "0005")
    assert revisions(owner_connection) == ["0005"]
    assert scalar(owner_connection, "SELECT count(*) FROM run_core.agent_executions") == 1
    remaining = {
        name
        for (name,) in owner_connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'run_core'")
        )
    }
    assert not set(TABLES) & remaining
    assert not scalar(
        owner_connection,
        "SELECT count(*) > 0 FROM pg_proc WHERE proname LIKE 'guard_workflow_%'",
    )
    owner_connection.rollback()

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
    assert scalar(owner_connection, "SELECT count(*) FROM run_core.workflow_runs") == 0
    owner_connection.rollback()
    command.check(alembic_cfg)


def test_downgrade_removes_only_the_cross_parent_compensation_records(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    clean_tables: None,
) -> None:
    """Revision 0005 cannot represent a compensation under another parent: the downgrade (only
    behind the disposable guard) removes those records and nothing else."""
    undo = FORWARD | {
        "sequence": "2",
        "mode": "'compensation'",
        "compensates": "1",
        "child_execution_id": f"'{E3}'",
    }
    for statement in (
        insert("agents", AGENT),
        insert("agent_versions", VERSION),
        insert("agent_executions", EXECUTION),
        insert("agent_executions", EXECUTION, execution_id=f"'{E2}'"),
        insert("agent_executions", EXECUTION, execution_id=f"'{E3}'"),
        insert("agent_executions", EXECUTION, execution_id=f"'{E4}'"),
        insert(TABLE, FORWARD),
        insert(TABLE, undo),
        insert(TABLE, ELSEWHERE | {"parent_execution_id": f"'{E4}'"}),
    ):
        run(owner_connection, statement)
    owner_connection.commit()

    command.downgrade(alembic_cfg, "0005")

    kept = [
        tuple(row)
        for row in owner_connection.execute(
            text(f"SELECT parent_execution_id::text, sequence FROM run_core.{TABLE} ORDER BY 2")
        )
    ]
    owner_connection.rollback()
    assert kept == [(E1, 1), (E1, 2)]  # the same-parent compensation stays, the other goes
    command.upgrade(alembic_cfg, "head")
    command.check(alembic_cfg)


def test_the_database_ends_at_head(alembic_cfg: Config, owner_connection: Connection) -> None:
    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
