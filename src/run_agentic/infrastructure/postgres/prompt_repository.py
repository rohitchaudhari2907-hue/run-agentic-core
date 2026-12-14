"""PostgreSQL :class:`PromptRepository` adapter (``run_core.prompts``, ``prompt_versions``).

The transaction and locking rules are those of :mod:`.versioned_registry`.
"""

from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import Table

from run_agentic.domain.errors import (
    DraftAlreadyExistsError,
    PromptArchivedError,
    PromptIdConflictError,
    PromptKeyConflictError,
    PromptNotFoundError,
    PromptVersionNotFoundError,
    VersionConflictError,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus, Page
from run_agentic.domain.prompts import (
    Prompt,
    PromptConfig,
    PromptQuery,
    PromptSnapshot,
    PromptSummary,
    PromptVersion,
)
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.models import PromptRow, PromptVersionRow
from run_agentic.infrastructure.postgres.registry_mappers import (
    prompt_config_columns,
    prompt_from,
    prompt_values,
    prompt_version_from,
    prompt_version_values,
)
from run_agentic.infrastructure.postgres.versioned_registry import (
    RegistryMapping,
    VersionedRegistry,
)

PROMPTS: Final[Table] = PromptRow.__table__  # type: ignore[assignment]
PROMPT_VERSIONS: Final[Table] = PromptVersionRow.__table__  # type: ignore[assignment]


def _new_draft(
    prompt_id: UUID, number: int, config: PromptConfig, version_id: UUID, now: datetime
) -> PromptVersion:
    return PromptVersion(
        version_id=version_id,
        prompt_id=prompt_id,
        number=number,
        status=AgentLifecycleStatus.DRAFT,
        config=config,
        created_at=now,
        updated_at=now,
    )


_MAPPING: Final = RegistryMapping[Prompt, PromptVersion, PromptConfig](
    items=PROMPTS,
    versions=PROMPT_VERSIONS,
    id_column="prompt_id",
    item_from=prompt_from,
    item_values=prompt_values,
    version_from=prompt_version_from,
    version_values=prompt_version_values,
    config_columns=prompt_config_columns,
    new_draft=_new_draft,
    not_found=PromptNotFoundError,
    version_not_found=PromptVersionNotFoundError,
    archived=PromptArchivedError,
    draft_exists_message="The prompt already has a draft version.",
    # The constraint names are part of the schema contract (see models.py).
    constraint_errors={
        "pk_prompts": PromptIdConflictError,
        "uq_prompts_key": PromptKeyConflictError,
        "uq_prompt_versions_one_draft_per_prompt": DraftAlreadyExistsError,
        "uq_prompt_versions_prompt_id_number": VersionConflictError,
    },
)


class PostgresPromptRepository:
    def __init__(self, database: PostgresDatabase) -> None:
        self._registry = VersionedRegistry(database, _MAPPING)

    async def add_prompt(self, prompt: Prompt, first_version: PromptVersion) -> None:
        if first_version.prompt_id != prompt.prompt_id or first_version.number != 1:
            msg = "first_version must be version 1 of the prompt being added."
            raise ValueError(msg)
        await self._registry.add(prompt, first_version)

    async def get_snapshot(self, prompt_id: UUID) -> PromptSnapshot | None:
        loaded = await self._registry.load(prompt_id)
        return None if loaded is None else PromptSnapshot(*loaded)

    async def list_prompts(self, query: PromptQuery) -> Page[PromptSummary]:
        rows, total = await self._registry.list(
            status=query.status,
            key=query.key,
            text=query.text,
            exact={},
            sort=query.sort,
            limit=query.limit,
            offset=query.offset,
        )
        items = tuple(
            PromptSummary(
                prompt=row.item,
                status=row.status,
                default_version=row.default_version,
                latest_version=row.latest_version,
                display_name=row.display_name,
                description=row.description,
            )
            for row in rows
        )
        return Page(items=items, total=total, limit=query.limit, offset=query.offset)

    async def find_version(self, key: str, number: int) -> tuple[Prompt, PromptVersion] | None:
        return await self._registry.find(key, number)

    async def create_draft(
        self,
        prompt_id: UUID,
        config: PromptConfig,
        *,
        version_id: UUID,
        expected_prompt_revision: int,
        now: datetime,
    ) -> PromptVersion:
        return await self._registry.create_draft(
            prompt_id,
            config,
            version_id=version_id,
            expected_revision=expected_prompt_revision,
            now=now,
        )

    async def update_draft(
        self,
        prompt_id: UUID,
        number: int,
        config: PromptConfig,
        *,
        expected_revision: int,
        now: datetime,
    ) -> PromptVersion:
        return await self._registry.update_draft(
            prompt_id, number, config, expected_revision=expected_revision, now=now
        )

    async def publish_version(
        self, prompt_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> PromptVersion:
        return await self._registry.transition(
            prompt_id,
            number,
            AgentLifecycleStatus.PUBLISHED,
            expected_revision=expected_revision,
            now=now,
        )

    async def archive_version(
        self, prompt_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> PromptVersion:
        return await self._registry.transition(
            prompt_id,
            number,
            AgentLifecycleStatus.ARCHIVED,
            expected_revision=expected_revision,
            now=now,
        )

    async def archive_prompt(
        self, prompt_id: UUID, *, expected_prompt_revision: int, now: datetime
    ) -> PromptSnapshot:
        archived = await self._registry.archive(
            prompt_id, expected_revision=expected_prompt_revision, now=now
        )
        return PromptSnapshot(*archived)
