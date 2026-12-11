"""Guard for destructive database operations (TRUNCATE, downgrade, DROP).

A destructive operation is allowed only when **all** of the following agree: the connected
database is the configured one and its name ends in ``_test``; the *login* role (``session_user``,
which ``SET ROLE`` does not change) is the configured one; and the database carries the
disposable-test marker comment written by ``scripts/db/bootstrap.sql``. Any single mismatch
refuses. Error messages never echo the comment text. The development database
(``run_agentic_db``) can never satisfy this rule, so downgrades never run against it.
"""

from typing import Final

from sqlalchemy import Connection, text

from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

DISPOSABLE_TEST_DATABASE_MARKER: Final = "run-agentic disposable test database"
TEST_DATABASE_SUFFIX: Final = "_test"


class UnsafeTestDatabaseError(RuntimeError):
    """Raised when a destructive operation is not provably aimed at the disposable test DB."""


def verify_disposable_test_database(
    *,
    connected_database: str,
    connected_login_role: str,
    database_comment: str | None,
    expected_database: str,
    expected_login_role: str,
) -> None:
    if not expected_database.endswith(TEST_DATABASE_SUFFIX):
        msg = f"Refusing: the expected database name must end with {TEST_DATABASE_SUFFIX!r}."
        raise UnsafeTestDatabaseError(msg)
    if connected_database != expected_database:
        msg = "Refusing: the connected database is not the configured test database."
        raise UnsafeTestDatabaseError(msg)
    if not connected_database.endswith(TEST_DATABASE_SUFFIX):
        msg = f"Refusing: the connected database name must end with {TEST_DATABASE_SUFFIX!r}."
        raise UnsafeTestDatabaseError(msg)
    if connected_login_role != expected_login_role:
        msg = "Refusing: the connected login role is not the configured test role."
        raise UnsafeTestDatabaseError(msg)
    if database_comment != DISPOSABLE_TEST_DATABASE_MARKER:
        msg = "Refusing: the database does not carry the disposable-test marker."
        raise UnsafeTestDatabaseError(msg)


_IDENTITY = text(
    "SELECT current_database(), session_user, "
    "shobj_description((SELECT oid FROM pg_database WHERE datname = current_database()), "
    "'pg_database')"
)


def ensure_destructive_allowed(connection: Connection, target: MigrationTarget) -> None:
    """Read the connected identity from the server and apply the guard."""
    database, login_role, comment = connection.execute(_IDENTITY).one()
    verify_disposable_test_database(
        connected_database=database,
        connected_login_role=login_role,
        database_comment=comment,
        expected_database=target.database,
        expected_login_role=target.user,
    )
