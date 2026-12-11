"""Helpers for deterministic lock-contention tests (disposable test database only)."""

import asyncio
import time
from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import Connection, Engine, text


class AgentLockHolder:
    """Holds the agent row lock from a separate connection until released (like a slow writer)."""

    def __init__(self, engine: Engine, agent_id: UUID) -> None:
        self._connection: Connection = engine.connect()
        self._connection.execute(
            text("SELECT 1 FROM run_core.agents WHERE agent_id = :id FOR NO KEY UPDATE"),
            {"id": agent_id},
        )

    def release(self) -> None:
        if not self._connection.closed:
            self._connection.rollback()
            self._connection.close()

    def __enter__(self) -> "AgentLockHolder":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


class ExecutionLockHolder(AgentLockHolder):
    """Holds a row lock on one execution record from a separate connection until released."""

    def __init__(self, engine: Engine, execution_id: UUID) -> None:
        self._connection: Connection = engine.connect()
        self._connection.execute(
            text("SELECT 1 FROM run_core.agent_executions WHERE execution_id = :id FOR UPDATE"),
            {"id": execution_id},
        )


def count_sessions(engine: Engine, names: Iterable[str], *, waiting_on_lock: bool = False) -> int:
    sql = (
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
        "AND pid <> pg_backend_pid() AND application_name = ANY(:names)"
    )
    if waiting_on_lock:
        sql += " AND wait_event_type = 'Lock'"
    with engine.connect() as connection:
        return int(connection.execute(text(sql), {"names": list(names)}).scalar_one())


async def wait_until(predicate, *, limit_seconds: float = 5.0, interval: float = 0.02) -> None:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + limit_seconds
    while not predicate():
        if time.monotonic() > deadline:
            msg = "condition not reached in time"
            raise AssertionError(msg)
        await asyncio.sleep(interval)


async def wait_until_blocked(
    engine: Engine, names: Iterable[str], count: int, *, limit_seconds: float = 5.0
) -> None:
    names = list(names)
    await wait_until(
        lambda: count_sessions(engine, names, waiting_on_lock=True) >= count,
        limit_seconds=limit_seconds,
    )
