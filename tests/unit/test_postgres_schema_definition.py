"""Schema definition checks that need no database (memory-side; PostgreSQL checks live in
tests/integration/postgres)."""

import ast
from pathlib import Path
from typing import Any

import pytest
from support.database_settings import IntegrationTestDatabaseSettings

from run_agentic.api.database_config import migration_target_from_settings
from run_agentic.core.config import MigrationSettings
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget
from run_agentic.infrastructure.postgres.models import SCHEMA, Base
from run_agentic.infrastructure.postgres.schema_version import (
    EXPECTED_SCHEMA_REVISION,
    SCHEMA_NAME,
)

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "Zq9!t3st/p@ss:w\"rd'%20\\x"


def test_all_tables_live_in_run_core() -> None:
    assert SCHEMA == SCHEMA_NAME == "run_core"
    assert {t.fullname for t in Base.metadata.tables.values()} == {
        "run_core.agents",
        "run_core.agent_versions",
        "run_core.agent_executions",
        "run_core.agent_execution_attempts",  # revision 0002
        "run_core.prompts",  # revision 0003 from here
        "run_core.prompt_versions",
        "run_core.tools",
        "run_core.tool_versions",
        "run_core.tool_invocations",
        "run_core.agent_delegations",  # revision 0004
        "run_core.workflow_runs",  # revision 0006 from here
        "run_core.workflow_run_executions",
        "run_core.workflow_checkpoints",
        "run_core.execution_requests",
        "run_core.run_budget_reservations",
    }


def test_constraint_and_index_names_fit_the_63_byte_limit_and_follow_the_convention() -> None:
    names = [c.name for t in Base.metadata.tables.values() for c in t.constraints if c.name]
    names += [i.name for t in Base.metadata.tables.values() for i in t.indexes if i.name]
    assert names
    assert all(len(name.encode()) <= 63 for name in names)
    assert all(name.startswith(("pk_", "uq_", "ck_", "fk_", "ix_")) for name in names)


def test_executions_reference_the_exact_version_with_a_composite_foreign_key() -> None:
    table = Base.metadata.tables["run_core.agent_executions"]
    fk = next(
        c for c in table.foreign_key_constraints if c.name == "fk_agent_executions_exact_version"
    )
    assert [c.name for c in fk.columns] == ["version_id", "agent_id", "agent_version"]
    assert [e.target_fullname for e in fk.elements] == [
        "run_core.agent_versions.version_id",
        "run_core.agent_versions.agent_id",
        "run_core.agent_versions.number",
    ]


def test_expected_revision_is_the_migration_head_of_a_linear_history() -> None:
    revisions: dict[str, str | None] = {}
    for path in (ROOT / "migrations" / "versions").glob("*.py"):
        module = ast.parse(path.read_text(encoding="utf-8"))
        found: dict[str, Any] = {}
        for node in module.body:
            if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") in {
                "revision",
                "down_revision",
            }:
                found[node.target.id] = ast.literal_eval(node.value)  # type: ignore[arg-type,union-attr]
        revisions[found["revision"]] = found["down_revision"]
    assert revisions == {
        "0001": None,
        "0002": "0001",
        "0003": "0002",
        "0004": "0003",
        "0005": "0004",
        "0006": "0005",
    }  # one linear chain
    heads = set(revisions) - {down for down in revisions.values() if down}
    assert heads == {EXPECTED_SCHEMA_REVISION}


def test_tool_invocations_have_no_column_for_a_payload_or_an_address() -> None:
    table = Base.metadata.tables["run_core.tool_invocations"]
    assert {c.name for c in table.columns} == {
        "execution_id", "sequence", "tool_key", "tool_version", "tool_version_id", "kind",
        "side_effect", "state", "outcome", "dispatched", "error_code", "announced_at",
        "resolved_at", "duration_ms", "argument_bytes", "result_bytes",
    }  # fmt: skip


def test_alembic_configuration_holds_no_connection_details() -> None:
    text = (ROOT / "alembic.ini").read_text(encoding="utf-8").lower()
    assert "sqlalchemy.url" not in text
    assert "password" not in text
    assert "://" not in text


def test_migration_target_never_reveals_its_password() -> None:
    target = MigrationTarget("h", 5432, "db_test", "mig", PASSWORD, "owner", "app")
    assert PASSWORD not in repr(target) + str(target)
    assert target == MigrationTarget("h", 5432, "db_test", "mig", "another", "owner", "app")


@pytest.mark.parametrize(
    "bad",
    [{"host": ""}, {"port": 0}, {"database": ""}, {"user": ""}, {"password": ""},
     {"owner_role": "mig"}, {"app_role": "owner"}],
)  # fmt: skip
def test_migration_target_validation_names_the_field_without_values(bad: dict[str, object]) -> None:
    values: dict[str, object] = {
        "host": "h", "port": 5432, "database": "db", "user": "mig", "password": PASSWORD,
        "owner_role": "owner", "app_role": "app",
    }  # fmt: skip
    with pytest.raises(ValueError, match="Invalid migration target") as excinfo:
        MigrationTarget(**{**values, **bad})  # type: ignore[arg-type]
    assert PASSWORD not in str(excinfo.value)


def test_target_from_migration_settings_keeps_roles_and_hides_the_secret() -> None:
    settings = MigrationSettings(
        _env_file=None,
        database_user="run_agentic_migrator",
        database_password=PASSWORD,
    )
    target = migration_target_from_settings(settings)
    assert (target.user, target.owner_role, target.app_role) == (
        "run_agentic_migrator",
        "run_agentic_owner",
        "run_agentic_app",
    )
    assert target.password == PASSWORD
    assert PASSWORD not in repr(target)


def test_integration_settings_map_to_a_target() -> None:
    from support.postgres import migration_target

    settings = IntegrationTestDatabaseSettings(
        _env_file=None,
        app_user="run_agentic_test_app",
        app_password="a-password",
        migrator_user="run_agentic_test_migrator",
        migrator_password="m-password",
    )
    target = migration_target(settings)
    assert (target.database, target.user, target.app_role) == (
        "run_agentic_test",
        "run_agentic_test_migrator",
        "run_agentic_test_app",
    )
