"""PostgreSQL :class:`AgentRepository` adapter.

Every port method is one database transaction, so each is atomic and checks its preconditions
inside the same unit of work. The precondition order matches the in-memory adapter exactly:
not found -> agent archived -> lifecycle state -> revision conflict.

Writes lock the **agent row first** (``FOR NO KEY UPDATE``) and then, when needed, version rows in
ascending number order. Every mutator follows that order, so concurrent writers on one agent are
serialised without deadlocks; a waiter re-reads the committed row, so losers deterministically see
the winner's revision. ``FOR NO KEY UPDATE`` lets foreign-key checks from execution history inserts
proceed meanwhile. Reads run in a REPEATABLE READ, READ ONLY transaction (one snapshot).

Domain objects are returned only after the transaction closed. Domain rules (transitions,
immutability, executable-version selection) are the shared pure functions, not re-implemented.
"""

from dataclasses import replace
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Select, Table, and_, case, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from run_agentic.domain.agent_registry import (
    Agent,
    AgentConfig,
    AgentLifecycleStatus,
    AgentQuery,
    AgentSnapshot,
    AgentSummary,
    AgentVersion,
    Page,
    ResolvedAgentVersion,
    ensure_agent_mutable,
    fold_for_search,
    select_executable_version,
)
from run_agentic.domain.errors import (
    AgentIdConflictError,
    AgentKeyConflictError,
    AgentNotFoundError,
    AgentVersionNotFoundError,
    DraftAlreadyExistsError,
    RunAgenticError,
    VersionConflictError,
)
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.mappers import (
    agent_from,
    agent_values,
    config_columns,
    version_from,
    version_values,
)
from run_agentic.infrastructure.postgres.models import AgentRow, AgentVersionRow
from run_agentic.infrastructure.postgres.writes import execute_write

AGENTS: Final[Table] = AgentRow.__table__  # type: ignore[assignment]
VERSIONS: Final[Table] = AgentVersionRow.__table__  # type: ignore[assignment]

# Unique/primary-key violations that mean a domain conflict (the constraint names are part of the
# schema contract, see models.py).
_CONSTRAINT_ERRORS: Final[dict[str, type[RunAgenticError]]] = {
    "pk_agents": AgentIdConflictError,
    "uq_agents_key": AgentKeyConflictError,
    "uq_agent_versions_one_draft_per_agent": DraftAlreadyExistsError,
    "uq_agent_versions_agent_id_number": VersionConflictError,
}


async def _write(session: AsyncSession, statement: Any) -> Any:
    """Run an INSERT/UPDATE; map known unique violations to their domain errors."""
    return await execute_write(session, statement, _CONSTRAINT_ERRORS)


class PostgresAgentRepository:
    def __init__(self, database: PostgresDatabase) -> None:
        self._db = database

    # --- row access ------------------------------------------------------------------------

    @staticmethod
    async def _lock_agent(session: AsyncSession, agent_id: UUID) -> Agent:
        """Lock and load the agent (first lock of every write); archived agents are refused."""
        statement = (
            select(AGENTS).where(AGENTS.c.agent_id == agent_id).with_for_update(key_share=True)
        )
        row = (await session.execute(statement)).mappings().first()
        if row is None:
            raise AgentNotFoundError
        agent = agent_from(row)
        ensure_agent_mutable(agent)
        return agent

    @staticmethod
    async def _lock_version(session: AsyncSession, agent_id: UUID, number: int) -> AgentVersion:
        statement = (
            select(VERSIONS)
            .where(VERSIONS.c.agent_id == agent_id, VERSIONS.c.number == number)
            .with_for_update(key_share=True)
        )
        row = (await session.execute(statement)).mappings().first()
        if row is None:
            raise AgentVersionNotFoundError
        return version_from(row)

    @staticmethod
    async def _load(session: AsyncSession, agent_id: UUID) -> AgentSnapshot | None:
        agent_row = (
            (await session.execute(select(AGENTS).where(AGENTS.c.agent_id == agent_id)))
            .mappings()
            .first()
        )
        if agent_row is None:
            return None
        version_rows = (
            (
                await session.execute(
                    select(VERSIONS)
                    .where(VERSIONS.c.agent_id == agent_id)
                    .order_by(VERSIONS.c.number)
                )
            )
            .mappings()
            .all()
        )
        return AgentSnapshot(agent_from(agent_row), tuple(version_from(r) for r in version_rows))

    # --- registration and reads ------------------------------------------------------------

    async def add_agent(self, agent: Agent, first_version: AgentVersion) -> None:
        if first_version.agent_id != agent.agent_id or first_version.number != 1:
            msg = "first_version must be version 1 of the agent being added."
            raise ValueError(msg)
        async with self._db.write_tx() as session:
            await _write(session, insert(AGENTS).values(**agent_values(agent)))
            await _write(session, insert(VERSIONS).values(**version_values(first_version)))

    async def get_snapshot(self, agent_id: UUID) -> AgentSnapshot | None:
        async with self._db.read_tx() as session:
            return await self._load(session, agent_id)

    async def find_version(self, key: str, number: int) -> ResolvedAgentVersion | None:
        async with self._db.read_tx() as session:
            agent_row = (
                (await session.execute(select(AGENTS).where(AGENTS.c.key == key)))
                .mappings()
                .first()
            )
            if agent_row is None:
                return None
            statement = select(VERSIONS).where(
                VERSIONS.c.agent_id == agent_row["agent_id"], VERSIONS.c.number == number
            )
            row = (await session.execute(statement)).mappings().first()
        if row is None:
            return None
        return ResolvedAgentVersion(agent_from(agent_row), version_from(row))

    async def resolve_executable(self, agent_id: UUID, number: int | None) -> ResolvedAgentVersion:
        async with self._db.read_tx() as session:
            snapshot = await self._load(session, agent_id)
        if snapshot is None:
            raise AgentNotFoundError
        version = select_executable_version(snapshot.agent, snapshot.versions, number)
        return ResolvedAgentVersion(snapshot.agent, version)

    # --- listing and search ----------------------------------------------------------------

    @staticmethod
    def _summary_source() -> Any:
        """One row per agent with its derived status and the displayed version's text.

        Displayed version: the highest PUBLISHED one, else the highest number overall (M2 rule).
        """
        aggregate = (
            select(
                VERSIONS.c.agent_id,
                func.max(VERSIONS.c.number)
                .filter(VERSIONS.c.status == AgentLifecycleStatus.PUBLISHED.value)
                .label("published_number"),
                func.max(VERSIONS.c.number).label("latest_number"),
            )
            .group_by(VERSIONS.c.agent_id)
            .subquery("aggregate")
        )
        shown = VERSIONS.alias("shown")
        status = case(
            (AGENTS.c.archived_at.is_not(None), AgentLifecycleStatus.ARCHIVED.value),
            (aggregate.c.published_number.is_not(None), AgentLifecycleStatus.PUBLISHED.value),
            else_=AgentLifecycleStatus.DRAFT.value,
        )
        return (
            select(
                *AGENTS.c,
                aggregate.c.published_number,
                aggregate.c.latest_number,
                shown.c.display_name.label("shown_display_name"),
                shown.c.description.label("shown_description"),
                shown.c.display_name_folded.label("shown_display_name_folded"),
                shown.c.description_folded.label("shown_description_folded"),
                status.label("derived_status"),
            )
            .select_from(
                AGENTS.join(aggregate, aggregate.c.agent_id == AGENTS.c.agent_id).join(
                    shown,
                    and_(
                        shown.c.agent_id == AGENTS.c.agent_id,
                        shown.c.number
                        == func.coalesce(aggregate.c.published_number, aggregate.c.latest_number),
                    ),
                )
            )
            .subquery("summary")
        )

    @staticmethod
    def _conditions(summary: Any, query: AgentQuery) -> list[Any]:
        conditions: list[Any] = []
        if query.status is not None:
            conditions.append(summary.c.derived_status == query.status.value)
        if query.runtime_type is not None:
            conditions.append(summary.c.runtime_type == query.runtime_type)
        if query.role is not None:
            conditions.append(summary.c.role == query.role.value)
        if query.key is not None:
            conditions.append(summary.c.key == query.key)
        if query.text:
            needle = fold_for_search(query.text)
            conditions.append(
                or_(
                    func.strpos(summary.c.key, needle) > 0,  # literal match: % and _ are plain
                    func.strpos(summary.c.shown_display_name_folded, needle) > 0,
                    func.strpos(summary.c.shown_description_folded, needle) > 0,
                )
            )
        return conditions

    @staticmethod
    def _order(summary: Any, sort: str) -> list[Any]:
        column = summary.c[sort.lstrip("-")]
        tie = summary.c.agent_id
        return [column.desc(), tie.desc()] if sort.startswith("-") else [column.asc(), tie.asc()]

    async def list_agents(self, query: AgentQuery) -> Page[AgentSummary]:
        texts = [t for t in (query.text, query.key, query.runtime_type) if t]
        if any("\x00" in t for t in texts):  # no stored value can contain NUL: nothing matches
            return Page(items=(), total=0, limit=query.limit, offset=query.offset)
        summary = self._summary_source()
        conditions = self._conditions(summary, query)
        page_statement: Select[Any] = (
            select(summary)
            .where(*conditions)
            .order_by(*self._order(summary, query.sort))
            .limit(query.limit)
            .offset(query.offset)
        )
        count_statement = select(func.count()).select_from(summary).where(*conditions)
        async with self._db.read_tx() as session:  # one snapshot for the items and the total
            rows = (await session.execute(page_statement)).mappings().all()
            total = (await session.execute(count_statement)).scalar_one()
        items = tuple(_summary_from(row) for row in rows)
        return Page(items=items, total=total, limit=query.limit, offset=query.offset)

    # --- mutations -------------------------------------------------------------------------

    async def create_draft(
        self,
        agent_id: UUID,
        config: AgentConfig,
        *,
        version_id: UUID,
        expected_agent_revision: int,
        now: datetime,
    ) -> AgentVersion:
        async with self._db.write_tx() as session:
            agent = await self._lock_agent(session, agent_id)
            if agent.revision != expected_agent_revision:
                raise VersionConflictError
            draft_exists = await session.execute(
                select(VERSIONS.c.version_id).where(
                    VERSIONS.c.agent_id == agent_id,
                    VERSIONS.c.status == AgentLifecycleStatus.DRAFT.value,
                )
            )
            if draft_exists.first() is not None:
                raise DraftAlreadyExistsError
            number = agent.last_version_number + 1  # allocated under the agent row lock
            draft = AgentVersion(
                version_id=version_id,
                agent_id=agent_id,
                number=number,
                status=AgentLifecycleStatus.DRAFT,
                config=config,
                created_at=now,
                updated_at=now,
            )
            await _write(session, insert(VERSIONS).values(**version_values(draft)))
            await _write(
                session,
                update(AGENTS)
                .where(AGENTS.c.agent_id == agent_id)
                .values(last_version_number=number, revision=agent.revision + 1, updated_at=now),
            )
        return draft

    async def update_draft(
        self,
        agent_id: UUID,
        number: int,
        config: AgentConfig,
        *,
        expected_revision: int,
        now: datetime,
    ) -> AgentVersion:
        async with self._db.write_tx() as session:
            await self._lock_agent(session, agent_id)
            current = await self._lock_version(session, agent_id, number)
            updated = current.with_config(config, now)  # VersionImmutableError if not a draft
            if current.revision != expected_revision:
                raise VersionConflictError
            await self._store_version(session, current, updated, config)
        return updated

    @staticmethod
    async def _store_version(
        session: AsyncSession,
        current: AgentVersion,
        updated: AgentVersion,
        config: AgentConfig | None = None,
    ) -> None:
        values: dict[str, Any] = {
            "status": updated.status.value,
            "revision": updated.revision,
            "updated_at": updated.updated_at,
            "published_at": updated.published_at,
            "archived_at": updated.archived_at,
        }
        if config is not None:
            values.update(config_columns(config))  # folded text is re-derived on every write
        result = await _write(
            session,
            update(VERSIONS)
            .where(
                VERSIONS.c.version_id == current.version_id, VERSIONS.c.revision == current.revision
            )
            .values(**values),
        )
        if result.rowcount != 1:  # unreachable while the row lock is held; fail closed
            raise VersionConflictError

    async def _transition(
        self,
        agent_id: UUID,
        number: int,
        target: AgentLifecycleStatus,
        expected_revision: int,
        now: datetime,
    ) -> AgentVersion:
        async with self._db.write_tx() as session:
            agent = await self._lock_agent(session, agent_id)
            current = await self._lock_version(session, agent_id, number)
            updated = current.transition(target, now)  # InvalidStateTransitionError
            if current.revision != expected_revision:
                raise VersionConflictError
            await self._store_version(session, current, updated)
            await _write(
                session,
                update(AGENTS)
                .where(AGENTS.c.agent_id == agent_id)
                .values(revision=agent.revision + 1, updated_at=now),
            )
        return updated

    async def publish_version(
        self, agent_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> AgentVersion:
        return await self._transition(
            agent_id, number, AgentLifecycleStatus.PUBLISHED, expected_revision, now
        )

    async def archive_version(
        self, agent_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> AgentVersion:
        return await self._transition(
            agent_id, number, AgentLifecycleStatus.ARCHIVED, expected_revision, now
        )

    async def archive_agent(
        self, agent_id: UUID, *, expected_agent_revision: int, now: datetime
    ) -> AgentSnapshot:
        async with self._db.write_tx() as session:
            agent = await self._lock_agent(session, agent_id)
            if agent.revision != expected_agent_revision:
                raise VersionConflictError
            rows = (
                (
                    await session.execute(
                        select(VERSIONS)
                        .where(VERSIONS.c.agent_id == agent_id)
                        .order_by(VERSIONS.c.number)  # consistent lock order
                        .with_for_update(key_share=True)
                    )
                )
                .mappings()
                .all()
            )
            versions = [version_from(row) for row in rows]
            archived: list[AgentVersion] = []
            for version in versions:
                if version.status is AgentLifecycleStatus.ARCHIVED:
                    archived.append(version)
                    continue
                changed = version.transition(AgentLifecycleStatus.ARCHIVED, now)
                await self._store_version(session, version, changed)
                archived.append(changed)
            new_agent = replace(agent, archived_at=now, updated_at=now, revision=agent.revision + 1)
            await _write(
                session,
                update(AGENTS)
                .where(AGENTS.c.agent_id == agent_id)
                .values(archived_at=now, updated_at=now, revision=new_agent.revision),
            )
        return AgentSnapshot(new_agent, tuple(archived))


def _summary_from(row: Any) -> AgentSummary:
    agent = agent_from(row)
    published = row["published_number"]
    return AgentSummary(
        agent=agent,
        status=AgentLifecycleStatus(row["derived_status"]),
        default_version=None if agent.is_archived or published is None else published,
        latest_version=row["latest_number"],
        display_name=row["shown_display_name"],
        description=row["shown_description"],
    )
