"""PostgreSQL history test helpers: real agent/version fixtures for the exact-version FK."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from run_agentic.application.ports import ExecutionHistoryRepository
from run_agentic.domain.agent_registry import (
    Agent,
    AgentConfig,
    AgentLifecycleStatus,
    AgentRole,
    AgentVersion,
)
from run_agentic.domain.delegation import DelegationRecord
from run_agentic.domain.executions import ExecutionRecord
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.mappers import agent_values, version_values
from run_agentic.infrastructure.postgres.models import AgentRow, AgentVersionRow

AGENTS = AgentRow.__table__
VERSIONS = AgentVersionRow.__table__
_AT = datetime(2025, 1, 1, tzinfo=UTC)


def fixture_config() -> AgentConfig:
    return AgentConfig(
        display_name="History fixture",
        description="",
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        runtime_config={},
    )


async def ensure_parents(database: PostgresDatabase, record: ExecutionRecord) -> None:
    """Create (idempotently) the real agent and PUBLISHED version a record refers to."""
    agent = Agent(
        agent_id=record.agent_id,
        key=record.agent_key,
        runtime_type=record.runtime_type,
        role=AgentRole.STANDALONE,
        created_at=_AT,
        updated_at=_AT,
        last_version_number=record.version_number,
    )
    version = AgentVersion(
        version_id=record.version_id,
        agent_id=record.agent_id,
        number=record.version_number,
        status=AgentLifecycleStatus.PUBLISHED,
        config=fixture_config(),
        created_at=_AT,
        updated_at=_AT,
        published_at=_AT,
    )
    async with database.write_tx() as session:
        await session.execute(
            pg_insert(AGENTS).values(**agent_values(agent)).on_conflict_do_nothing()
        )
        exists = await session.execute(
            select(VERSIONS.c.version_id).where(VERSIONS.c.version_id == record.version_id)
        )
        if exists.first() is None:
            await session.execute(insert(VERSIONS).values(**version_values(version)))


class HistoryWithFixtures:
    """Wraps a history repository; creates the parent agent/version before each start record."""

    def __init__(self, database: PostgresDatabase, inner: ExecutionHistoryRepository) -> None:
        self._database = database
        self._inner = inner

    async def record_started(self, record: ExecutionRecord) -> None:
        await ensure_parents(self._database, record)
        await self._inner.record_started(record)

    async def create_child(self, child: ExecutionRecord, delegation: DelegationRecord) -> bool:
        await ensure_parents(self._database, child)
        return await self._inner.create_child(child, delegation)  # type: ignore[attr-defined,no-any-return]

    async def start_root(self, record: ExecutionRecord, **kwargs: Any) -> Any:
        await ensure_parents(self._database, record)
        return await self._inner.start_root(record, **kwargs)  # type: ignore[attr-defined]

    async def claim_resume(self, run_id: Any, record: ExecutionRecord, now: Any) -> Any:
        await ensure_parents(self._database, record)
        return await self._inner.claim_resume(run_id, record, now)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
