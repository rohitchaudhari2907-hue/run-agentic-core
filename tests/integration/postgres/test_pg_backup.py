"""The documented backup command works as written (against the disposable test database).

Backup only: ``pg_dump`` as the migrator login switching to the owner role (``--role``), exactly
as ``docs/database/setup.md`` describes. A *restore* needs a separate, empty database, which the
test roles cannot create (no CREATEDB; the superuser is never used by tests), so a restore is
**not** exercised here - see the limitation recorded in specification 003.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from support.database_settings import IntegrationTestDatabaseSettings

from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

BIN = Path(r"C:\Program Files\PostgreSQL\17\bin")


def tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    candidate = BIN / f"{name}.exe"
    return str(candidate) if candidate.exists() else None


def test_pg_dump_as_owner_role_produces_a_readable_archive(
    pg_settings: IntegrationTestDatabaseSettings,
    target: MigrationTarget,
    schema_at_head: None,
    tmp_path: Path,
) -> None:
    pg_dump, pg_restore = tool("pg_dump"), tool("pg_restore")
    if pg_dump is None or pg_restore is None:
        pytest.skip("PostgreSQL client tools are not installed")
    archive = tmp_path / "run_agentic_test.dump"
    env = {**os.environ, "PGPASSWORD": pg_settings.migrator_password.get_secret_value()}
    dumped = subprocess.run(  # noqa: S603
        [pg_dump, "-h", pg_settings.host, "-p", str(pg_settings.port), "-U", pg_settings.migrator_user,
         f"--role={target.owner_role}", "-Fc", "-n", "run_core", "-f", str(archive), pg_settings.name],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )  # fmt: skip
    assert dumped.returncode == 0, dumped.stderr.replace(env["PGPASSWORD"], "***")
    listing = subprocess.run(  # noqa: S603  (reads the archive's table of contents only)
        [pg_restore, "--list", str(archive)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert listing.returncode == 0
    for table in ("agents", "agent_versions", "agent_executions", "alembic_version"):
        assert f" TABLE run_core {table} " in listing.stdout
    assert pg_settings.migrator_password.get_secret_value() not in listing.stdout
