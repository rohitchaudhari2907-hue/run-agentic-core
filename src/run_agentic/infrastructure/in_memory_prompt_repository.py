"""In-memory :class:`PromptRepository` adapter.

**Data is lost when the process stops and is not shared between processes or workers.** It is the
only prompt storage until revision 0003 (M5 Phase 8); the PostgreSQL adapter must pass the same
contract suite (``tests/contract/prompt_repository_contract.py``). State lives on the instance, so
every application instance has its own registry (no module-level state).

Atomicity: every mutator runs under one ``asyncio.Lock``, validates all preconditions first and
commits by swapping in new immutable objects. Reads take no lock and never await, which makes them
consistent with respect to the event loop. Check order in mutators: not found -> archived ->
lifecycle state -> revision conflict (as for agents).
"""

import asyncio
from dataclasses import replace
from datetime import datetime
from uuid import UUID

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
    query_prompt_summaries,
    summarize_prompt,
)


class InMemoryPromptRepository:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._prompts: dict[UUID, Prompt] = {}
        self._versions: dict[UUID, dict[int, PromptVersion]] = {}
        self._keys: dict[str, UUID] = {}

    @staticmethod
    async def _checkpoint() -> None:
        # Yield between validating and committing, as real I/O would, so concurrency tests fail
        # if the lock is removed.
        await asyncio.sleep(0)

    def _snapshot(self, prompt_id: UUID) -> PromptSnapshot | None:
        prompt = self._prompts.get(prompt_id)
        if prompt is None:
            return None
        versions = self._versions[prompt_id]
        return PromptSnapshot(prompt, tuple(versions[number] for number in sorted(versions)))

    async def get_snapshot(self, prompt_id: UUID) -> PromptSnapshot | None:
        return self._snapshot(prompt_id)

    async def list_prompts(self, query: PromptQuery) -> Page[PromptSummary]:
        summaries = [summarize_prompt(s) for pid in self._prompts if (s := self._snapshot(pid))]
        return query_prompt_summaries(summaries, query)

    async def find_version(self, key: str, number: int) -> tuple[Prompt, PromptVersion] | None:
        prompt_id = self._keys.get(key)
        if prompt_id is None:
            return None
        version = self._versions[prompt_id].get(number)
        if version is None:
            return None
        return self._prompts[prompt_id], version

    def _mutable_prompt(self, prompt_id: UUID) -> Prompt:
        prompt = self._prompts.get(prompt_id)
        if prompt is None:
            raise PromptNotFoundError
        if prompt.is_archived:
            raise PromptArchivedError
        return prompt

    def _version(self, prompt_id: UUID, number: int) -> PromptVersion:
        version = self._versions[prompt_id].get(number)
        if version is None:
            raise PromptVersionNotFoundError
        return version

    async def add_prompt(self, prompt: Prompt, first_version: PromptVersion) -> None:
        if first_version.prompt_id != prompt.prompt_id or first_version.number != 1:
            msg = "first_version must be version 1 of the prompt being added."
            raise ValueError(msg)
        async with self._lock:
            if prompt.prompt_id in self._prompts:
                raise PromptIdConflictError
            if prompt.key in self._keys:
                raise PromptKeyConflictError
            await self._checkpoint()
            self._prompts[prompt.prompt_id] = prompt
            self._versions[prompt.prompt_id] = {1: first_version}
            self._keys[prompt.key] = prompt.prompt_id

    async def create_draft(
        self,
        prompt_id: UUID,
        config: PromptConfig,
        *,
        version_id: UUID,
        expected_prompt_revision: int,
        now: datetime,
    ) -> PromptVersion:
        async with self._lock:
            prompt = self._mutable_prompt(prompt_id)
            if prompt.revision != expected_prompt_revision:
                raise VersionConflictError
            versions = self._versions[prompt_id]
            if any(v.status is AgentLifecycleStatus.DRAFT for v in versions.values()):
                raise DraftAlreadyExistsError("The prompt already has a draft version.")
            number = prompt.last_version_number + 1
            draft = PromptVersion(
                version_id=version_id,
                prompt_id=prompt_id,
                number=number,
                status=AgentLifecycleStatus.DRAFT,
                config=config,
                created_at=now,
                updated_at=now,
            )
            await self._checkpoint()
            versions[number] = draft
            self._prompts[prompt_id] = replace(
                prompt, last_version_number=number, revision=prompt.revision + 1, updated_at=now
            )
            return draft

    async def update_draft(
        self,
        prompt_id: UUID,
        number: int,
        config: PromptConfig,
        *,
        expected_revision: int,
        now: datetime,
    ) -> PromptVersion:
        async with self._lock:
            self._mutable_prompt(prompt_id)
            current = self._version(prompt_id, number)
            updated = current.with_config(config, now)  # VersionImmutableError if not a draft
            if current.revision != expected_revision:
                raise VersionConflictError
            await self._checkpoint()
            self._versions[prompt_id][number] = updated
            return updated

    async def _transition(
        self,
        prompt_id: UUID,
        number: int,
        target: AgentLifecycleStatus,
        expected_revision: int,
        now: datetime,
    ) -> PromptVersion:
        async with self._lock:
            prompt = self._mutable_prompt(prompt_id)
            current = self._version(prompt_id, number)
            updated = current.transition(target, now)  # InvalidStateTransitionError
            if current.revision != expected_revision:
                raise VersionConflictError
            await self._checkpoint()
            self._versions[prompt_id][number] = updated
            self._prompts[prompt_id] = replace(prompt, revision=prompt.revision + 1, updated_at=now)
            return updated

    async def publish_version(
        self, prompt_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> PromptVersion:
        return await self._transition(
            prompt_id, number, AgentLifecycleStatus.PUBLISHED, expected_revision, now
        )

    async def archive_version(
        self, prompt_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> PromptVersion:
        return await self._transition(
            prompt_id, number, AgentLifecycleStatus.ARCHIVED, expected_revision, now
        )

    async def archive_prompt(
        self, prompt_id: UUID, *, expected_prompt_revision: int, now: datetime
    ) -> PromptSnapshot:
        async with self._lock:
            prompt = self._mutable_prompt(prompt_id)
            if prompt.revision != expected_prompt_revision:
                raise VersionConflictError
            archived = {
                number: (
                    version
                    if version.status is AgentLifecycleStatus.ARCHIVED
                    else version.transition(AgentLifecycleStatus.ARCHIVED, now)
                )
                for number, version in self._versions[prompt_id].items()
            }
            await self._checkpoint()
            self._versions[prompt_id] = archived
            self._prompts[prompt_id] = replace(
                prompt, archived_at=now, updated_at=now, revision=prompt.revision + 1
            )
            snapshot = self._snapshot(prompt_id)
            assert snapshot is not None  # noqa: S101 - just stored
            return snapshot
