"""Revision 0003 (M5 prompts, tools, tool invocations) on the disposable PostgreSQL database.

* Upgrade from 0002 with representative M4 rows already present: every row survives unchanged,
  reads back through the repositories, and gains no invented tool call.
* Constraints, triggers and runtime-role privileges of the five new tables.
* Downgrade 0003 -> 0002 and re-upgrade, only behind the disposable-database guard.

The database is left at head (0003).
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

from run_agentic.domain.executions import ExecutionRecordStatus
from run_agentic.domain.tools import ToolRef
from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository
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

NEW_TABLES = ("prompts", "prompt_versions", "tools", "tool_versions", "tool_invocations")
T1 = "00000000-0000-0000-0000-0000000000f1"
TV1 = "00000000-0000-0000-0000-0000000000f2"
P1 = "00000000-0000-0000-0000-0000000000f3"
PV1 = "00000000-0000-0000-0000-0000000000f4"
_IDENTITY = {
    "revision": "1", "last_version_number": "1", "created_at": "now()", "updated_at": "now()",
    "archived_at": "NULL",
}  # fmt: skip
_VERSION = {
    "number": "1", "status": "'draft'", "display_name": "'N'", "description": "'D'",
    "display_name_folded": "'n'", "description_folded": "'d'", "config_schema_version": "1",
    "revision": "1", "created_at": "now()", "updated_at": "now()", "published_at": "NULL",
    "archived_at": "NULL",
}  # fmt: skip
TOOL = {"tool_id": f"'{T1}'", "key": "'add-numbers'", "kind": "'python'", **_IDENTITY}
TOOL_VERSION = {
    "version_id": f"'{TV1}'", "tool_id": f"'{T1}'", **_VERSION,
    "config": "'{\"input_schema\": {}, \"output_schema\": {}, \"side_effect\": \"none\", "
              "\"requires_approval\": false, \"binding\": {}}'::jsonb",
}  # fmt: skip
PROMPT = {"prompt_id": f"'{P1}'", "key": "'support'", **_IDENTITY}
PROMPT_VERSION = {
    "version_id": f"'{PV1}'", "prompt_id": f"'{P1}'", **_VERSION,
    "config": "'{\"system\": \"x\", \"variables\": []}'::jsonb",
}  # fmt: skip
CALL = {
    "execution_id": f"'{E1}'", "sequence": "1", "tool_key": "'add-numbers'", "tool_version": "1",
    "tool_version_id": f"'{TV1}'", "kind": "'python'", "side_effect": "'none'",
    "state": "'in_flight'", "dispatched": "true", "announced_at": "now()",
}  # fmt: skip
UNKNOWN_VERSION = {"tool_version": "NULL", "tool_version_id": "NULL", "kind": "NULL",
                   "side_effect": "NULL"}  # fmt: skip
DENIAL = {"state": "'resolved'", "outcome": "'not_dispatched'", "dispatched": "false",
          "error_code": "'TOOL_NOT_PERMITTED'", "resolved_at": "now()"}  # fmt: skip
SUCCESS = {"state": "'resolved'", "outcome": "'succeeded'", "resolved_at": "now()"}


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
        ("agent_executions", EXECUTION),
        ("tools", TOOL),
        ("tool_versions", TOOL_VERSION),
        ("prompts", PROMPT),
        ("prompt_versions", PROMPT_VERSION),
    ):
        run(app, insert(table, row))
    return app


@pytest.fixture
def at_head_afterwards(alembic_cfg: Config) -> Iterator[None]:
    command.upgrade(alembic_cfg, "head")
    yield
    command.upgrade(alembic_cfg, "head")


# --- catalogue ------------------------------------------------------------------------------------


def _names(prefix: str, names: str) -> set[str]:
    return {f"{kind}_{prefix}_{name}" for kind, name in (n.split(":") for n in names.split())}


EXPECTED_CONSTRAINTS = {
    table: {f"pk_{table}", f"uq_{table}_key"}
    | _names(table, "ck:key_format ck:revision_positive ck:last_version_number_non_negative")
    for table in ("prompts", "tools")
}
EXPECTED_CONSTRAINTS["tools"] |= {"ck_tools_kind"}
for _table, _column, _parent in (
    ("prompt_versions", "prompt_id", "prompts"),
    ("tool_versions", "tool_id", "tools"),
):
    EXPECTED_CONSTRAINTS[_table] = {
        f"pk_{_table}",
        f"fk_{_table}_{_column}_{_parent}",
        f"uq_{_table}_{_column}_number",
        f"uq_{_table}_version_id_{_column}_number",
    } | _names(
        _table,
        "ck:number_positive ck:status ck:revision_positive ck:config_schema_version_positive "
        "ck:config_shape ck:lifecycle_timestamps",
    )
EXPECTED_CONSTRAINTS["tool_versions"] |= {
    "uq_tool_versions_version_id_number",
    "ck_tool_versions_contract_hash_format",
    "ck_tool_versions_contract_hash_not_on_draft",
}
EXPECTED_CONSTRAINTS["tool_invocations"] = {
    "pk_tool_invocations",
    "fk_tool_invocations_execution_id_agent_executions",
    "fk_tool_invocations_exact_version",
} | _names(
    "tool_invocations",
    "ck:sequence_positive ck:tool_key_format ck:tool_version_positive ck:kind ck:side_effect "
    "ck:version_together ck:dispatch_names_version ck:state ck:outcome ck:state_matches_outcome "
    "ck:dispatch_state ck:in_flight_shape ck:error_code_matches_outcome ck:error_code_format "
    "ck:non_negative",
)


def test_every_new_constraint_exists(owner_connection: Connection) -> None:
    found: dict[str, set[str]] = {}
    rows = owner_connection.execute(
        text(
            "SELECT c.relname, con.conname FROM pg_constraint con "
            "JOIN pg_class c ON c.oid = con.conrelid WHERE c.relnamespace = 'run_core'::regnamespace"
        )
    )
    for table, name in rows:
        if table in NEW_TABLES:
            found.setdefault(table, set()).add(name)
    assert found == EXPECTED_CONSTRAINTS


def test_runtime_role_privileges_on_the_new_tables(app: Connection) -> None:
    for table in NEW_TABLES:
        granted = {
            p: scalar(
                app, "SELECT has_table_privilege(current_user, :t, :p)", t=f"run_core.{table}", p=p
            )
            for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
        }
        assert {p for p, has in granted.items() if has} == {"SELECT", "INSERT", "UPDATE"}, table
        for statement in (f"DELETE FROM run_core.{table}", f"DROP TABLE run_core.{table}"):
            assert rejected_by_database(app, statement).sqlstate == "42501", statement
        assert not scalar(
            app,
            "SELECT has_function_privilege(current_user, :f, 'EXECUTE')",
            f=f"run_core.guard_{table}_update()",
        )


def test_migration_login_has_no_rights_of_its_own_on_the_new_tables(
    migrator_engine: Engine,
) -> None:
    with migrator_engine.connect() as connection:
        for table in NEW_TABLES:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert not scalar(
                    connection,
                    "SELECT has_table_privilege(current_user, c.oid, :p) FROM pg_class c "
                    "WHERE c.relnamespace = 'run_core'::regnamespace AND c.relname = :t",
                    t=table,
                    p=privilege,
                )


# --- the invocation record ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {},  # announced
        SUCCESS,
        {**DENIAL, **UNKNOWN_VERSION},  # not pinned: nothing about a version is known
        {**DENIAL, **UNKNOWN_VERSION, "tool_version": "3"},  # pinned, but it could not be read
        {**DENIAL},  # refused by policy after the version was read
    ],
    ids=["in-flight", "succeeded", "unpinned-denial", "unread-denial", "policy-denial"],
)
def test_the_valid_record_shapes_are_accepted(
    seeded: Connection, overrides: dict[str, str]
) -> None:
    run(seeded, insert("tool_invocations", CALL, **overrides))


@pytest.mark.parametrize(
    ("overrides", "sqlstate", "constraint"),
    [
        (UNKNOWN_VERSION, "23514", "dispatch_names_version"),
        ({**SUCCESS, **UNKNOWN_VERSION}, "23514", "dispatch_names_version"),
        ({"kind": "NULL"}, "23514", "version_together"),
        ({"dispatched": "false"}, "23514", "dispatch_state"),
        ({**DENIAL, "dispatched": "true"}, "23514", "dispatch_state"),
        ({**SUCCESS, "error_code": "'TOOL_REJECTED'"}, "23514", "error_code_matches_outcome"),
        ({**DENIAL, "error_code": "NULL"}, "23514", "error_code_matches_outcome"),
        ({"state": "'resolved'"}, "23514", "state_matches_outcome"),
        ({**SUCCESS, "resolved_at": "NULL"}, "23514", "state_matches_outcome"),
        ({"duration_ms": "1"}, "23514", "in_flight_shape"),
        ({"tool_version": "2"}, "23503", "exact_version"),  # not that version's number
        ({"tool_version_id": "'00000000-0000-0000-0000-00000000dead'"}, "23503", "exact_version"),
        ({"execution_id": "'00000000-0000-0000-0000-00000000dead'"}, "23503",
         "execution_id_agent_executions"),
    ],
)  # fmt: skip
def test_invalid_records_are_rejected(
    seeded: Connection, overrides: dict[str, str], sqlstate: str, constraint: str
) -> None:
    rejected = rejected_by_database(seeded, insert("tool_invocations", CALL, **overrides))
    prefix = "ck" if sqlstate == "23514" else "fk"
    assert (rejected.sqlstate, rejected.constraint) == (
        sqlstate,
        f"{prefix}_tool_invocations_{constraint}",
    )


def test_a_call_is_resolved_exactly_once_and_never_rewritten(seeded: Connection) -> None:
    run(seeded, insert("tool_invocations", CALL))
    update = "UPDATE run_core.tool_invocations SET "
    for change in ("tool_key = 'other-tool'", "announced_at = now() - interval '1 s'",
                   "argument_bytes = 1"):  # fmt: skip
        assert rejected_by_database(seeded, update + change).sqlstate == "P0001", change
    run(seeded, update + "state = 'resolved', outcome = 'succeeded', resolved_at = now()")
    for change in (
        "outcome = 'rejected', error_code = 'TOOL_REJECTED'",
        "state = 'in_flight', outcome = NULL, resolved_at = NULL",
        "duration_ms = 1",
    ):
        assert rejected_by_database(seeded, update + change).sqlstate == "P0001", change


@pytest.mark.parametrize("registry", ["tool", "prompt"])
def test_published_registry_content_is_immutable_and_one_draft_is_allowed(
    seeded: Connection, registry: str
) -> None:
    versions = f"run_core.{registry}_versions"
    row = TOOL_VERSION if registry == "tool" else PROMPT_VERSION
    second = insert(
        f"{registry}_versions",
        row,
        version_id="'00000000-0000-0000-0000-00000000f009'",
        number="2",
    )
    rejected = rejected_by_database(seeded, second)
    assert rejected.constraint == f"uq_{registry}_versions_one_draft_per_{registry}"
    run(seeded, f"UPDATE {versions} SET status = 'published', published_at = now()")
    changes = ["display_name = 'other'", "config = config || '{\"x\": 1}'", "number = 9",
               "status = 'draft', published_at = NULL"]  # fmt: skip
    if registry == "tool":
        changes.append(f"contract_hash = '{'a' * 64}'")
    for change in changes:
        assert rejected_by_database(seeded, f"UPDATE {versions} SET {change}").sqlstate == "P0001"
    identity = f"UPDATE run_core.{registry}s SET key = 'renamed'"
    assert rejected_by_database(seeded, identity).sqlstate == "P0001"


def test_contract_hash_is_only_stored_outside_drafts(seeded: Connection) -> None:
    rejected = rejected_by_database(
        seeded, f"UPDATE run_core.tool_versions SET contract_hash = '{'a' * 64}'"
    )
    assert rejected.constraint == "ck_tool_versions_contract_hash_not_on_draft"


# --- upgrade from a representative 0002 state -----------------------------------------------------

PINNED_CONFIG = (
    '\'{"input_schema": {}, "output_schema": {}, '
    '"runtime_config": {"prompt": {"key": "support", "version": 3, '
    '"variables": {"tone": "calm"}}}, "tools": [{"key": "add-numbers", "version": 2}], '
    '"execution": {"timeout_seconds": 5}}\'::jsonb'
)
A2 = "00000000-0000-0000-0000-0000000000a2"
V2 = "00000000-0000-0000-0000-0000000000b2"
E2 = "00000000-0000-0000-0000-0000000000c2"
E3 = "00000000-0000-0000-0000-0000000000c3"
_SNAPSHOT = "SELECT to_jsonb(t) FROM run_core.{table} t ORDER BY to_jsonb(t)::text"  # whole rows
OLD_TABLES = ("agents", "agent_versions", "agent_executions", "agent_execution_attempts")


def snapshot(connection: Connection) -> dict[str, list[Any]]:
    found = {
        table: [r[0] for r in connection.execute(text(_SNAPSHOT.format(table=table)))]
        for table in OLD_TABLES
    }
    connection.rollback()
    return found


async def test_upgrade_from_0002_keeps_every_row_readable_and_invents_nothing(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    pg_config: PostgresConfig,
    clean_tables: None,
) -> None:
    command.downgrade(alembic_cfg, "0002")  # guarded: drops only what revision 0003 added
    assert revisions(owner_connection) == ["0002"]
    done = {"status": "'completed'", "completed_at": "now()", "duration_ms": "2.5"}
    llm = {
        "provider": "'fake'", "model": "'primary'", "attempt_count": "1",
        "fallback_used": "false", "usage_status": "'reported'", "input_tokens": "5",
        "output_tokens": "1",
    }  # fmt: skip
    attempt = {
        "execution_id": f"'{E2}'", "attempt_number": "1", "provider": "'fake'",
        "model": "'primary'", "dispatched": "true", "outcome": "'succeeded'",
        "started_at": "now()", "duration_ms": "1.5", "input_tokens": "5", "output_tokens": "1",
    }  # fmt: skip
    pinned = {"version_id": f"'{V2}'", "agent_id": f"'{A2}'", "config": PINNED_CONFIG,
              "config_schema_version": "2", "status": "'published'",
              "published_at": "now()"}  # fmt: skip
    pinned_run = {"agent_id": f"'{A2}'", "version_id": f"'{V2}'"}
    for statement in (
        insert("agents", AGENT),  # legacy inline agent, no pins
        insert("agent_versions", VERSION),
        insert("agents", AGENT, agent_id=f"'{A2}'", key="'pinned-agent'"),
        insert("agent_versions", VERSION, **pinned),
        insert("agent_executions", EXECUTION, **done),  # no tool calls
        insert("agent_executions", EXECUTION, execution_id=f"'{E2}'", **pinned_run, **done, **llm),
        insert("agent_executions", EXECUTION, execution_id=f"'{E3}'", **pinned_run),  # running
        insert("agent_execution_attempts", attempt),
    ):
        run(owner_connection, statement)
    owner_connection.commit()
    before = snapshot(owner_connection)

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0003"]
    assert snapshot(owner_connection) == before  # not one existing value changed
    for table in NEW_TABLES:
        assert scalar(owner_connection, f"SELECT count(*) FROM run_core.{table}") == 0
    owner_connection.rollback()
    command.check(alembic_cfg)

    database = PostgresDatabase(pg_config)  # the application role, through the repositories
    try:
        agents = PostgresAgentRepository(database)
        legacy = await agents.get_snapshot(UUID(A1))
        assert legacy is not None
        assert (legacy.versions[0].version_id, legacy.versions[0].config.tools) == (UUID(V1), ())
        kept = await agents.get_snapshot(UUID(A2))
        assert kept is not None
        config = kept.versions[0].config
        assert config.tools == (ToolRef("add-numbers", 2),)
        assert config.runtime_config["prompt"]["variables"]["tone"] == "calm"  # type: ignore[index]
        history = PostgresExecutionHistoryRepository(database)
        for execution_id, status, attempts in (
            (E1, ExecutionRecordStatus.COMPLETED, 0),
            (E2, ExecutionRecordStatus.COMPLETED, 1),
            (E3, ExecutionRecordStatus.RUNNING, 0),
        ):
            record = await history.get(UUID(execution_id))
            assert record is not None
            assert record.status is status
            assert len(await history.get_attempts(record.execution_id)) == attempts
            assert await history.list_calls(execution_id) == ()
    finally:
        await database.aclose()


# --- guarded downgrade ----------------------------------------------------------------------------


def test_offline_downgrade_is_refused(alembic_cfg: Config) -> None:
    with pytest.raises(RuntimeError, match="offline"):
        command.downgrade(alembic_cfg, "0003:0002", sql=True)


def test_the_guard_blocks_the_0003_downgrade_without_the_disposable_marker(
    at_head_afterwards: None,
    alembic_cfg: Config,
    owner_connection: Connection,
    target: MigrationTarget,
) -> None:
    owner_connection.execute(text(f'COMMENT ON DATABASE "{target.database}" IS NULL'))
    owner_connection.commit()
    try:
        with pytest.raises(UnsafeTestDatabaseError):
            command.downgrade(alembic_cfg, "0002")
        assert revisions(owner_connection) == ["0003"]
        assert scalar(owner_connection, "SELECT to_regclass('run_core.tool_invocations')")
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
        ("tools", TOOL),
        ("tool_versions", TOOL_VERSION),
        ("tool_invocations", CALL),
        ("prompts", PROMPT),
        ("prompt_versions", PROMPT_VERSION),
    ):
        run(owner_connection, insert(table, row))
    owner_connection.commit()
    before = snapshot(owner_connection)

    command.downgrade(alembic_cfg, "0002")
    assert revisions(owner_connection) == ["0002"]
    for table in NEW_TABLES:
        assert scalar(owner_connection, f"SELECT to_regclass('run_core.{table}')") is None
        assert (
            scalar(
                owner_connection,
                "SELECT count(*) FROM pg_proc WHERE proname = :n",
                n=f"guard_{table}_update",
            )
            == 0
        )
    owner_connection.rollback()
    assert snapshot(owner_connection) == before

    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0003"]
    for table in NEW_TABLES:
        assert scalar(owner_connection, f"SELECT count(*) FROM run_core.{table}") == 0
    owner_connection.rollback()
    command.check(alembic_cfg)


def test_the_database_ends_at_head(alembic_cfg: Config, owner_connection: Connection) -> None:
    command.upgrade(alembic_cfg, "head")
    assert revisions(owner_connection) == ["0003"]
