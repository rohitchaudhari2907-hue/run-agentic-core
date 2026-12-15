"""Revision 0002 (M4 attempts) on the real, disposable PostgreSQL test database.

* Upgrade from 0001 with representative M3 rows already present: every row survives unchanged,
  reads back through the repository, and gains no invented model identity, attempts or usage.
* The attempts table: constraints, the single ``in_flight`` -> resolved transition, immutability.
* Downgrade 0002 -> 0001 and re-upgrade, only behind the disposable-database guard.

The database is left at head.
"""

from collections.abc import Iterator
from datetime import timedelta
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError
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

from run_agentic.domain.executions import ExecutionRecordStatus as S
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

ATTEMPT = {
    "execution_id": f"'{E1}'",
    "attempt_number": "1",
    "provider": "'fake'",
    "model": "'primary'",
    "dispatched": "true",
    "outcome": "'in_flight'",
    "started_at": "now()",
}
RESOLVED = {
    **ATTEMPT,
    "outcome": "'succeeded'",
    "duration_ms": "12.5",
    "input_tokens": "10",
    "output_tokens": "2",
    "estimated_cost_micros": "14",
    "price_table_id": "'prices-1'",
}


# --- fixtures -----------------------------------------------------------------------------------


@pytest.fixture
def app(app_engine: Engine, clean_tables: None) -> Iterator[Connection]:
    """Application-role connection; tests never commit."""
    with app_engine.connect() as connection:
        yield connection
        connection.rollback()


@pytest.fixture
def seeded(app: Connection) -> Connection:
    run(app, insert("agents", AGENT))
    run(app, insert("agent_versions", VERSION))
    run(app, insert("agent_executions", EXECUTION))  # execution E1, RUNNING
    return app


@pytest.fixture
def at_head_afterwards(alembic_cfg: Config) -> Iterator[None]:
    """Whatever a test does, leave the test database at head."""
    command.upgrade(alembic_cfg, "head")
    yield
    command.upgrade(alembic_cfg, "head")


def revisions(connection: Connection) -> list[str]:
    return [
        r[0] for r in connection.execute(text("SELECT version_num FROM run_core.alembic_version"))
    ]


def clear_business_tables(connection: Connection) -> None:
    """Owner-role cleanup that does not mention the attempts table (absent at revision 0001)."""
    connection.rollback()
    tables = ["run_core.agent_executions", "run_core.agent_versions", "run_core.agents"]
    if scalar(connection, "SELECT to_regclass('run_core.agent_execution_attempts')") is not None:
        tables.insert(0, "run_core.agent_execution_attempts")  # absent at revision 0001
    if scalar(connection, "SELECT to_regclass('run_core.tool_invocations')") is not None:
        tables.insert(0, "run_core.tool_invocations")  # absent before revision 0003
    if scalar(connection, "SELECT to_regclass('run_core.agent_delegations')") is not None:
        tables.insert(0, "run_core.agent_delegations")  # absent before revision 0004
    for name in (  # absent before revision 0006; children first
        "execution_requests",
        "workflow_runs",
        "workflow_run_executions",
        "workflow_checkpoints",
        "run_budget_reservations",
    ):
        if scalar(connection, f"SELECT to_regclass('run_core.{name}')") is not None:
            tables.insert(0, f"run_core.{name}")
    connection.execute(text("TRUNCATE " + ", ".join(tables)))
    connection.commit()


# --- upgrade from 0001 with representative M3 rows --------------------------------------------

_DONE = {"completed_at": "now()", "duration_ms": "2.5"}
M3_ROWS = {  # revision-0001 shapes: tokens only on completed rows, no model columns
    "00000000-0000-0000-0000-0000000e0001": {  # mock run, measured zero tokens
        "status": "'completed'", "runtime_type": "'mock'", "input_tokens": "0",
        "output_tokens": "0", **_DONE,
    },
    "00000000-0000-0000-0000-0000000e0002": {  # Python run with counts
        "status": "'completed'", "runtime_type": "'python'", "input_tokens": "3",
        "output_tokens": "4", **_DONE,
    },
    "00000000-0000-0000-0000-0000000e0003": {"status": "'completed'", **_DONE},  # unknown usage
    "00000000-0000-0000-0000-0000000e0004": {
        "status": "'failed'", "error_code": "'AGENT_EXECUTION_FAILED'", **_DONE,
    },
    "00000000-0000-0000-0000-0000000e0005": {
        "status": "'timed_out'", "error_code": "'AGENT_TIMEOUT'", **_DONE,
    },
    "00000000-0000-0000-0000-0000000e0006": {
        "status": "'cancelled'", "error_code": "'EXECUTION_CANCELLED'", **_DONE,
    },
    "00000000-0000-0000-0000-0000000e0007": {
        "status": "'interrupted'", "completed_at": "now()",
        "error_code": "'EXECUTION_INTERRUPTED'",
    },
    "00000000-0000-0000-0000-0000000e0008": {},  # still RUNNING
}  # fmt: skip


async def test_upgrade_from_0001_keeps_every_m3_row_readable_and_invents_nothing(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    pg_config: PostgresConfig,
) -> None:
    command.downgrade(alembic_cfg, "0001")  # guarded: drops only what revision 0002 added
    assert revisions(owner_connection) == ["0001"]
    clear_business_tables(owner_connection)
    run(owner_connection, insert("agents", AGENT))
    run(owner_connection, insert("agent_versions", VERSION))
    for execution_id, overrides in M3_ROWS.items():
        run(
            owner_connection,
            insert("agent_executions", EXECUTION, execution_id=f"'{execution_id}'", **overrides),
        )
    owner_connection.commit()
    before = [
        tuple(r)
        for r in owner_connection.execute(
            text(
                "SELECT execution_id, status, input_tokens, output_tokens, error_code, runtime_type "
                "FROM run_core.agent_executions ORDER BY execution_id"
            )
        )
    ]
    assert len(before) == len(M3_ROWS)
    owner_connection.rollback()  # no open transaction may hold a lock while Alembic alters tables

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
    after = [
        tuple(r)
        for r in owner_connection.execute(
            text(
                "SELECT execution_id, status, input_tokens, output_tokens, error_code, runtime_type "
                "FROM run_core.agent_executions ORDER BY execution_id"
            )
        )
    ]
    assert after == before  # not one existing value changed
    new_columns = (
        "provider, model, response_model, attempt_count, fallback_used, usage_status, "
        "estimated_cost_micros, price_table_id"
    )
    rows = owner_connection.execute(
        text(f"SELECT {new_columns} FROM run_core.agent_executions")
    ).all()
    assert len(rows) == len(M3_ROWS)
    assert all(value is None for row in rows for value in row)  # nothing backfilled or invented
    assert scalar(owner_connection, "SELECT count(*) FROM run_core.agent_execution_attempts") == 0
    owner_connection.rollback()

    # The same rows through the real repository, as the application role.
    database = PostgresDatabase(pg_config)
    try:
        history = PostgresExecutionHistoryRepository(database)
        by_id = {}
        for execution_id in M3_ROWS:
            record = await history.get(UUID(execution_id))
            assert record is not None
            by_id[execution_id] = record
            assert record.model_run is None
            assert await history.get_attempts(record.execution_id) == ()
        keys = list(M3_ROWS)
        assert by_id[keys[0]].usage is not None
        assert (by_id[keys[0]].usage.input_tokens, by_id[keys[0]].usage.output_tokens) == (0, 0)
        assert by_id[keys[1]].usage is not None
        assert (by_id[keys[1]].usage.input_tokens, by_id[keys[1]].usage.output_tokens) == (3, 4)
        assert by_id[keys[2]].usage is None  # unknown stays unknown
        assert [by_id[k].status for k in keys[3:]] == [
            S.FAILED,
            S.TIMED_OUT,
            S.CANCELLED,
            S.INTERRUPTED,
            S.RUNNING,
        ]
        assert by_id[keys[3]].error_code == "AGENT_EXECUTION_FAILED"
        # Reconciliation of the old interrupted/running rows invents no attempts either.
        assert await history.reconcile_stale(timedelta(0)) in {0, 1}
        assert await history.get_attempts(by_id[keys[7]].execution_id) == ()
    finally:
        await database.aclose()
    clear_business_tables(owner_connection)


# --- execution columns --------------------------------------------------------------------------

_END = {"status": "'failed'", "error_code": "'LLM_REFUSED'", **_DONE}
_RUN = {
    "provider": "'fake'", "model": "'primary'", "attempt_count": "1", "fallback_used": "false",
    "usage_status": "'reported'", "input_tokens": "5", "output_tokens": "1",
}  # fmt: skip


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({**_END, "provider": "'fake'"}, "ck_agent_executions_model_run_together"),  # lone provider
        ({**_END, **_RUN, "attempt_count": "NULL"}, "ck_agent_executions_model_run_together"),
        ({**_END, **_RUN, "attempt_count": "0"}, "ck_agent_executions_attempt_count_range"),
        ({**_END, **_RUN, "attempt_count": "11"}, "ck_agent_executions_attempt_count_range"),
        ({**_END, **_RUN, "provider": "'Bad Provider'"}, "ck_agent_executions_provider_format"),
        ({**_END, **_RUN, "model": "'has space'"}, "ck_agent_executions_model_format"),
        ({**_END, **_RUN, "response_model": "'has space'"},
         "ck_agent_executions_response_model_format"),
        ({**_END, **_RUN, "usage_status": "'maybe'"}, "ck_agent_executions_usage_status"),
        ({**_END, **_RUN, "usage_status": "'unknown'"},
         "ck_agent_executions_usage_status_matches_tokens"),  # tokens but "unknown"
        ({**_END, **_RUN, "input_tokens": "NULL", "output_tokens": "NULL"},
         "ck_agent_executions_usage_status_matches_tokens"),  # "reported" without tokens
        ({**_END, **_RUN, "estimated_cost_micros": "7"}, "ck_agent_executions_cost_estimate"),
        ({**_END, **_RUN, "estimated_cost_micros": "-1", "price_table_id": "'t'"},
         "ck_agent_executions_cost_estimate"),
        ({**_END, **_RUN, "price_table_id": "'t'"}, "ck_agent_executions_cost_estimate"),
        ({**_END, **_RUN, "usage_status": "'unknown'", "input_tokens": "NULL",
          "output_tokens": "NULL", "estimated_cost_micros": "7", "price_table_id": "'t'"},
         "ck_agent_executions_cost_estimate"),  # a cost needs reported tokens
        ({"provider": "'fake'", "model": "'m'", "attempt_count": "1", "fallback_used": "false",
          "usage_status": "'none'"}, "ck_agent_executions_model_run_terminal_only"),  # RUNNING
    ],
)  # fmt: skip
def test_execution_model_columns_are_constrained(
    seeded: Connection, overrides: dict[str, str], constraint: str
) -> None:
    rejected = rejected_by_database(
        seeded,
        insert("agent_executions", EXECUTION, execution_id="'00000000-0000-0000-0000-0000000e9001'",
               **overrides),
    )  # fmt: skip
    assert (rejected.sqlstate, rejected.constraint) == ("23514", constraint)


def test_a_complete_llm_execution_row_is_accepted(seeded: Connection) -> None:
    run(
        seeded,
        insert(
            "agent_executions", EXECUTION,
            execution_id="'00000000-0000-0000-0000-0000000e9002'",
            **_END, **_RUN, estimated_cost_micros="9", price_table_id="'prices-1'",
        ),
    )  # fmt: skip
    assert scalar(seeded, "SELECT count(*) FROM run_core.agent_executions") == 2


# --- attempts table -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"attempt_number": "0"}, "ck_agent_execution_attempts_number_range"),
        ({"attempt_number": "11"}, "ck_agent_execution_attempts_number_range"),
        ({"outcome": "'mystery'", "duration_ms": "1", "error_code": "'X_CODE'"},
         "ck_agent_execution_attempts_outcome"),
        ({"provider": "'Bad'"}, "ck_agent_execution_attempts_provider_format"),
        ({"model": "'a b'"}, "ck_agent_execution_attempts_model_format"),
        ({"error_code": "'lower'", "outcome": "'refused'", "duration_ms": "1"},
         "ck_agent_execution_attempts_error_code_format"),
        ({"provider_request_id": "'has space'"}, "ck_agent_execution_attempts_request_id_format"),
        ({"outcome": "'succeeded'", "duration_ms": "1", "input_tokens": "1"},
         "ck_agent_execution_attempts_tokens"),  # one count only
        ({"outcome": "'succeeded'", "duration_ms": "1", "input_tokens": "-1", "output_tokens": "1"},
         "ck_agent_execution_attempts_tokens"),
        ({"outcome": "'succeeded'", "duration_ms": "1", "estimated_cost_micros": "5"},
         "ck_agent_execution_attempts_cost_estimate"),  # a cost names its table and needs tokens
        ({"outcome": "'succeeded'", "duration_ms": "1", "input_tokens": "1", "output_tokens": "1",
          "estimated_cost_micros": "5"}, "ck_agent_execution_attempts_cost_estimate"),
        ({"outcome": "'succeeded'", "duration_ms": "-1"}, "ck_agent_execution_attempts_duration"),
        ({"outcome": "'not_dispatched'", "dispatched": "true", "duration_ms": "1",
          "error_code": "'X_CODE'"}, "ck_agent_execution_attempts_dispatch_state"),
        ({"outcome": "'unavailable'", "dispatched": "false", "duration_ms": "1",
          "error_code": "'X_CODE'", "input_tokens": "1", "output_tokens": "1"},
         "ck_agent_execution_attempts_dispatch_state"),  # never dispatched, yet "usage"
        ({"dispatched": "false"}, "ck_agent_execution_attempts_dispatch_state"),  # in_flight
        ({"duration_ms": "1"}, "ck_agent_execution_attempts_in_flight_shape"),
        ({"error_code": "'X_CODE'"}, "ck_agent_execution_attempts_error_code_matches_outcome"),
        ({"outcome": "'succeeded'"}, "ck_agent_execution_attempts_resolved_shape"),  # no duration
        ({"outcome": "'succeeded'", "duration_ms": "1", "error_code": "'X_CODE'"},
         "ck_agent_execution_attempts_error_code_matches_outcome"),
        ({"outcome": "'refused'", "duration_ms": "1"},
         "ck_agent_execution_attempts_error_code_matches_outcome"),  # failure needs a code
    ],
)  # fmt: skip
def test_attempt_constraints(
    seeded: Connection, overrides: dict[str, str], constraint: str
) -> None:
    rejected = rejected_by_database(
        seeded, insert("agent_execution_attempts", ATTEMPT, **overrides)
    )
    assert (rejected.sqlstate, rejected.constraint) == ("23514", constraint)


def test_crash_resolved_attempts_may_have_no_duration(seeded: Connection) -> None:
    run(
        seeded,
        insert(
            "agent_execution_attempts", ATTEMPT,
            outcome="'outcome_unknown'", error_code="'EXECUTION_INTERRUPTED'",
        ),
    )  # fmt: skip
    assert scalar(seeded, "SELECT duration_ms FROM run_core.agent_execution_attempts") is None


def test_an_attempt_needs_an_existing_execution_and_a_unique_number(seeded: Connection) -> None:
    missing = rejected_by_database(
        seeded,
        insert("agent_execution_attempts", ATTEMPT,
               execution_id="'00000000-0000-0000-0000-0000000e9999'"),
    )  # fmt: skip
    assert (missing.sqlstate, missing.constraint) == (
        "23503",
        "fk_agent_execution_attempts_execution_id_agent_executions",
    )
    run(seeded, insert("agent_execution_attempts", ATTEMPT))
    duplicate = rejected_by_database(seeded, insert("agent_execution_attempts", ATTEMPT))
    assert (duplicate.sqlstate, duplicate.constraint) == (
        "23505",
        "pk_agent_execution_attempts",
    )


def test_an_in_flight_attempt_resolves_once_and_is_then_immutable(seeded: Connection) -> None:
    run(seeded, insert("agent_execution_attempts", ATTEMPT))
    run(
        seeded,
        "UPDATE run_core.agent_execution_attempts SET outcome = 'succeeded', duration_ms = 9, "
        "input_tokens = 4, output_tokens = 1, estimated_cost_micros = 6, price_table_id = 't1'",
    )
    for statement in (
        "UPDATE run_core.agent_execution_attempts SET duration_ms = 1",
        "UPDATE run_core.agent_execution_attempts SET input_tokens = 99, output_tokens = 99",
        "UPDATE run_core.agent_execution_attempts SET outcome = 'refused', error_code = 'X_CODE'",
    ):
        rejected = rejected_by_database(seeded, statement)
        assert (rejected.sqlstate, rejected.message) == (
            "P0001",
            "agent_execution_attempts: a resolved attempt is immutable",
        )


@pytest.mark.parametrize(
    "assignment",
    ["execution_id = '00000000-0000-0000-0000-0000000e9998'", "attempt_number = 2",
     "provider = 'other'", "model = 'other'", "started_at = now() + interval '1 s'"],
)  # fmt: skip
def test_attempt_identity_never_changes(seeded: Connection, assignment: str) -> None:
    run(seeded, insert("agent_execution_attempts", ATTEMPT))
    rejected = rejected_by_database(
        seeded, f"UPDATE run_core.agent_execution_attempts SET {assignment}"
    )
    assert rejected.sqlstate == "P0001"
    assert rejected.message == "agent_execution_attempts: identity columns are immutable"


def test_the_application_role_cannot_delete_or_truncate_attempts(seeded: Connection) -> None:
    run(seeded, insert("agent_execution_attempts", RESOLVED))
    for statement in (
        "DELETE FROM run_core.agent_execution_attempts",
        "TRUNCATE run_core.agent_execution_attempts",
    ):
        assert rejected_by_database(seeded, statement).sqlstate == "42501"


def test_executions_with_attempts_cannot_be_deleted_even_by_the_owner(
    seeded: Connection, owner_connection: Connection
) -> None:
    run(seeded, insert("agent_execution_attempts", RESOLVED))
    seeded.commit()  # the owner sees committed rows only
    try:
        rejected = rejected_by_database(
            owner_connection, f"DELETE FROM run_core.agent_executions WHERE execution_id = '{E1}'"
        )
        assert rejected.sqlstate == "23503"  # ON DELETE RESTRICT
    finally:
        owner_connection.rollback()
        owner_connection.execute(
            text(
                "TRUNCATE "
                "run_core.run_budget_reservations, run_core.workflow_checkpoints, "
                "run_core.workflow_run_executions, run_core.workflow_runs, "
                "run_core.execution_requests, run_core.agent_delegations, run_core.tool_invocations, "
                "run_core.agent_execution_attempts, run_core.agent_executions, "
                "run_core.agent_versions, run_core.agents"
            )
        )
        owner_connection.commit()


# --- downgrade and re-upgrade (guarded) ---------------------------------------------------------


def test_the_guard_blocks_the_0002_downgrade_without_the_disposable_marker(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    target: MigrationTarget,
) -> None:
    owner_connection.execute(text(f'COMMENT ON DATABASE "{target.database}" IS NULL'))
    owner_connection.commit()
    try:
        with pytest.raises(UnsafeTestDatabaseError):
            command.downgrade(alembic_cfg, "0001")
        assert revisions(owner_connection) == ["0006"]
        assert scalar(owner_connection, "SELECT to_regclass('run_core.agent_execution_attempts')")
    finally:
        owner_connection.rollback()
        owner_connection.execute(
            text(
                f"COMMENT ON DATABASE \"{target.database}\" IS '{DISPOSABLE_TEST_DATABASE_MARKER}'"
            )
        )
        owner_connection.commit()


def test_downgrade_to_0001_restores_the_old_rules_then_reupgrades_cleanly(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    app_engine: Engine,
) -> None:
    clear_business_tables(owner_connection)
    run(owner_connection, insert("agents", AGENT))
    run(owner_connection, insert("agent_versions", VERSION))
    run(owner_connection, insert("agent_executions", EXECUTION, **_END, **_RUN))
    owner_connection.commit()

    command.downgrade(alembic_cfg, "0001")
    assert revisions(owner_connection) == ["0001"]
    assert (
        scalar(owner_connection, "SELECT to_regclass('run_core.agent_execution_attempts')") is None
    )
    columns = {
        r[0]
        for r in owner_connection.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'run_core' AND table_name = 'agent_executions'"
            )
        )
    }
    assert columns.isdisjoint({"provider", "model", "attempt_count", "usage_status"})
    # 0001 allowed tokens only on completed rows: the failed row's tokens were cleared, the row kept.
    row = owner_connection.execute(
        text("SELECT status, input_tokens, output_tokens FROM run_core.agent_executions")
    ).one()
    assert tuple(row) == ("failed", None, None)
    with app_engine.connect() as app:
        with pytest.raises(DBAPIError) as info:
            app.execute(
                text(
                    "INSERT INTO run_core.agent_executions (execution_id, correlation_id, agent_id, "
                    "version_id, agent_version, runtime_type, status, started_at, deadline_at, "
                    "completed_at, error_code, input_tokens, output_tokens) VALUES "
                    f"('00000000-0000-0000-0000-0000000e9003', 'corr-12345678', '{A1}', "
                    f"'{V1}', 1, 'python', 'failed', now(), now(), now(), "
                    "'X_CODE', 1, 1)"
                )
            )
        assert info.value.orig.diag.constraint_name == (  # type: ignore[union-attr]
            "ck_agent_executions_tokens_only_when_completed"
        )

    owner_connection.rollback()  # release the locks taken by the reads above
    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
    owner_connection.rollback()
    command.check(alembic_cfg)  # the re-created schema matches the models again
    clear_business_tables(owner_connection)


def test_the_database_ends_at_head(alembic_cfg: Config, owner_connection: Connection) -> None:
    """Leave the disposable database at head, verified."""
    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0006"]
