"""Reusable PromptRepository contract suite.

Subclass :class:`PromptRepositoryContract` and provide a ``repository`` fixture returning a fresh,
empty repository. The PostgreSQL adapter (M5 Phase 8) must pass this exact suite unchanged.
"""

import asyncio
from collections.abc import Awaitable
from datetime import timedelta
from uuid import uuid4

import pytest
from support.prompts import NOW, make_prompt, make_prompt_config, make_prompt_version

from run_agentic.application.ports import PromptRepository
from run_agentic.domain.errors import (
    DraftAlreadyExistsError,
    InvalidStateTransitionError,
    PromptArchivedError,
    PromptIdConflictError,
    PromptKeyConflictError,
    PromptNotFoundError,
    PromptVersionNotFoundError,
    VersionConflictError,
    VersionImmutableError,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.prompts import Prompt, PromptQuery, PromptVersion

S = AgentLifecycleStatus
LATER = NOW + timedelta(minutes=1)


async def seed(repo: PromptRepository, key: str = "prompt-one") -> tuple[Prompt, PromptVersion]:
    prompt = make_prompt(key)
    version = make_prompt_version(prompt, 1)
    await repo.add_prompt(prompt, version)
    return prompt, version


async def seed_published(repo: PromptRepository, key: str = "prompt-one") -> Prompt:
    prompt, v1 = await seed(repo, key)
    await repo.publish_version(prompt.prompt_id, 1, expected_revision=v1.revision, now=LATER)
    snapshot = await repo.get_snapshot(prompt.prompt_id)
    assert snapshot is not None
    return snapshot.prompt


async def outcomes(*calls: Awaitable[object]) -> list[object]:
    return await asyncio.gather(*calls, return_exceptions=True)


def successes(results: list[object]) -> list[object]:
    return [r for r in results if not isinstance(r, BaseException)]


def failures(results: list[object]) -> list[BaseException]:
    return [r for r in results if isinstance(r, BaseException)]


class PromptRepositoryContract:
    @pytest.fixture
    def repository(self) -> PromptRepository:
        raise NotImplementedError

    # --- add and read ---------------------------------------------------------------------

    async def test_find_version_resolves_an_exact_key_and_number(
        self, repository: PromptRepository
    ) -> None:
        prompt, v1 = await seed(repository, "find-me")
        found = await repository.find_version("find-me", 1)
        assert found is not None
        assert found[0].prompt_id == prompt.prompt_id
        assert found[1].version_id == v1.version_id

    async def test_find_version_is_none_for_unknown_key_or_number(
        self, repository: PromptRepository
    ) -> None:
        await seed(repository, "find-me")
        assert await repository.find_version("nothing", 1) is None
        assert await repository.find_version("find-me", 2) is None

    async def test_add_and_get_snapshot(self, repository: PromptRepository) -> None:
        prompt, version = await seed(repository)
        snapshot = await repository.get_snapshot(prompt.prompt_id)
        assert snapshot is not None
        assert snapshot.prompt == prompt
        assert snapshot.versions == (version,)

    async def test_unknown_prompt_has_no_snapshot(self, repository: PromptRepository) -> None:
        assert await repository.get_snapshot(uuid4()) is None

    async def test_duplicate_key_conflicts_and_stores_nothing(
        self, repository: PromptRepository
    ) -> None:
        await seed(repository, "same-key")
        other = make_prompt("same-key")
        with pytest.raises(PromptKeyConflictError):
            await repository.add_prompt(other, make_prompt_version(other, 1))
        assert await repository.get_snapshot(other.prompt_id) is None

    async def test_duplicate_id_conflicts(self, repository: PromptRepository) -> None:
        prompt, _ = await seed(repository)
        clone = make_prompt("another-key", prompt_id=prompt.prompt_id)
        with pytest.raises(PromptIdConflictError):
            await repository.add_prompt(clone, make_prompt_version(clone, 1))

    async def test_first_version_must_be_number_one_of_the_prompt(
        self, repository: PromptRepository
    ) -> None:
        prompt = make_prompt()
        with pytest.raises(ValueError, match="version 1"):
            await repository.add_prompt(prompt, make_prompt_version(prompt, 2))
        with pytest.raises(ValueError, match="version 1"):
            await repository.add_prompt(prompt, make_prompt_version(make_prompt("other-key"), 1))

    async def test_two_repositories_do_not_share_state(self, repository: PromptRepository) -> None:
        from run_agentic.infrastructure.in_memory_prompt_repository import (
            InMemoryPromptRepository,
        )

        if not isinstance(repository, InMemoryPromptRepository):
            pytest.skip("instance isolation is specific to the in-memory adapter")
        prompt, _ = await seed(repository)
        assert await InMemoryPromptRepository().get_snapshot(prompt.prompt_id) is None

    # --- drafts ---------------------------------------------------------------------------

    async def test_create_draft_requires_no_existing_draft(
        self, repository: PromptRepository
    ) -> None:
        prompt, _ = await seed(repository)
        with pytest.raises(DraftAlreadyExistsError):
            await repository.create_draft(
                prompt.prompt_id,
                make_prompt_config("N"),
                version_id=uuid4(),
                expected_prompt_revision=prompt.revision,
                now=LATER,
            )

    async def test_create_draft_after_publish_allocates_next_number(
        self, repository: PromptRepository
    ) -> None:
        prompt = await seed_published(repository)
        draft = await repository.create_draft(
            prompt.prompt_id,
            make_prompt_config("Two"),
            version_id=uuid4(),
            expected_prompt_revision=prompt.revision,
            now=LATER,
        )
        assert (draft.number, draft.status, draft.revision) == (2, S.DRAFT, 1)
        snapshot = await repository.get_snapshot(prompt.prompt_id)
        assert snapshot is not None
        assert snapshot.prompt.last_version_number == 2
        assert snapshot.prompt.revision == prompt.revision + 1

    async def test_create_draft_with_stale_revision_conflicts(
        self, repository: PromptRepository
    ) -> None:
        prompt = await seed_published(repository)
        with pytest.raises(VersionConflictError):
            await repository.create_draft(
                prompt.prompt_id,
                make_prompt_config("N"),
                version_id=uuid4(),
                expected_prompt_revision=prompt.revision - 1,
                now=LATER,
            )

    async def test_update_draft_replaces_config_and_bumps_revision(
        self, repository: PromptRepository
    ) -> None:
        prompt, v1 = await seed(repository)
        config = make_prompt_config("Changed", system="New {{tone}}")
        updated = await repository.update_draft(
            prompt.prompt_id, 1, config, expected_revision=v1.revision, now=LATER
        )
        assert updated.config == config
        assert updated.revision == v1.revision + 1
        assert updated.updated_at == LATER

    async def test_update_draft_with_stale_revision_conflicts(
        self, repository: PromptRepository
    ) -> None:
        prompt, v1 = await seed(repository)
        with pytest.raises(VersionConflictError):
            await repository.update_draft(
                prompt.prompt_id,
                1,
                make_prompt_config("X"),
                expected_revision=v1.revision + 1,
                now=LATER,
            )

    async def test_published_version_is_immutable(self, repository: PromptRepository) -> None:
        prompt = await seed_published(repository)
        with pytest.raises(VersionImmutableError):
            await repository.update_draft(
                prompt.prompt_id, 1, make_prompt_config("X"), expected_revision=2, now=LATER
            )

    async def test_archived_version_is_immutable(self, repository: PromptRepository) -> None:
        prompt, v1 = await seed(repository)
        archived = await repository.archive_version(
            prompt.prompt_id, 1, expected_revision=v1.revision, now=LATER
        )
        with pytest.raises(VersionImmutableError):
            await repository.update_draft(
                prompt.prompt_id,
                1,
                make_prompt_config("X"),
                expected_revision=archived.revision,
                now=LATER,
            )

    async def test_update_unknown_targets(self, repository: PromptRepository) -> None:
        with pytest.raises(PromptNotFoundError):
            await repository.update_draft(
                uuid4(), 1, make_prompt_config(), expected_revision=1, now=LATER
            )
        prompt, _ = await seed(repository)
        with pytest.raises(PromptVersionNotFoundError):
            await repository.update_draft(
                prompt.prompt_id, 9, make_prompt_config(), expected_revision=1, now=LATER
            )

    # --- publish and archive --------------------------------------------------------------

    async def test_publish_sets_status_timestamp_and_bumps_both_revisions(
        self, repository: PromptRepository
    ) -> None:
        prompt, v1 = await seed(repository)
        published = await repository.publish_version(
            prompt.prompt_id, 1, expected_revision=v1.revision, now=LATER
        )
        assert published.status is S.PUBLISHED
        assert published.published_at == LATER
        assert published.revision == v1.revision + 1
        snapshot = await repository.get_snapshot(prompt.prompt_id)
        assert snapshot is not None
        assert snapshot.prompt.revision == prompt.revision + 1

    async def test_publish_with_stale_revision_conflicts_and_changes_nothing(
        self, repository: PromptRepository
    ) -> None:
        prompt, v1 = await seed(repository)
        with pytest.raises(VersionConflictError):
            await repository.publish_version(
                prompt.prompt_id, 1, expected_revision=v1.revision + 5, now=LATER
            )
        snapshot = await repository.get_snapshot(prompt.prompt_id)
        assert snapshot is not None
        assert snapshot.versions == (v1,)

    async def test_publish_twice_is_an_invalid_transition(
        self, repository: PromptRepository
    ) -> None:
        prompt = await seed_published(repository)
        with pytest.raises(InvalidStateTransitionError):
            await repository.publish_version(prompt.prompt_id, 1, expected_revision=2, now=LATER)

    async def test_archive_version_then_no_further_transition(
        self, repository: PromptRepository
    ) -> None:
        prompt = await seed_published(repository)
        archived = await repository.archive_version(
            prompt.prompt_id, 1, expected_revision=2, now=LATER
        )
        assert archived.status is S.ARCHIVED
        assert archived.archived_at == LATER
        with pytest.raises(InvalidStateTransitionError):
            await repository.archive_version(
                prompt.prompt_id, 1, expected_revision=archived.revision, now=LATER
            )

    async def test_archive_prompt_archives_every_version_and_blocks_mutation(
        self, repository: PromptRepository
    ) -> None:
        prompt = await seed_published(repository)
        draft = await repository.create_draft(
            prompt.prompt_id,
            make_prompt_config("Two"),
            version_id=uuid4(),
            expected_prompt_revision=prompt.revision,
            now=LATER,
        )
        current = await repository.get_snapshot(prompt.prompt_id)
        assert current is not None
        snapshot = await repository.archive_prompt(
            prompt.prompt_id, expected_prompt_revision=current.prompt.revision, now=LATER
        )
        assert snapshot.prompt.is_archived
        assert {v.status for v in snapshot.versions} == {S.ARCHIVED}
        with pytest.raises(PromptArchivedError):
            await repository.update_draft(
                prompt.prompt_id,
                draft.number,
                make_prompt_config("X"),
                expected_revision=draft.revision,
                now=LATER,
            )
        with pytest.raises(PromptArchivedError):
            await repository.archive_prompt(
                prompt.prompt_id,
                expected_prompt_revision=snapshot.prompt.revision,
                now=LATER,
            )

    async def test_archive_prompt_with_stale_revision_conflicts(
        self, repository: PromptRepository
    ) -> None:
        prompt, _ = await seed(repository)
        with pytest.raises(VersionConflictError):
            await repository.archive_prompt(
                prompt.prompt_id, expected_prompt_revision=prompt.revision + 3, now=LATER
            )

    # --- concurrency ----------------------------------------------------------------------

    async def test_concurrent_publish_of_one_draft_has_exactly_one_winner(
        self, repository: PromptRepository
    ) -> None:
        prompt, v1 = await seed(repository)
        results = await outcomes(
            *(
                repository.publish_version(
                    prompt.prompt_id, 1, expected_revision=v1.revision, now=LATER
                )
                for _ in range(8)
            )
        )
        assert len(successes(results)) == 1
        assert len(failures(results)) == 7
        assert all(
            isinstance(f, VersionConflictError | InvalidStateTransitionError)
            for f in failures(results)
        )
        snapshot = await repository.get_snapshot(prompt.prompt_id)
        assert snapshot is not None
        assert snapshot.versions[0].status is S.PUBLISHED
        assert snapshot.prompt.revision == prompt.revision + 1

    async def test_concurrent_draft_creation_has_exactly_one_winner(
        self, repository: PromptRepository
    ) -> None:
        prompt = await seed_published(repository)
        results = await outcomes(
            *(
                repository.create_draft(
                    prompt.prompt_id,
                    make_prompt_config(f"D{i}"),
                    version_id=uuid4(),
                    expected_prompt_revision=prompt.revision,
                    now=LATER,
                )
                for i in range(6)
            )
        )
        assert len(successes(results)) == 1
        snapshot = await repository.get_snapshot(prompt.prompt_id)
        assert snapshot is not None
        assert [v.number for v in snapshot.versions] == [1, 2]

    async def test_concurrent_registration_of_one_key_has_exactly_one_winner(
        self, repository: PromptRepository
    ) -> None:
        candidates = [make_prompt("race-key") for _ in range(6)]
        results = await outcomes(
            *(repository.add_prompt(p, make_prompt_version(p, 1)) for p in candidates)
        )
        assert len(successes(results)) == 1
        assert all(isinstance(f, PromptKeyConflictError) for f in failures(results))
        page = await repository.list_prompts(PromptQuery(key="race-key"))
        assert page.total == 1

    # --- listing --------------------------------------------------------------------------

    async def _seed_catalogue(self, repository: PromptRepository) -> None:
        for index, (key, name) in enumerate(
            [
                ("alpha-prompt", "Refund policy"),
                ("beta-prompt", "Shipping policy"),
                ("gamma-prompt", "Greeting"),
                ("delta-prompt", "REFUND helper"),
            ]
        ):
            prompt = make_prompt(
                key,
                created_at=NOW + timedelta(seconds=index),
                updated_at=NOW + timedelta(seconds=index),
            )
            version = make_prompt_version(prompt, 1)
            version = type(version)(
                version_id=version.version_id,
                prompt_id=version.prompt_id,
                number=1,
                status=S.DRAFT,
                config=make_prompt_config(name),
                created_at=version.created_at,
                updated_at=version.updated_at,
            )
            await repository.add_prompt(prompt, version)
        # publish "beta-prompt"
        page = await repository.list_prompts(PromptQuery(key="beta-prompt"))
        beta = page.items[0].prompt
        await repository.publish_version(beta.prompt_id, 1, expected_revision=1, now=LATER)

    async def test_filter_by_text_is_case_insensitive(self, repository: PromptRepository) -> None:
        await self._seed_catalogue(repository)
        page = await repository.list_prompts(PromptQuery(text="refund"))
        assert [i.prompt.key for i in page.items] == ["alpha-prompt", "delta-prompt"]
        assert page.total == 2

    async def test_filter_by_status_and_key(self, repository: PromptRepository) -> None:
        await self._seed_catalogue(repository)
        published = await repository.list_prompts(PromptQuery(status=S.PUBLISHED))
        assert [i.prompt.key for i in published.items] == ["beta-prompt"]
        assert published.items[0].default_version == 1
        draft = await repository.list_prompts(PromptQuery(status=S.DRAFT))
        assert draft.total == 3
        assert all(i.default_version is None for i in draft.items)
        by_key = await repository.list_prompts(PromptQuery(key="gamma-prompt"))
        assert by_key.total == 1

    async def test_sorting_ascending_and_descending_with_stable_ties(
        self, repository: PromptRepository
    ) -> None:
        await self._seed_catalogue(repository)
        by_key = await repository.list_prompts(PromptQuery(sort="key"))
        assert [i.prompt.key for i in by_key.items] == [
            "alpha-prompt",
            "beta-prompt",
            "delta-prompt",
            "gamma-prompt",
        ]
        newest = await repository.list_prompts(PromptQuery(sort="-created_at"))
        assert next(i.prompt.key for i in newest.items) == "delta-prompt"

    async def test_pagination_reports_the_true_total_even_beyond_the_end(
        self, repository: PromptRepository
    ) -> None:
        await self._seed_catalogue(repository)
        first = await repository.list_prompts(PromptQuery(limit=3, offset=0))
        second = await repository.list_prompts(PromptQuery(limit=3, offset=3))
        beyond = await repository.list_prompts(PromptQuery(limit=3, offset=50))
        assert (len(first.items), len(second.items), len(beyond.items)) == (3, 1, 0)
        assert first.total == second.total == beyond.total == 4
        keys = [i.prompt.key for i in (*first.items, *second.items)]
        assert keys == sorted(keys)
        assert len(set(keys)) == 4
