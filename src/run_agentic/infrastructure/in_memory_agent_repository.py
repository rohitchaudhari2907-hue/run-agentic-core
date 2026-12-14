"""In-memory :class:`AgentRepository` adapter.

**Data is lost when the process stops, and it is not shared between processes or workers.** It
exists for development, tests and the M2 milestone; M3 replaces it with a PostgreSQL adapter that
must pass the same contract tests (``tests/contract``).

Atomicity: every mutator runs under one ``asyncio.Lock``, validates all preconditions first and
then commits by swapping in new immutable objects, so a failed call leaves no partial state.
Reads take no lock; they run without awaiting, which makes them atomic with respect to the event
loop and therefore consistent. Stored objects are frozen dataclasses holding deeply frozen JSON,
so returning them directly cannot expose mutable internal state.
"""

import asyncio
from dataclasses import replace
from datetime import datetime
from uuid import UUID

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
    query_summaries,
    select_executable_version,
    summarize,
)
from run_agentic.domain.errors import (
    AgentIdConflictError,
    AgentKeyConflictError,
    AgentNotFoundError,
    AgentVersionNotFoundError,
    DraftAlreadyExistsError,
    VersionConflictError,
)


class InMemoryAgentRepository:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._agents: dict[UUID, Agent] = {}
        self._versions: dict[UUID, dict[int, AgentVersion]] = {}
        self._keys: dict[str, UUID] = {}

    @staticmethod
    async def _checkpoint() -> None:
        # Yield to the event loop between validating preconditions and committing, as real
        # I/O would. Concurrency tests therefore fail if the lock is removed.
        await asyncio.sleep(0)

    # --- reads -----------------------------------------------------------------------

    def _snapshot(self, agent_id: UUID) -> AgentSnapshot | None:
        agent = self._agents.get(agent_id)
        if agent is None:
            return None
        versions = self._versions[agent_id]
        return AgentSnapshot(agent, tuple(versions[number] for number in sorted(versions)))

    async def get_snapshot(self, agent_id: UUID) -> AgentSnapshot | None:
        return self._snapshot(agent_id)

    async def list_agents(self, query: AgentQuery) -> Page[AgentSummary]:
        summaries = [summarize(s) for aid in self._agents if (s := self._snapshot(aid))]
        return query_summaries(summaries, query)

    async def find_version(self, key: str, number: int) -> ResolvedAgentVersion | None:
        agent_id = self._keys.get(key)
        if agent_id is None:
            return None
        version = self._versions[agent_id].get(number)
        return None if version is None else ResolvedAgentVersion(self._agents[agent_id], version)

    async def resolve_executable(self, agent_id: UUID, number: int | None) -> ResolvedAgentVersion:
        snapshot = self._snapshot(agent_id)
        if snapshot is None:
            raise AgentNotFoundError
        version = select_executable_version(snapshot.agent, snapshot.versions, number)
        return ResolvedAgentVersion(snapshot.agent, version)

    # --- mutations -------------------------------------------------------------------

    def _mutable_agent(self, agent_id: UUID) -> Agent:
        agent = self._agents.get(agent_id)
        if agent is None:
            raise AgentNotFoundError
        ensure_agent_mutable(agent)
        return agent

    def _version(self, agent_id: UUID, number: int) -> AgentVersion:
        version = self._versions[agent_id].get(number)
        if version is None:
            raise AgentVersionNotFoundError
        return version

    async def add_agent(self, agent: Agent, first_version: AgentVersion) -> None:
        if first_version.agent_id != agent.agent_id or first_version.number != 1:
            msg = "first_version must be version 1 of the agent being added."
            raise ValueError(msg)
        async with self._lock:
            if agent.agent_id in self._agents:
                raise AgentIdConflictError
            if agent.key in self._keys:
                raise AgentKeyConflictError
            await self._checkpoint()
            self._agents[agent.agent_id] = agent
            self._versions[agent.agent_id] = {1: first_version}
            self._keys[agent.key] = agent.agent_id

    async def create_draft(
        self,
        agent_id: UUID,
        config: AgentConfig,
        *,
        version_id: UUID,
        expected_agent_revision: int,
        now: datetime,
    ) -> AgentVersion:
        async with self._lock:
            agent = self._mutable_agent(agent_id)
            if agent.revision != expected_agent_revision:
                raise VersionConflictError
            versions = self._versions[agent_id]
            if any(v.status is AgentLifecycleStatus.DRAFT for v in versions.values()):
                raise DraftAlreadyExistsError
            number = agent.last_version_number + 1
            draft = AgentVersion(
                version_id=version_id,
                agent_id=agent_id,
                number=number,
                status=AgentLifecycleStatus.DRAFT,
                config=config,
                created_at=now,
                updated_at=now,
            )
            await self._checkpoint()
            versions[number] = draft
            self._agents[agent_id] = replace(
                agent, last_version_number=number, revision=agent.revision + 1, updated_at=now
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
        async with self._lock:
            self._mutable_agent(agent_id)
            current = self._version(agent_id, number)
            updated = current.with_config(config, now)  # VersionImmutableError if not a draft
            if current.revision != expected_revision:
                raise VersionConflictError
            await self._checkpoint()
            self._versions[agent_id][number] = updated
            return updated

    async def _transition(
        self,
        agent_id: UUID,
        number: int,
        target: AgentLifecycleStatus,
        expected_revision: int,
        now: datetime,
    ) -> AgentVersion:
        async with self._lock:
            agent = self._mutable_agent(agent_id)
            current = self._version(agent_id, number)
            updated = current.transition(target, now)  # InvalidStateTransitionError
            if current.revision != expected_revision:
                raise VersionConflictError
            await self._checkpoint()
            self._versions[agent_id][number] = updated
            self._agents[agent_id] = replace(agent, revision=agent.revision + 1, updated_at=now)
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
        async with self._lock:
            agent = self._mutable_agent(agent_id)
            if agent.revision != expected_agent_revision:
                raise VersionConflictError
            versions = self._versions[agent_id]
            archived = {
                number: (
                    version
                    if version.status is AgentLifecycleStatus.ARCHIVED
                    else version.transition(AgentLifecycleStatus.ARCHIVED, now)
                )
                for number, version in versions.items()
            }
            await self._checkpoint()
            self._versions[agent_id] = archived
            self._agents[agent_id] = replace(
                agent, archived_at=now, updated_at=now, revision=agent.revision + 1
            )
            snapshot = self._snapshot(agent_id)
            assert snapshot is not None  # noqa: S101 - just stored
            return snapshot
