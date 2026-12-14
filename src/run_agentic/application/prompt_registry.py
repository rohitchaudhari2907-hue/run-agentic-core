"""Prompt Registry use cases: registration, drafts, publication, archival, queries and rendering.

Same concurrency policy as the agent registry (ADR-0008): every mutation is one atomic repository
operation guarded by optimistic revisions; archived prompts accept no drafts, edits or publication.

Logging rule: records carry identifiers only. Template text, variable values and rendered output
are never logged.
"""

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from uuid import UUID, uuid4

from run_agentic.application.ports import PromptRepository
from run_agentic.domain.errors import PromptNotFoundError, PromptVersionNotFoundError
from run_agentic.domain.lifecycle import AgentLifecycleStatus, Page, utc_now
from run_agentic.domain.prompts import (
    DEFAULT_MAX_RENDERED_CHARS,
    Prompt,
    PromptConfig,
    PromptQuery,
    PromptSnapshot,
    PromptSummary,
    PromptVersion,
    RenderedPrompt,
    render_prompt,
    summarize_prompt,
)

logger = logging.getLogger(__name__)

type Clock = Callable[[], datetime]
type IdFactory = Callable[[], UUID]


class PromptRegistryService:
    def __init__(
        self,
        repository: PromptRepository,
        *,
        max_rendered_chars: int = DEFAULT_MAX_RENDERED_CHARS,
        clock: Clock = utc_now,
        id_factory: IdFactory = uuid4,
    ) -> None:
        self._repository = repository
        self._max_rendered_chars = max_rendered_chars
        self._clock = clock
        self._id_factory = id_factory

    @property
    def max_rendered_chars(self) -> int:
        return self._max_rendered_chars

    async def _require_snapshot(self, prompt_id: UUID) -> PromptSnapshot:
        snapshot = await self._repository.get_snapshot(prompt_id)
        if snapshot is None:
            raise PromptNotFoundError
        return snapshot

    async def register(self, key: str, config: PromptConfig) -> PromptSnapshot:
        """Create a prompt and its first draft (version 1). A duplicate key is a conflict."""
        now = self._clock()
        prompt = Prompt(
            prompt_id=self._id_factory(),
            key=key,
            created_at=now,
            updated_at=now,
            last_version_number=1,
        )
        first = PromptVersion(
            version_id=self._id_factory(),
            prompt_id=prompt.prompt_id,
            number=1,
            status=AgentLifecycleStatus.DRAFT,
            config=config,
            created_at=now,
            updated_at=now,
        )
        await self._repository.add_prompt(prompt, first)
        logger.info("prompt registered", extra={"prompt_id": str(prompt.prompt_id)})
        return PromptSnapshot(prompt, (first,))

    async def get_prompt(self, prompt_id: UUID) -> PromptSummary:
        return summarize_prompt(await self._require_snapshot(prompt_id))

    async def list_prompts(self, query: PromptQuery) -> Page[PromptSummary]:
        return await self._repository.list_prompts(query)

    async def list_versions(self, prompt_id: UUID) -> tuple[PromptVersion, ...]:
        return (await self._require_snapshot(prompt_id)).versions

    async def get_version(self, prompt_id: UUID, number: int) -> PromptVersion:
        for version in (await self._require_snapshot(prompt_id)).versions:
            if version.number == number:
                return version
        raise PromptVersionNotFoundError

    async def create_draft(
        self, prompt_id: UUID, *, expected_prompt_revision: int, base_version: int | None = None
    ) -> PromptVersion:
        """Create the next draft from ``base_version`` (default: the latest version)."""
        snapshot = await self._require_snapshot(prompt_id)
        if base_version is None:
            base = snapshot.versions[-1]
        else:
            matches = [v for v in snapshot.versions if v.number == base_version]
            if not matches:
                raise PromptVersionNotFoundError
            base = matches[0]
        draft = await self._repository.create_draft(
            prompt_id,
            base.config,
            version_id=self._id_factory(),
            expected_prompt_revision=expected_prompt_revision,
            now=self._clock(),
        )
        logger.info(
            "prompt draft created",
            extra={"prompt_id": str(prompt_id), "prompt_version": draft.number},
        )
        return draft

    async def update_draft(
        self, prompt_id: UUID, number: int, *, expected_revision: int, config: PromptConfig
    ) -> PromptVersion:
        updated = await self._repository.update_draft(
            prompt_id, number, config, expected_revision=expected_revision, now=self._clock()
        )
        logger.info(
            "prompt draft updated", extra={"prompt_id": str(prompt_id), "prompt_version": number}
        )
        return updated

    async def publish(
        self, prompt_id: UUID, number: int, *, expected_revision: int
    ) -> PromptVersion:
        published = await self._repository.publish_version(
            prompt_id, number, expected_revision=expected_revision, now=self._clock()
        )
        logger.info(
            "prompt version published",
            extra={"prompt_id": str(prompt_id), "prompt_version": number},
        )
        return published

    async def archive_version(
        self, prompt_id: UUID, number: int, *, expected_revision: int
    ) -> PromptVersion:
        archived = await self._repository.archive_version(
            prompt_id, number, expected_revision=expected_revision, now=self._clock()
        )
        logger.info(
            "prompt version archived",
            extra={"prompt_id": str(prompt_id), "prompt_version": number},
        )
        return archived

    async def archive_prompt(
        self, prompt_id: UUID, *, expected_prompt_revision: int
    ) -> PromptSnapshot:
        snapshot = await self._repository.archive_prompt(
            prompt_id, expected_prompt_revision=expected_prompt_revision, now=self._clock()
        )
        logger.info("prompt archived", extra={"prompt_id": str(prompt_id)})
        return snapshot

    async def render(
        self, prompt_id: UUID, number: int, variables: Mapping[str, object]
    ) -> RenderedPrompt:
        """Deterministic dry run of any version (draft, published or archived).

        Pure computation: no provider, network or model is involved, and nothing is stored or
        logged. The current rendered-size cap is applied on every call.
        """
        version = await self.get_version(prompt_id, number)
        return render_prompt(version.config, variables, max_chars=self._max_rendered_chars)
