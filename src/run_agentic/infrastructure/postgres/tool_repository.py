"""PostgreSQL :class:`ToolRepository` adapter (``run_core.tools``, ``tool_versions``).

The transaction and locking rules are those of :mod:`.versioned_registry`.
"""

from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import Table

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
)
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.models import ToolRow, ToolVersionRow
from run_agentic.infrastructure.postgres.registry_mappers import (
    tool_config_columns,
    tool_from,
    tool_values,
    tool_version_from,
    tool_version_values,
)
from run_agentic.infrastructure.postgres.versioned_registry import (
    RegistryMapping,
    VersionedRegistry,
)

TOOLS: Final[Table] = ToolRow.__table__  # type: ignore[assignment]
TOOL_VERSIONS: Final[Table] = ToolVersionRow.__table__  # type: ignore[assignment]


def _new_draft(
    tool_id: UUID, number: int, config: ToolConfig, version_id: UUID, now: datetime
) -> ToolVersion:
    return ToolVersion(
        version_id=version_id,
        tool_id=tool_id,
        number=number,
        status=AgentLifecycleStatus.DRAFT,
        config=config,
        created_at=now,
        updated_at=now,
    )


_MAPPING: Final = RegistryMapping[Tool, ToolVersion, ToolConfig](
    items=TOOLS,
    versions=TOOL_VERSIONS,
    id_column="tool_id",
    item_from=tool_from,
    item_values=tool_values,
    version_from=tool_version_from,
    version_values=tool_version_values,
    config_columns=tool_config_columns,
    new_draft=_new_draft,
    not_found=ToolNotFoundError,
    version_not_found=ToolVersionNotFoundError,
    archived=ToolArchivedError,
    draft_exists_message="The tool already has a draft version.",
    constraint_errors={
        "pk_tools": ToolIdConflictError,
        "uq_tools_key": ToolKeyConflictError,
        "uq_tool_versions_one_draft_per_tool": DraftAlreadyExistsError,
        "uq_tool_versions_tool_id_number": VersionConflictError,
    },
)


class PostgresToolRepository:
    def __init__(self, database: PostgresDatabase) -> None:
        self._registry = VersionedRegistry(database, _MAPPING)

    async def add_tool(self, tool: Tool, first_version: ToolVersion) -> None:
        if first_version.tool_id != tool.tool_id or first_version.number != 1:
            msg = "first_version must be version 1 of the tool being added."
            raise ValueError(msg)
        await self._registry.add(tool, first_version)

    async def get_snapshot(self, tool_id: UUID) -> ToolSnapshot | None:
        loaded = await self._registry.load(tool_id)
        return None if loaded is None else ToolSnapshot(*loaded)

    async def list_tools(self, query: ToolQuery) -> Page[ToolSummary]:
        rows, total = await self._registry.list(
            status=query.status,
            key=query.key,
            text=query.text,
            exact={} if query.kind is None else {"kind": query.kind.value},
            sort=query.sort,
            limit=query.limit,
            offset=query.offset,
        )
        items = tuple(
            ToolSummary(
                tool=row.item,
                status=row.status,
                default_version=row.default_version,
                latest_version=row.latest_version,
                display_name=row.display_name,
                description=row.description,
            )
            for row in rows
        )
        return Page(items=items, total=total, limit=query.limit, offset=query.offset)

    async def find_version(self, key: str, number: int) -> tuple[Tool, ToolVersion] | None:
        return await self._registry.find(key, number)

    async def create_draft(
        self,
        tool_id: UUID,
        config: ToolConfig,
        *,
        version_id: UUID,
        expected_tool_revision: int,
        now: datetime,
    ) -> ToolVersion:
        return await self._registry.create_draft(
            tool_id,
            config,
            version_id=version_id,
            expected_revision=expected_tool_revision,
            now=now,
        )

    async def update_draft(
        self,
        tool_id: UUID,
        number: int,
        config: ToolConfig,
        *,
        expected_revision: int,
        now: datetime,
    ) -> ToolVersion:
        return await self._registry.update_draft(
            tool_id, number, config, expected_revision=expected_revision, now=now
        )

    async def publish_version(
        self,
        tool_id: UUID,
        number: int,
        *,
        expected_revision: int,
        now: datetime,
        contract_hash: str | None = None,
    ) -> ToolVersion:
        return await self._registry.transition(
            tool_id,
            number,
            AgentLifecycleStatus.PUBLISHED,
            expected_revision=expected_revision,
            now=now,
            extra=None if contract_hash is None else {"contract_hash": contract_hash},
        )

    async def archive_version(
        self, tool_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> ToolVersion:
        return await self._registry.transition(
            tool_id,
            number,
            AgentLifecycleStatus.ARCHIVED,
            expected_revision=expected_revision,
            now=now,
        )

    async def archive_tool(
        self, tool_id: UUID, *, expected_tool_revision: int, now: datetime
    ) -> ToolSnapshot:
        archived = await self._registry.archive(
            tool_id, expected_revision=expected_tool_revision, now=now
        )
        return ToolSnapshot(*archived)
