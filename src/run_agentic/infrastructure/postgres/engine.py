"""Async engine construction.

The password is passed to the driver as a connect argument, never inside a URL, so no URL
rendering can reveal it. ``hide_parameters`` keeps bound values out of exception text. Server-side
timeouts bound every statement, lock wait and idle transaction. Sessions run in UTC.
"""

import json
from typing import Any

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from run_agentic.infrastructure.postgres.config import PostgresConfig


def _dumps(value: Any) -> str:
    return json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def create_engine(config: PostgresConfig) -> AsyncEngine:
    """Create the engine. Nothing connects until the first query."""
    options = " ".join(
        (
            f"-c statement_timeout={config.statement_timeout_ms}",
            f"-c lock_timeout={config.lock_timeout_ms}",
            f"-c idle_in_transaction_session_timeout={config.idle_in_transaction_timeout_ms}",
            "-c TimeZone=UTC",
        )
    )
    connect_args: dict[str, Any] = {
        "password": config.password,
        "connect_timeout": config.connect_timeout_seconds,
        "sslmode": config.sslmode,
        "application_name": config.application_name,
        "options": options,
    }
    if config.sslrootcert:
        connect_args["sslrootcert"] = config.sslrootcert
    return create_async_engine(
        URL.create(
            "postgresql+psycopg",
            username=config.user,
            host=config.host,
            port=config.port,
            database=config.database,
        ),
        connect_args=connect_args,
        pool_size=config.pool_size,
        max_overflow=config.max_overflow,
        pool_timeout=config.pool_timeout_seconds,
        pool_recycle=config.pool_recycle_seconds,
        pool_pre_ping=config.pool_pre_ping,
        pool_reset_on_return="rollback",
        hide_parameters=True,
        echo=False,
        json_serializer=_dumps,
    )
