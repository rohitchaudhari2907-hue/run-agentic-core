"""In-memory :class:`ToolRepository` adapter.

**Data is lost when the process stops and is not shared between processes or workers.** It is the
only tool storage until revision 0003 (M5 Phase 8); the PostgreSQL adapter must pass the same
contract suite (``tests/contract/tool_repository_contract.py``). Same atomicity and check order
(not found -> archived -> lifecycle state -> revision conflict) as the tool adapter.
"""

import asyncio
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from run_agentic.domain.errors import (
    DraftAlreadyExistsError,
    ToolArchivedError,
    ToolIdConflictError,
    ToolKeyConflictError,
    ToolNotFoundError,
    ToolVersionNotFoundError,
    VersionConflictError,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus, Page
from run_agentic.domain.tools import (
    Tool,
    ToolConfig,
    ToolQuery,
    ToolSnapshot,
    ToolSummary,
    ToolVersion,
    query_tool_summaries,
    summarize_tool,
)


class InMemoryToolRepository:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._tools: dict[UUID, Tool] = {}
        self._versions: dict[UUID, dict[int, ToolVersion]] = {}
        self._keys: dict[str, UUID] = {}

    @staticmethod
    async def _checkpoint() -> None:
        # Yield between validating and committing, as real I/O would, so concurrency tests fail
        # if the lock is removed.
        await asyncio.sleep(0)

    def _snapshot(self, tool_id: UUID) -> ToolSnapshot | None:
        tool = self._tools.get(tool_id)
        if tool is None:
            return None
        versions = self._versions[tool_id]
        return ToolSnapshot(tool, tuple(versions[number] for number in sorted(versions)))

    async def get_snapshot(self, tool_id: UUID) -> ToolSnapshot | None:
        return self._snapshot(tool_id)

    async def list_tools(self, query: ToolQuery) -> Page[ToolSummary]:
        summaries = [summarize_tool(s) for pid in self._tools if (s := self._snapshot(pid))]
        return query_tool_summaries(summaries, query)

    async def find_version(self, key: str, number: int) -> tuple[Tool, ToolVersion] | None:
        tool_id = self._keys.get(key)
        if tool_id is None:
            return None
        version = self._versions[tool_id].get(number)
        if version is None:
            return None
        return self._tools[tool_id], version

    def _mutable_tool(self, tool_id: UUID) -> Tool:
        tool = self._tools.get(tool_id)
        if tool is None:
            raise ToolNotFoundError
        if tool.is_archived:
            raise ToolArchivedError
        return tool

    def _version(self, tool_id: UUID, number: int) -> ToolVersion:
        version = self._versions[tool_id].get(number)
        if version is None:
            raise ToolVersionNotFoundError
        return version

    async def add_tool(self, tool: Tool, first_version: ToolVersion) -> None:
        if first_version.tool_id != tool.tool_id or first_version.number != 1:
            msg = "first_version must be version 1 of the tool being added."
            raise ValueError(msg)
        async with self._lock:
            if tool.tool_id in self._tools:
                raise ToolIdConflictError
            if tool.key in self._keys:
                raise ToolKeyConflictError
            await self._checkpoint()
            self._tools[tool.tool_id] = tool
            self._versions[tool.tool_id] = {1: first_version}
            self._keys[tool.key] = tool.tool_id

    async def create_draft(
        self,
        tool_id: UUID,
        config: ToolConfig,
        *,
        version_id: UUID,
        expected_tool_revision: int,
        now: datetime,
    ) -> ToolVersion:
        async with self._lock:
            tool = self._mutable_tool(tool_id)
            if tool.revision != expected_tool_revision:
                raise VersionConflictError
            versions = self._versions[tool_id]
            if any(v.status is AgentLifecycleStatus.DRAFT for v in versions.values()):
                raise DraftAlreadyExistsError("The tool already has a draft version.")
            number = tool.last_version_number + 1
            draft = ToolVersion(
                version_id=version_id,
                tool_id=tool_id,
                number=number,
                status=AgentLifecycleStatus.DRAFT,
                config=config,
                created_at=now,
                updated_at=now,
            )
            await self._checkpoint()
            versions[number] = draft
            self._tools[tool_id] = replace(
                tool, last_version_number=number, revision=tool.revision + 1, updated_at=now
            )
            return draft

    async def update_draft(
        self,
        tool_id: UUID,
        number: int,
        config: ToolConfig,
        *,
        expected_revision: int,
        now: datetime,
    ) -> ToolVersion:
        async with self._lock:
            self._mutable_tool(tool_id)
            current = self._version(tool_id, number)
            updated = current.with_config(config, now)  # VersionImmutableError if not a draft
            if current.revision != expected_revision:
                raise VersionConflictError
            await self._checkpoint()
            self._versions[tool_id][number] = updated
            return updated

    async def _transition(
        self,
        tool_id: UUID,
        number: int,
        target: AgentLifecycleStatus,
        expected_revision: int,
        now: datetime,
        contract_hash: str | None = None,
    ) -> ToolVersion:
        async with self._lock:
            tool = self._mutable_tool(tool_id)
            current = self._version(tool_id, number)
            updated = current.transition(target, now)  # InvalidStateTransitionError
            if current.revision != expected_revision:
                raise VersionConflictError
            if contract_hash is not None:
                updated = replace(updated, contract_hash=contract_hash)
            await self._checkpoint()
            self._versions[tool_id][number] = updated
            self._tools[tool_id] = replace(tool, revision=tool.revision + 1, updated_at=now)
            return updated

    async def publish_version(
        self,
        tool_id: UUID,
        number: int,
        *,
        expected_revision: int,
        now: datetime,
        contract_hash: str | None = None,
    ) -> ToolVersion:
        return await self._transition(
            tool_id,
            number,
            AgentLifecycleStatus.PUBLISHED,
            expected_revision,
            now,
            contract_hash,
        )

    async def archive_version(
        self, tool_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> ToolVersion:
        return await self._transition(
            tool_id, number, AgentLifecycleStatus.ARCHIVED, expected_revision, now
        )

    async def archive_tool(
        self, tool_id: UUID, *, expected_tool_revision: int, now: datetime
    ) -> ToolSnapshot:
        async with self._lock:
            tool = self._mutable_tool(tool_id)
            if tool.revision != expected_tool_revision:
                raise VersionConflictError
            archived = {
                number: (
                    version
                    if version.status is AgentLifecycleStatus.ARCHIVED
                    else version.transition(AgentLifecycleStatus.ARCHIVED, now)
                )
                for number, version in self._versions[tool_id].items()
            }
            await self._checkpoint()
            self._versions[tool_id] = archived
            self._tools[tool_id] = replace(
                tool, archived_at=now, updated_at=now, revision=tool.revision + 1
            )
            snapshot = self._snapshot(tool_id)
            assert snapshot is not None  # noqa: S101 - just stored
            return snapshot
