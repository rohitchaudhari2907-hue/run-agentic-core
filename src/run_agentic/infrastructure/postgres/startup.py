"""Startup verification and readiness probing for the PostgreSQL backend.

``verify_database_startup`` runs once before the application serves traffic and reports a **fixed
vocabulary reason** (``StartupFailedError.reason``); it never includes driver text, hosts, users,
SQL or credentials. It checks, in this order: connectivity and authentication, that the runtime
role is not over-privileged, and that the schema revision equals the revision this build requires
(strict equality: missing, older and newer all refuse). It never migrates and never falls back.

``PostgresReadinessProbe`` is the lightweight, repeatable subset used by ``/health/ready``.
"""

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from run_agentic.application.ports import ReadinessReport
from run_agentic.domain.errors import (
    PersistenceError,
    PersistenceUnavailableError,
    StartupFailedError,
)
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.errors import sqlstate_of
from run_agentic.infrastructure.postgres.schema_version import EXPECTED_SCHEMA_REVISION

logger = logging.getLogger(__name__)

UNAVAILABLE: Final = "DATABASE_UNAVAILABLE"
AUTH_FAILED: Final = "DATABASE_AUTH_FAILED"
SCHEMA_MISSING: Final = "DATABASE_SCHEMA_MISSING"
SCHEMA_INCOMPATIBLE: Final = "DATABASE_SCHEMA_INCOMPATIBLE"
ROLE_TOO_PRIVILEGED: Final = "DATABASE_ROLE_TOO_PRIVILEGED"

_AUTH_STATES: Final = frozenset({"28P01", "28000"})
_ROLE_SQL: Final = text(
    "SELECT r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolreplication, r.rolbypassrls, "
    "has_database_privilege(current_database(), 'CREATE'), "
    "has_schema_privilege('public', 'CREATE'), "
    "(SELECT has_schema_privilege(n.oid, 'CREATE') FROM pg_namespace n "
    "WHERE n.nspname = 'run_core') "
    "FROM pg_roles r WHERE r.rolname = current_user"
)
_TABLE_SQL: Final = text("SELECT to_regclass('run_core.alembic_version') IS NOT NULL")
_REVISION_SQL: Final = text("SELECT version_num FROM run_core.alembic_version")


def is_over_privileged(row: tuple[Any, ...]) -> bool:
    """True if the role could change the schema or the cluster: superuser, createdb, createrole,
    replication, bypassrls, or CREATE on the database, ``public`` or ``run_core``."""
    return any(bool(flag) for flag in row)


def classify_revisions(revisions: list[str]) -> str | None:
    """``None`` if exactly the expected revision is stored, else the refusal reason."""
    if not revisions:
        return SCHEMA_MISSING
    return None if revisions == [EXPECTED_SCHEMA_REVISION] else SCHEMA_INCOMPATIBLE


def classify_connection_failure(exc: BaseException) -> str:
    """Map a driver failure to ``DATABASE_AUTH_FAILED`` or ``DATABASE_UNAVAILABLE``."""
    if sqlstate_of(exc) in _AUTH_STATES:
        return AUTH_FAILED
    # Connection-phase errors carry no SQLSTATE in every driver version; the text is inspected
    # here only to choose a reason and is never logged or returned.
    if "authentication failed" in str(getattr(exc, "orig", exc)).lower():
        return AUTH_FAILED
    return UNAVAILABLE


async def verify_database_startup(database: PostgresDatabase, *, timeout_seconds: float) -> None:
    try:
        async with asyncio.timeout(timeout_seconds), database.engine.connect() as connection:
            role = (await connection.execute(_ROLE_SQL)).one_or_none()
            if role is None or is_over_privileged(tuple(v for v in role[:7])):
                raise StartupFailedError(ROLE_TOO_PRIVILEGED)
            if role[7] is None or not (await connection.execute(_TABLE_SQL)).scalar_one():
                raise StartupFailedError(SCHEMA_MISSING)
            revisions = list((await connection.execute(_REVISION_SQL)).scalars())
    except StartupFailedError:
        raise
    except TimeoutError:
        raise StartupFailedError(UNAVAILABLE) from None
    except SQLAlchemyError as exc:
        raise StartupFailedError(classify_connection_failure(exc)) from None
    except OSError:
        raise StartupFailedError(UNAVAILABLE) from None
    reason = classify_revisions(revisions)
    if reason is not None:
        raise StartupFailedError(reason)


class PostgresReadinessProbe:
    """Cheap, repeatable check on a pooled connection (revalidated by pre-ping). The caller bounds
    it with a timeout; cancellation invalidates the connection (see ``PostgresDatabase``)."""

    def __init__(self, database: PostgresDatabase) -> None:
        self._database = database

    async def check(self) -> ReadinessReport:
        try:
            async with self._database.read_tx() as session:
                present = (await session.execute(_TABLE_SQL)).scalar_one()
                revisions: list[str] = (
                    list((await session.execute(_REVISION_SQL)).scalars()) if present else []
                )
        except (PersistenceUnavailableError, PersistenceError):
            return _report(database="unavailable")
        reason = classify_revisions(revisions)
        if reason is None:
            return _report()
        return _report(
            schema="schema_missing" if reason == SCHEMA_MISSING else "schema_incompatible"
        )


def _report(*, database: str = "ok", schema: str = "ok") -> ReadinessReport:
    checks: Mapping[str, str] = {
        "repository": "ok" if database == "ok" and schema == "ok" else "unavailable",
        "database": database,
        "schema": schema if database == "ok" else "unknown",
    }
    return ReadinessReport(ready=database == "ok" and schema == "ok", checks=checks)
