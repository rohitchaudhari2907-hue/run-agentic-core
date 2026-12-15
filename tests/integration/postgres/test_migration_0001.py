"""Phase 3 checks against the real, disposable PostgreSQL test database.

Everything in this directory runs on PostgreSQL 17 (marker ``postgres``); nothing here is a
memory-backed check. DDL runs as the test migrator (``SET ROLE`` to the owner); runtime privilege
checks run as the test application role.
"""

from collections.abc import Iterator
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError
from support.postgres import async_app_engine, run_async

from run_agentic.infrastructure.postgres.migration_target import MigrationTarget
from run_agentic.infrastructure.postgres.models import Base
from run_agentic.infrastructure.postgres.schema_version import EXPECTED_SCHEMA_REVISION

TABLES = ("agents", "agent_versions", "agent_executions")
ATTEMPTS = "agent_execution_attempts"  # added by revision 0002
REGISTRY_TABLES = (  # added by revisions 0003, 0004 and 0006; their constraints are listed there
    "prompts", "prompt_versions", "tools", "tool_versions", "tool_invocations",
    "agent_delegations", "workflow_runs", "workflow_run_executions", "workflow_checkpoints",
    "execution_requests", "run_budget_reservations",
)  # fmt: skip
HEAD = "0006"
pytestmark = pytest.mark.usefixtures("schema_at_head")


def scalar(connection: Connection, sql: str, **params: Any) -> Any:
    return connection.execute(text(sql), params).scalar_one()


# --- 1. upgrade to head, revision metadata in run_core --------------------------------------


def test_head_is_applied_and_recorded_in_run_core(
    owner_connection: Connection, alembic_cfg: Config
) -> None:
    head = ScriptDirectory.from_config(alembic_cfg).get_current_head()
    assert head == EXPECTED_SCHEMA_REVISION == HEAD
    connection = owner_connection
    assert scalar(connection, "SELECT version_num FROM run_core.alembic_version") == head
    assert scalar(connection, "SELECT count(*) FROM run_core.alembic_version") == 1
    assert scalar(connection, "SELECT to_regclass('public.alembic_version')") is None
    tables = {
        row[0]
        for row in connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'run_core'")
        )
    }
    assert tables == {*TABLES, ATTEMPTS, *REGISTRY_TABLES, "alembic_version"}


def test_tables_are_owned_by_the_owner_role_not_the_login_roles(
    migrator_engine: Engine, target: MigrationTarget
) -> None:
    with migrator_engine.connect() as connection:
        owners = {
            row[0]
            for row in connection.execute(
                text("SELECT tableowner FROM pg_tables WHERE schemaname = 'run_core'")
            )
        }
    assert owners == {target.owner_role}


# --- 2. alembic check: models and database agree --------------------------------------------


def test_alembic_check_reports_no_drift(alembic_cfg: Config) -> None:
    command.check(alembic_cfg)  # raises CommandError when models and database differ


def test_compare_metadata_is_empty(migrator_engine: Engine) -> None:
    with migrator_engine.connect() as connection:
        context = MigrationContext.configure(
            connection,
            opts={
                "target_metadata": Base.metadata,
                "version_table_schema": "run_core",
                "include_schemas": True,
                "compare_type": True,
            },
        )
        diff = [
            d
            for d in compare_metadata(context, Base.metadata)
            if "alembic_version" not in repr(d) and "public" not in repr(d)
        ]
    assert diff == []


# --- constraint catalogue ---------------------------------------------------------------------

EXPECTED_CONSTRAINTS = {
    "agents": {
        "pk_agents", "uq_agents_key", "ck_agents_key_format", "ck_agents_runtime_type_format",
        "ck_agents_role", "ck_agents_revision_positive",
        "ck_agents_last_version_number_non_negative",
    },
    "agent_versions": {
        "pk_agent_versions", "fk_agent_versions_agent_id_agents",
        "uq_agent_versions_agent_id_number", "uq_agent_versions_version_id_agent_id_number",
        "ck_agent_versions_number_positive", "ck_agent_versions_status",
        "ck_agent_versions_revision_positive", "ck_agent_versions_config_schema_version_positive",
        "ck_agent_versions_config_shape", "ck_agent_versions_lifecycle_timestamps",
    },
    "agent_executions": {
        "pk_agent_executions", "fk_agent_executions_agent_id_agents",
        "fk_agent_executions_exact_version", "ck_agent_executions_status",
        "ck_agent_executions_correlation_id_format", "ck_agent_executions_runtime_type_format",
        "ck_agent_executions_agent_version_positive", "ck_agent_executions_error_code_format",
        "ck_agent_executions_terminal_state", "ck_agent_executions_tokens_not_while_running",
        "ck_agent_executions_non_negative", "ck_agent_executions_deadline_after_start",
        "ck_agent_executions_model_run_together", "ck_agent_executions_provider_format",
        "ck_agent_executions_model_format", "ck_agent_executions_response_model_format",
        "ck_agent_executions_attempt_count_range", "ck_agent_executions_usage_status",
        "ck_agent_executions_usage_status_matches_tokens", "ck_agent_executions_cost_estimate",
        "ck_agent_executions_model_run_terminal_only",
    },
    "agent_execution_attempts": {
        "pk_agent_execution_attempts", "fk_agent_execution_attempts_execution_id_agent_executions",
        "ck_agent_execution_attempts_number_range", "ck_agent_execution_attempts_outcome",
        "ck_agent_execution_attempts_provider_format", "ck_agent_execution_attempts_model_format",
        "ck_agent_execution_attempts_response_model_format",
        "ck_agent_execution_attempts_error_code_format",
        "ck_agent_execution_attempts_request_id_format", "ck_agent_execution_attempts_tokens",
        "ck_agent_execution_attempts_cost_estimate", "ck_agent_execution_attempts_duration",
        "ck_agent_execution_attempts_dispatch_state", "ck_agent_execution_attempts_in_flight_shape",
        "ck_agent_execution_attempts_resolved_shape",
        "ck_agent_execution_attempts_error_code_matches_outcome",
    },
}  # fmt: skip


def test_every_named_constraint_exists(migrator_engine: Engine) -> None:
    with migrator_engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT c.relname, con.conname FROM pg_constraint con "
                "JOIN pg_class c ON c.oid = con.conrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'run_core' "
                "AND c.relname <> 'alembic_version'"
            )
        ).all()
    found: dict[str, set[str]] = {}
    for table, name in rows:
        found.setdefault(table, set()).add(name)
    # the constraints of revisions 0003, 0004 and 0006 are listed in their own tests
    assert {t: n for t, n in found.items() if t not in REGISTRY_TABLES} == EXPECTED_CONSTRAINTS


def test_foreign_keys_restrict_deletion(migrator_engine: Engine) -> None:
    with migrator_engine.connect() as connection:
        actions = connection.execute(
            text(
                "SELECT conname, confdeltype, confupdtype FROM pg_constraint "
                "WHERE contype = 'f' AND connamespace = 'run_core'::regnamespace"
            )
        ).all()
    assert actions
    assert all(row.confdeltype == "r" and row.confupdtype == "r" for row in actions)


def test_key_uses_the_c_collation_and_timestamps_are_timestamptz(
    owner_connection: Connection,
) -> None:
    if True:
        connection = owner_connection
        assert (
            scalar(
                connection,
                "SELECT collation_name FROM information_schema.columns "
                "WHERE table_schema = 'run_core' AND table_name = 'agents' AND column_name = 'key'",
            )
            == "C"
        )
        wrong = connection.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'run_core' AND column_name LIKE '%\\_at' "
                "AND data_type <> 'timestamp with time zone'"
            )
        ).all()
    assert wrong == []


# --- helpers for direct-SQL behaviour tests ---------------------------------------------------

A1, A2 = "00000000-0000-0000-0000-0000000000a1", "00000000-0000-0000-0000-0000000000a2"
V1, V2 = "00000000-0000-0000-0000-0000000000b1", "00000000-0000-0000-0000-0000000000b2"
E1 = "00000000-0000-0000-0000-0000000000c1"
CONFIG = (
    '\'{"input_schema": {}, "output_schema": {}, "runtime_config": {}, '
    '"execution": {"timeout_seconds": null}}\'::jsonb'
)

AGENT = {
    "agent_id": f"'{A1}'", "key": "'agent-one'", "runtime_type": "'mock'",
    "role": "'standalone'", "revision": "1", "last_version_number": "1",
    "created_at": "now()", "updated_at": "now()", "archived_at": "NULL",
}  # fmt: skip
VERSION = {
    "version_id": f"'{V1}'", "agent_id": f"'{A1}'", "number": "1", "status": "'draft'",
    "display_name": "'Name'", "description": "'Desc'", "display_name_folded": "'name'",
    "description_folded": "'desc'", "config_schema_version": "1", "config": CONFIG,
    "revision": "1", "created_at": "now()", "updated_at": "now()", "published_at": "NULL",
    "archived_at": "NULL",
}  # fmt: skip
EXECUTION = {
    "execution_id": f"'{E1}'", "correlation_id": "'corr-12345678'", "agent_id": f"'{A1}'",
    "version_id": f"'{V1}'", "agent_version": "1", "runtime_type": "'mock'",
    "status": "'running'", "started_at": "now()", "deadline_at": "now() + interval '30 s'",
    "completed_at": "NULL", "duration_ms": "NULL", "input_tokens": "NULL",
    "output_tokens": "NULL", "error_code": "NULL",
}  # fmt: skip


def insert(table: str, defaults: dict[str, str], **overrides: str) -> str:
    values = {**defaults, **overrides}
    return (
        f"INSERT INTO run_core.{table} ({', '.join(values)}) VALUES ({', '.join(values.values())})"
    )


class Rejected:
    def __init__(self, sqlstate: str, constraint: str | None, message: str) -> None:
        self.sqlstate, self.constraint, self.message = sqlstate, constraint, message


def attempt(connection: Connection, sql: str) -> Rejected:
    """Run ``sql`` expecting a database error; the surrounding transaction survives (SAVEPOINT)."""
    with pytest.raises(DBAPIError) as excinfo, connection.begin_nested():
        connection.execute(text(sql))
    orig = excinfo.value.orig
    return Rejected(
        str(orig.sqlstate),  # type: ignore[union-attr]
        orig.diag.constraint_name,  # type: ignore[union-attr]
        str(orig.diag.message_primary),  # type: ignore[union-attr]
    )


def run(connection: Connection, sql: str) -> None:
    connection.execute(text(sql))


@pytest.fixture
def app(app_engine: Engine, clean_tables: None) -> Iterator[Connection]:
    """Application-role connection. Tests never commit, so nothing persists past the test."""
    with app_engine.connect() as connection:
        yield connection
        connection.rollback()


@pytest.fixture
def seeded(app: Connection) -> Connection:
    run(app, insert("agents", AGENT))
    run(app, insert("agent_versions", VERSION))
    return app


def published(**extra: str) -> dict[str, str]:
    return {"status": "'published'", "published_at": "now()", **extra}


# --- 2b. the application role can do its intended work ----------------------------------------


def test_app_role_can_insert_read_and_update_all_business_tables(seeded: Connection) -> None:
    run(seeded, insert("agent_executions", EXECUTION))
    run(seeded, "UPDATE run_core.agents SET revision = 2, updated_at = now()")
    run(
        seeded, "UPDATE run_core.agent_versions SET display_name = 'Renamed' WHERE status = 'draft'"
    )
    run(
        seeded,
        "UPDATE run_core.agent_executions SET status = 'cancelled', completed_at = now(), "
        "error_code = 'EXECUTION_CANCELLED', duration_ms = 1.5",
    )
    for table in TABLES:
        assert scalar(seeded, f"SELECT count(*) FROM run_core.{table}") == 1
    assert scalar(seeded, "SELECT revision FROM run_core.agents") == 2


def test_app_role_can_commit_and_the_owner_can_clear_the_data(
    app: Connection, owner_connection: Connection
) -> None:
    run(app, insert("agents", AGENT))
    app.commit()
    assert scalar(owner_connection, "SELECT count(*) FROM run_core.agents") == 1
    # clean_tables truncates (as the owner) after the test


def test_app_role_can_read_migration_metadata(app: Connection) -> None:
    assert scalar(app, "SELECT version_num FROM run_core.alembic_version") == HEAD


# --- 2c. CHECK, UNIQUE and FOREIGN KEY behaviour ----------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"key": "'Bad_Key'"}, "ck_agents_key_format"),
        ({"key": "'a'"}, "ck_agents_key_format"),
        ({"key": "'-lead'"}, "ck_agents_key_format"),
        ({"runtime_type": "'Bad Type'"}, "ck_agents_runtime_type_format"),
        ({"role": "'owner'"}, "ck_agents_role"),
        ({"revision": "0"}, "ck_agents_revision_positive"),
        ({"last_version_number": "-1"}, "ck_agents_last_version_number_non_negative"),
    ],
)
def test_agent_check_constraints(
    app: Connection, overrides: dict[str, str], constraint: str
) -> None:
    rejected = attempt(app, insert("agents", AGENT, **overrides))
    assert (rejected.sqlstate, rejected.constraint) == ("23514", constraint)


def test_agent_key_longer_than_the_column_is_rejected(app: Connection) -> None:
    rejected = attempt(app, insert("agents", AGENT, key="'" + "a" * 64 + "'"))
    assert rejected.sqlstate == "22001"


def test_agent_key_and_id_are_unique(seeded: Connection) -> None:
    same_key = attempt(seeded, insert("agents", AGENT, agent_id=f"'{A2}'"))
    same_id = attempt(seeded, insert("agents", AGENT, key="'agent-two'"))
    assert (same_key.sqlstate, same_key.constraint) == ("23505", "uq_agents_key")
    assert (same_id.sqlstate, same_id.constraint) == ("23505", "pk_agents")


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"number": "0"}, "ck_agent_versions_number_positive"),
        ({"version_id": f"'{V2}'", "number": "2", "revision": "0"}, "ck_agent_versions_revision_positive"),
        (
            {"version_id": f"'{V2}'", "number": "2", "config_schema_version": "0"},
            "ck_agent_versions_config_schema_version_positive",
        ),
        ({"version_id": f"'{V2}'", "number": "2", "config": "'[]'::jsonb"}, "ck_agent_versions_config_shape"),
        (
            {"version_id": f"'{V2}'", "number": "2", "config": "'{\"input_schema\": {}}'::jsonb"},
            "ck_agent_versions_config_shape",
        ),
        (
            {"version_id": f"'{V2}'", "number": "2", "published_at": "now()"},
            "ck_agent_versions_lifecycle_timestamps",  # a draft cannot carry published_at
        ),
        (
            {"version_id": f"'{V2}'", "number": "2", "status": "'published'"},
            "ck_agent_versions_lifecycle_timestamps",  # published needs published_at
        ),
        (
            {"version_id": f"'{V2}'", "number": "2", "status": "'archived'"},
            "ck_agent_versions_lifecycle_timestamps",  # archived needs archived_at
        ),
        (
            {"version_id": f"'{V2}'", "number": "2", "status": "'published'",
             "published_at": "now()", "archived_at": "now()"},
            "ck_agent_versions_lifecycle_timestamps",
        ),
    ],
)  # fmt: skip
def test_agent_version_check_constraints(
    seeded: Connection, overrides: dict[str, str], constraint: str
) -> None:
    candidate = {"version_id": f"'{V2}'", "number": "2", **overrides}
    rejected = attempt(seeded, insert("agent_versions", VERSION, **candidate))
    assert (rejected.sqlstate, rejected.constraint) == ("23514", constraint)


def test_unknown_version_status_is_rejected(seeded: Connection) -> None:
    rejected = attempt(
        seeded,
        insert("agent_versions", VERSION, version_id=f"'{V2}'", number="2", status="'bogus'"),
    )
    # two constraints reject it; PostgreSQL reports whichever it evaluates first
    assert rejected.constraint in {
        "ck_agent_versions_status",
        "ck_agent_versions_lifecycle_timestamps",
    }


def test_one_draft_per_agent_and_unique_version_numbers(seeded: Connection) -> None:
    second_draft = attempt(
        seeded, insert("agent_versions", VERSION, version_id=f"'{V2}'", number="2")
    )
    assert (second_draft.sqlstate, second_draft.constraint) == (
        "23505",
        "uq_agent_versions_one_draft_per_agent",
    )
    run(
        seeded,
        f"UPDATE run_core.agent_versions SET status = 'archived', archived_at = now() "
        f"WHERE version_id = '{V1}'",
    )
    same_number = attempt(seeded, insert("agent_versions", VERSION, version_id=f"'{V2}'"))
    assert (same_number.sqlstate, same_number.constraint) == (
        "23505",
        "uq_agent_versions_agent_id_number",
    )
    # a new draft is allowed once the previous draft left the draft state
    run(seeded, insert("agent_versions", VERSION, version_id=f"'{V2}'", number="2"))


def test_a_version_needs_an_existing_agent(app: Connection) -> None:
    rejected = attempt(app, insert("agent_versions", VERSION))
    assert (rejected.sqlstate, rejected.constraint) == (
        "23503",
        "fk_agent_versions_agent_id_agents",
    )


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"correlation_id": "'short'"}, "ck_agent_executions_correlation_id_format"),
        ({"correlation_id": "'has space in it'"}, "ck_agent_executions_correlation_id_format"),
        ({"status": "'bogus'"}, "ck_agent_executions_status"),
        ({"runtime_type": "'Bad Type'"}, "ck_agent_executions_runtime_type_format"),
        ({"agent_version": "0"}, "ck_agent_executions_agent_version_positive"),
        ({"error_code": "'lower'", "status": "'failed'", "completed_at": "now()"},
         "ck_agent_executions_error_code_format"),
        ({"completed_at": "now()"}, "ck_agent_executions_terminal_state"),  # running + completed_at
        ({"duration_ms": "1"}, "ck_agent_executions_terminal_state"),  # running + duration
        ({"status": "'completed'"}, "ck_agent_executions_terminal_state"),  # no completed_at
        ({"status": "'completed'", "completed_at": "now()", "error_code": "'BOOM'"},
         "ck_agent_executions_terminal_state"),
        ({"status": "'failed'", "completed_at": "now()"}, "ck_agent_executions_terminal_state"),
        ({"status": "'interrupted'", "completed_at": "now()"}, "ck_agent_executions_terminal_state"),
        ({"input_tokens": "1", "output_tokens": "1"}, "ck_agent_executions_tokens_not_while_running"),
        ({"status": "'completed'", "completed_at": "now()", "input_tokens": "1"},
         "ck_agent_executions_tokens_not_while_running"),  # only one of the two counts
        ({"status": "'completed'", "completed_at": "now()", "duration_ms": "-1"},
         "ck_agent_executions_non_negative"),
        ({"status": "'completed'", "completed_at": "now()", "input_tokens": "-1", "output_tokens": "0"},
         "ck_agent_executions_non_negative"),
        ({"deadline_at": "now() - interval '1 s'", "started_at": "now()"},
         "ck_agent_executions_deadline_after_start"),
    ],
)  # fmt: skip
def test_execution_check_constraints(
    seeded: Connection, overrides: dict[str, str], constraint: str
) -> None:
    rejected = attempt(seeded, insert("agent_executions", EXECUTION, **overrides))
    assert (rejected.sqlstate, rejected.constraint) == ("23514", constraint)


def test_every_terminal_status_is_accepted_with_its_required_fields(seeded: Connection) -> None:
    done = {"completed_at": "now()", "duration_ms": "2.5"}
    cases = [
        {"status": "'completed'", "input_tokens": "3", "output_tokens": "4", **done},
        {"status": "'completed'", **done},
        # revision 0002: a failed or refused call can have consumed tokens
        {"status": "'failed'", "error_code": "'LLM_REFUSED'", "input_tokens": "5",
         "output_tokens": "1", **done},
        {"status": "'timed_out'", "error_code": "'AGENT_TIMEOUT'", "input_tokens": "5",
         "output_tokens": "0", **done},
        *(
            {"status": f"'{name}'", "error_code": "'SOME_CODE'", **done}
            for name in ("failed", "timed_out", "cancelled")
        ),
        {"status": "'interrupted'", "completed_at": "now()", "error_code": "'EXECUTION_INTERRUPTED'"},
    ]  # fmt: skip
    for index, overrides in enumerate(cases):
        run(seeded, insert("agent_executions", EXECUTION,
                           execution_id=f"'00000000-0000-0000-0000-00000000d{index:03d}'",
                           **overrides))  # fmt: skip
    assert scalar(seeded, "SELECT count(*) FROM run_core.agent_executions") == len(cases)


def test_execution_ids_are_unique(seeded: Connection) -> None:
    run(seeded, insert("agent_executions", EXECUTION))
    rejected = attempt(seeded, insert("agent_executions", EXECUTION))
    assert (rejected.sqlstate, rejected.constraint) == ("23505", "pk_agent_executions")


def test_execution_references_the_exact_version(seeded: Connection) -> None:
    # a second agent with its own version 1 and a different version 2 of agent one
    run(seeded, insert("agents", AGENT, agent_id=f"'{A2}'", key="'agent-two'"))
    run(seeded, insert("agent_versions", VERSION, version_id=f"'{V2}'", agent_id=f"'{A2}'"))
    cases = {
        "unknown version": {"version_id": "'00000000-0000-0000-0000-0000000000ff'"},
        "version of another agent": {"version_id": f"'{V2}'"},
        "wrong version number": {"agent_version": "2"},
        "unknown agent": {"agent_id": "'00000000-0000-0000-0000-0000000000fe'"},
    }
    for name, overrides in cases.items():
        rejected = attempt(seeded, insert("agent_executions", EXECUTION, **overrides))
        assert rejected.sqlstate == "23503", name
        assert rejected.constraint in {
            "fk_agent_executions_exact_version",
            "fk_agent_executions_agent_id_agents",
        }, name
    run(seeded, insert("agent_executions", EXECUTION))  # the exact reference is accepted


def test_restrict_keeps_referenced_rows_and_the_app_role_cannot_delete(
    seeded: Connection, owner_connection: Connection
) -> None:
    run(seeded, insert("agent_executions", EXECUTION))
    seeded.commit()
    for sql, constraint in (
        (f"DELETE FROM run_core.agents WHERE agent_id = '{A1}'", None),
        (f"DELETE FROM run_core.agent_versions WHERE version_id = '{V1}'", None),
    ):
        rejected = attempt(owner_connection, sql)  # even the owner cannot break a reference
        assert rejected.sqlstate == "23503"
        assert constraint is None
    refused = attempt(seeded, f"DELETE FROM run_core.agent_executions WHERE execution_id = '{E1}'")
    assert refused.sqlstate == "42501"  # the application role has no DELETE


# --- 2d. immutability and lifecycle triggers --------------------------------------------------


@pytest.mark.parametrize(
    ("assignment", "message"),
    [
        (f"agent_id = '{A2}'", "agents: identity columns are immutable"),
        ("key = 'other-key'", "agents: identity columns are immutable"),
        ("runtime_type = 'python'", "agents: identity columns are immutable"),
        ("role = 'supervisor'", "agents: identity columns are immutable"),
        ("created_at = created_at + interval '1 s'", "agents: identity columns are immutable"),
        ("revision = 0", "agents: revision counters never decrease"),
        ("last_version_number = 0", "agents: revision counters never decrease"),
    ],
)
def test_agent_triggers_protect_identity_and_counters(
    seeded: Connection, assignment: str, message: str
) -> None:
    rejected = attempt(seeded, f"UPDATE run_core.agents SET {assignment}")
    assert (rejected.sqlstate, rejected.message) == ("P0001", message)


def test_agent_archival_is_one_way(seeded: Connection) -> None:
    run(seeded, "UPDATE run_core.agents SET archived_at = now(), revision = 2")
    for assignment in ("archived_at = NULL", "archived_at = now() + interval '1 h'"):
        rejected = attempt(seeded, f"UPDATE run_core.agents SET {assignment}")
        assert rejected.message == "agents: an archived agent cannot be changed back"
    run(seeded, "UPDATE run_core.agents SET revision = 3")  # unrelated updates stay possible


def test_draft_content_may_change_but_not_identity(seeded: Connection) -> None:
    run(seeded, "UPDATE run_core.agent_versions SET display_name = 'New', "
        f"config = {CONFIG}, revision = 2")  # fmt: skip
    for assignment in (f"version_id = '{V2}'", f"agent_id = '{A2}'", "number = 2",
                       "created_at = created_at + interval '1 s'"):  # fmt: skip
        rejected = attempt(seeded, f"UPDATE run_core.agent_versions SET {assignment}")
        assert rejected.message == "agent_versions: identity columns are immutable"
    rejected = attempt(seeded, "UPDATE run_core.agent_versions SET revision = 1")
    assert rejected.message == "agent_versions: revision never decreases"


@pytest.mark.parametrize(
    "assignment",
    [
        "display_name = 'Changed'",
        "description = 'Changed'",
        "display_name_folded = 'changed'",
        "description_folded = 'changed'",
        "config_schema_version = 2",
        'config = \'{"input_schema": {"x": 1}, "output_schema": {}, '
        '"runtime_config": {}, "execution": {}}\'::jsonb',
    ],
)
def test_a_published_version_is_immutable(seeded: Connection, assignment: str) -> None:
    run(seeded, "UPDATE run_core.agent_versions SET status = 'published', published_at = now()")
    rejected = attempt(seeded, f"UPDATE run_core.agent_versions SET {assignment}")
    assert (rejected.sqlstate, rejected.message) == (
        "P0001",
        "agent_versions: a published version is immutable",
    )


def test_version_lifecycle_moves_forward_only(seeded: Connection) -> None:
    run(seeded, "UPDATE run_core.agent_versions SET status = 'published', published_at = now(), "
        "revision = 2")  # fmt: skip
    back = attempt(
        seeded, "UPDATE run_core.agent_versions SET status = 'draft', published_at = NULL"
    )
    assert back.message == "agent_versions: invalid lifecycle transition"
    moved = attempt(
        seeded, "UPDATE run_core.agent_versions SET published_at = now() + interval '1 h'"
    )
    assert moved.message == "agent_versions: published_at cannot change"
    run(seeded, "UPDATE run_core.agent_versions SET status = 'archived', archived_at = now(), "
        "revision = 3")  # fmt: skip
    for assignment in ("status = 'published'", "updated_at = now()", "revision = 4"):
        rejected = attempt(seeded, f"UPDATE run_core.agent_versions SET {assignment}")
        assert rejected.message == "agent_versions: an archived version is immutable"


def test_a_draft_can_be_archived_without_publishing(seeded: Connection) -> None:
    run(seeded, "UPDATE run_core.agent_versions SET status = 'archived', archived_at = now()")
    assert scalar(seeded, "SELECT status FROM run_core.agent_versions") == "archived"


def test_a_finished_execution_is_immutable_and_identity_never_changes(seeded: Connection) -> None:
    run(seeded, insert("agent_executions", EXECUTION))
    for assignment in ("started_at = now() - interval '1 h'",
                       "deadline_at = deadline_at + interval '1 h'", "agent_version = 2",
                       "correlation_id = 'corr-87654321'", "runtime_type = 'python'"):  # fmt: skip
        rejected = attempt(seeded, f"UPDATE run_core.agent_executions SET {assignment}")
        assert rejected.message == "agent_executions: identity columns are immutable"
    run(seeded, "UPDATE run_core.agent_executions SET status = 'completed', completed_at = now(), "
        "duration_ms = 3, input_tokens = 1, output_tokens = 2")  # fmt: skip
    for assignment in ("status = 'failed', error_code = 'X1', input_tokens = NULL, output_tokens = NULL",
                       "duration_ms = 4", "completed_at = now()"):  # fmt: skip
        rejected = attempt(seeded, f"UPDATE run_core.agent_executions SET {assignment}")
        assert rejected.message == "agent_executions: a finished execution is immutable"


# --- 3. runtime privileges: allowed, and denied -----------------------------------------------


def test_app_role_is_unprivileged_and_has_no_memberships(app: Connection) -> None:
    row = app.execute(
        text(
            "SELECT current_user, session_user, r.rolsuper, r.rolcreatedb, r.rolcreaterole, "
            "r.rolreplication, r.rolbypassrls, "
            "(SELECT count(*) FROM pg_auth_members WHERE member = r.oid) "
            "FROM pg_roles r WHERE r.rolname = current_user"
        )
    ).one()
    assert row[0] == row[1]
    assert row[2:7] == (False, False, False, False, False)
    assert row[7] == 0


def test_catalog_privileges_of_the_app_role(app: Connection) -> None:
    def has(table: str, privilege: str) -> bool:
        return bool(
            scalar(app, "SELECT has_table_privilege(current_user, :t, :p)", t=table, p=privilege)
        )

    for table in (f"run_core.{t}" for t in (*TABLES, ATTEMPTS)):
        assert [has(table, p) for p in ("SELECT", "INSERT", "UPDATE")] == [True] * 3
        assert not any(
            has(table, p) for p in ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")
        )
    meta = "run_core.alembic_version"
    assert has(meta, "SELECT")
    assert not any(has(meta, p) for p in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "TRIGGER"))
    assert scalar(app, "SELECT has_schema_privilege(current_user, 'run_core', 'USAGE')")
    for schema in ("run_core", "public"):
        assert not scalar(app, "SELECT has_schema_privilege(current_user, :s, 'CREATE')", s=schema)
    assert not scalar(app, "SELECT has_database_privilege(current_user, current_database(), "
                      "'CREATE')")  # fmt: skip
    assert not scalar(app, "SELECT has_database_privilege(current_user, current_database(), "
                      "'TEMPORARY')")  # fmt: skip


@pytest.mark.parametrize(
    "statement",
    [
        # migration metadata: read-only
        "INSERT INTO run_core.alembic_version (version_num) VALUES ('9999')",
        "UPDATE run_core.alembic_version SET version_num = '9999'",
        "DELETE FROM run_core.alembic_version",
        "TRUNCATE run_core.alembic_version",
        # business tables: no DELETE / TRUNCATE
        "DELETE FROM run_core.agents",
        "DELETE FROM run_core.agent_versions",
        "DELETE FROM run_core.agent_executions",
        "DELETE FROM run_core.agent_execution_attempts",
        "TRUNCATE run_core.agent_execution_attempts",
        "TRUNCATE run_core.agents CASCADE",
        "TRUNCATE run_core.agent_executions",
        # DDL
        "CREATE TABLE run_core.intruder (id integer)",
        "CREATE TABLE public.intruder (id integer)",
        "CREATE TEMP TABLE intruder (id integer)",
        "CREATE SCHEMA intruder",
        "DROP TABLE run_core.agent_executions",
        "ALTER TABLE run_core.agents ADD COLUMN intruder integer",
        "ALTER TABLE run_core.agents DISABLE TRIGGER ALL",
        "ALTER TABLE run_core.agents DROP CONSTRAINT ck_agents_role",
        "CREATE INDEX intruder ON run_core.agents (key)",
        "CREATE FUNCTION run_core.intruder() RETURNS integer LANGUAGE sql AS 'SELECT 1'",
        "CREATE TRIGGER intruder BEFORE UPDATE ON run_core.agents FOR EACH ROW "
        "EXECUTE FUNCTION run_core.guard_agents_update()",
        "DROP FUNCTION run_core.guard_agents_update()",
        "COMMENT ON TABLE run_core.agents IS 'intruder'",
    ],
)
def test_app_role_is_denied(app: Connection, statement: str) -> None:
    rejected = attempt(app, statement)
    assert rejected.sqlstate in {"42501"}, statement  # insufficient_privilege


def test_a_grant_attempt_by_the_app_role_changes_nothing(
    app: Connection, owner_connection: Connection
) -> None:
    run(app, "GRANT DELETE ON run_core.agents TO PUBLIC")  # PostgreSQL only warns: no grant option
    app.commit()
    leaked = owner_connection.execute(
        text(
            "SELECT count(*) FROM information_schema.role_table_grants "
            "WHERE table_schema = 'run_core' AND grantee = 'PUBLIC'"
        )
    ).scalar_one()
    assert leaked == 0


def test_app_role_cannot_become_the_owner(app: Connection, target: MigrationTarget) -> None:
    assert attempt(app, f'SET ROLE "{target.owner_role}"').sqlstate == "42501"
    assert attempt(app, f'SET ROLE "{target.user}"').sqlstate == "42501"


def test_migration_login_holds_no_ddl_or_table_rights_of_its_own(
    migrator_engine: Engine, target: MigrationTarget
) -> None:
    with migrator_engine.connect() as connection:
        for table in (*TABLES, ATTEMPTS):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert not scalar(
                    connection,
                    "SELECT has_table_privilege(current_user, c.oid, :p) FROM pg_class c "
                    "WHERE c.relnamespace = 'run_core'::regnamespace AND c.relname = :t",
                    t=table,
                    p=privilege,
                )
        assert not scalar(
            connection, "SELECT has_schema_privilege(current_user, 'run_core', 'CREATE')"
        )
        denied = attempt(connection, "CREATE TABLE run_core.intruder (id integer)")
        assert denied.sqlstate == "42501"
        # ... but it can reach the owner role through an explicit SET ROLE (no inheritance)
        run(connection, f'SET ROLE "{target.owner_role}"')
        assert scalar(connection, "SELECT current_user") == target.owner_role


def test_trigger_functions_are_not_executable_by_public(app: Connection) -> None:
    for function in ("guard_agents_update", "guard_agent_versions_update",
                     "guard_agent_executions_update"):  # fmt: skip
        assert not scalar(
            app, "SELECT has_function_privilege(current_user, :f, 'EXECUTE')",
            f=f"run_core.{function}()",
        )  # fmt: skip


# --- the runtime path: async SQLAlchemy on the explicit selector loop --------------------------


def test_async_runtime_path_on_the_selector_loop(pg_settings: object) -> None:
    from support.database_settings import IntegrationTestDatabaseSettings

    assert isinstance(pg_settings, IntegrationTestDatabaseSettings)

    async def exercise() -> tuple[str, str, str]:
        engine = async_app_engine(pg_settings)
        try:
            async with engine.connect() as connection:
                who = (await connection.execute(text("SELECT current_user"))).scalar_one()
                revision = (
                    await connection.execute(
                        text("SELECT version_num FROM run_core.alembic_version")
                    )
                ).scalar_one()
                try:
                    await connection.execute(text("DELETE FROM run_core.agents"))
                except DBAPIError as exc:
                    denied = str(exc.orig.sqlstate)  # type: ignore[union-attr]
                else:
                    denied = "allowed"
                return who, revision, denied
        finally:
            await engine.dispose()

    who, revision, denied = run_async(exercise())
    assert who == pg_settings.app_user
    assert revision == HEAD
    assert denied == "42501"
