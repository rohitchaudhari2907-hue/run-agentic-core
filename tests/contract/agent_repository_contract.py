"""Reusable AgentRepository contract suite.

Subclass :class:`AgentRepositoryContract` and provide a ``repository`` fixture returning a fresh,
empty repository. The M3 PostgreSQL adapter must pass this exact suite unchanged.
"""

import asyncio
from collections.abc import Awaitable
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from support.builders import NOW, make_agent, make_config, make_version

from run_agentic.application.ports import AgentRepository
from run_agentic.domain.agent_registry import (
    Agent,
    AgentLifecycleStatus,
    AgentQuery,
    AgentVersion,
)
from run_agentic.domain.errors import (
    AgentArchivedError,
    AgentIdConflictError,
    AgentKeyConflictError,
    AgentNotExecutableError,
    AgentNotFoundError,
    AgentVersionNotFoundError,
    DraftAlreadyExistsError,
    InvalidStateTransitionError,
    RunAgenticError,
    VersionConflictError,
    VersionImmutableError,
    VersionNotExecutableError,
)

S = AgentLifecycleStatus
LATER = NOW + timedelta(minutes=1)


async def seed(repo: AgentRepository, key: str = "agent-one") -> tuple[Agent, AgentVersion]:
    agent = make_agent(key, last_version_number=1)
    version = make_version(agent, 1)
    await repo.add_agent(agent, version)
    return agent, version


async def seed_published(repo: AgentRepository, key: str = "agent-one") -> Agent:
    agent, v1 = await seed(repo, key)
    await repo.publish_version(agent.agent_id, 1, expected_revision=v1.revision, now=LATER)
    snapshot = await repo.get_snapshot(agent.agent_id)
    assert snapshot is not None
    return snapshot.agent


async def outcomes(*calls: Awaitable[object]) -> list[object]:
    return await asyncio.gather(*calls, return_exceptions=True)


def successes(results: list[object]) -> list[object]:
    return [r for r in results if not isinstance(r, BaseException)]


def failures(results: list[object]) -> list[BaseException]:
    return [r for r in results if isinstance(r, BaseException)]


class AgentRepositoryContract:
    @pytest.fixture
    def repository(self) -> AgentRepository:
        raise NotImplementedError

    # --- registration ---------------------------------------------------------------

    async def test_add_and_get_snapshot(self, repository: AgentRepository) -> None:
        agent, v1 = await seed(repository)
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        assert snapshot.agent == agent
        assert snapshot.versions == (v1,)

    async def test_unknown_agent_has_no_snapshot(self, repository: AgentRepository) -> None:
        assert await repository.get_snapshot(uuid4()) is None

    async def test_duplicate_key_rejected_and_nothing_stored(
        self, repository: AgentRepository
    ) -> None:
        await seed(repository, "same-key")
        other = make_agent("same-key", last_version_number=1)
        with pytest.raises(AgentKeyConflictError):
            await repository.add_agent(other, make_version(other, 1))
        assert await repository.get_snapshot(other.agent_id) is None

    async def test_duplicate_id_rejected(self, repository: AgentRepository) -> None:
        agent, _ = await seed(repository)
        clash = make_agent("other-key", agent_id=agent.agent_id, last_version_number=1)
        with pytest.raises(AgentIdConflictError):
            await repository.add_agent(clash, make_version(clash, 1))
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        assert snapshot.agent.key == agent.key

    async def test_first_version_must_match(self, repository: AgentRepository) -> None:
        agent = make_agent()
        with pytest.raises(ValueError, match="version 1"):
            await repository.add_agent(agent, make_version(agent, 2))

    async def test_concurrent_registration_of_same_key_has_one_winner(
        self, repository: AgentRepository
    ) -> None:
        pairs = [(a, make_version(a, 1)) for a in (make_agent("race-key") for _ in range(20))]
        results = await outcomes(*(repository.add_agent(a, v) for a, v in pairs))
        assert len(successes(results)) == 1
        assert all(isinstance(e, AgentKeyConflictError) for e in failures(results))

    # --- draft creation and version allocation -----------------------------------------

    async def test_create_draft_allocates_next_number(self, repository: AgentRepository) -> None:
        agent = await seed_published(repository)
        draft = await repository.create_draft(
            agent.agent_id,
            make_config("Two"),
            version_id=uuid4(),
            expected_agent_revision=agent.revision,
            now=LATER,
        )
        assert draft.number == 2
        assert draft.status is S.DRAFT
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        assert snapshot.agent.revision == agent.revision + 1
        assert [v.number for v in snapshot.versions] == [1, 2]

    async def test_one_draft_per_agent(self, repository: AgentRepository) -> None:
        agent, _ = await seed(repository)
        with pytest.raises(DraftAlreadyExistsError):
            await repository.create_draft(
                agent.agent_id,
                make_config(),
                version_id=uuid4(),
                expected_agent_revision=agent.revision,
                now=LATER,
            )

    async def test_numbers_are_never_reused_after_archiving(
        self, repository: AgentRepository
    ) -> None:
        agent, v1 = await seed(repository)
        await repository.archive_version(
            agent.agent_id, 1, expected_revision=v1.revision, now=LATER
        )
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        draft = await repository.create_draft(
            agent.agent_id,
            make_config(),
            version_id=uuid4(),
            expected_agent_revision=snapshot.agent.revision,
            now=LATER,
        )
        assert draft.number == 2

    async def test_stale_agent_revision_rejected(self, repository: AgentRepository) -> None:
        agent = await seed_published(repository)
        with pytest.raises(VersionConflictError):
            await repository.create_draft(
                agent.agent_id,
                make_config(),
                version_id=uuid4(),
                expected_agent_revision=agent.revision - 1,
                now=LATER,
            )

    async def test_unknown_agent_errors(self, repository: AgentRepository) -> None:
        missing = uuid4()
        with pytest.raises(AgentNotFoundError):
            await repository.create_draft(
                missing, make_config(), version_id=uuid4(), expected_agent_revision=1, now=LATER
            )
        with pytest.raises(AgentNotFoundError):
            await repository.publish_version(missing, 1, expected_revision=1, now=LATER)
        with pytest.raises(AgentNotFoundError):
            await repository.archive_agent(missing, expected_agent_revision=1, now=LATER)
        with pytest.raises(AgentNotFoundError):
            await repository.resolve_executable(missing, None)

    async def test_concurrent_draft_creation_allocates_unique_numbers(
        self, repository: AgentRepository
    ) -> None:
        agent = await seed_published(repository)
        results = await outcomes(
            *(
                repository.create_draft(
                    agent.agent_id,
                    make_config(f"C{i}"),
                    version_id=uuid4(),
                    expected_agent_revision=agent.revision,
                    now=LATER,
                )
                for i in range(50)
            )
        )
        assert len(successes(results)) == 1
        assert all(isinstance(e, RunAgenticError) for e in failures(results))
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        assert [v.number for v in snapshot.versions] == [1, 2]

    async def test_sequential_allocation_under_load_has_no_gaps_or_duplicates(
        self, repository: AgentRepository
    ) -> None:
        agent = await seed_published(repository)
        for expected_number in range(2, 12):
            snapshot = await repository.get_snapshot(agent.agent_id)
            assert snapshot is not None
            draft = await repository.create_draft(
                agent.agent_id,
                make_config(),
                version_id=uuid4(),
                expected_agent_revision=snapshot.agent.revision,
                now=LATER,
            )
            assert draft.number == expected_number
            await repository.publish_version(
                agent.agent_id, draft.number, expected_revision=draft.revision, now=LATER
            )

    # --- draft updates and publication ---------------------------------------------------

    async def test_update_draft_bumps_revision_and_keeps_agent_revision(
        self, repository: AgentRepository
    ) -> None:
        agent, v1 = await seed(repository)
        updated = await repository.update_draft(
            agent.agent_id,
            1,
            make_config("Changed"),
            expected_revision=v1.revision,
            now=LATER,
        )
        assert updated.revision == v1.revision + 1
        assert updated.config.display_name == "Changed"
        assert updated.created_at == v1.created_at
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        assert snapshot.agent.revision == agent.revision

    async def test_update_with_stale_revision_rejected_and_state_unchanged(
        self, repository: AgentRepository
    ) -> None:
        agent, v1 = await seed(repository)
        await repository.update_draft(
            agent.agent_id, 1, make_config("First"), expected_revision=v1.revision, now=LATER
        )
        with pytest.raises(VersionConflictError):
            await repository.update_draft(
                agent.agent_id, 1, make_config("Stale"), expected_revision=v1.revision, now=LATER
            )
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        assert snapshot.versions[0].config.display_name == "First"

    async def test_unknown_version_rejected(self, repository: AgentRepository) -> None:
        agent, _ = await seed(repository)
        with pytest.raises(AgentVersionNotFoundError):
            await repository.update_draft(
                agent.agent_id, 9, make_config(), expected_revision=1, now=LATER
            )
        with pytest.raises(AgentVersionNotFoundError):
            await repository.publish_version(agent.agent_id, 9, expected_revision=1, now=LATER)

    async def test_published_version_is_immutable(self, repository: AgentRepository) -> None:
        agent = await seed_published(repository)
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        published = snapshot.versions[0]
        with pytest.raises(VersionImmutableError):
            await repository.update_draft(
                agent.agent_id,
                1,
                make_config("Mutated"),
                expected_revision=published.revision,
                now=LATER,
            )
        after = await repository.get_snapshot(agent.agent_id)
        assert after is not None
        assert after.versions[0] == published

    async def test_publish_requires_current_revision_and_draft_state(
        self, repository: AgentRepository
    ) -> None:
        agent, v1 = await seed(repository)
        with pytest.raises(VersionConflictError):
            await repository.publish_version(
                agent.agent_id, 1, expected_revision=v1.revision + 5, now=LATER
            )
        published = await repository.publish_version(
            agent.agent_id, 1, expected_revision=v1.revision, now=LATER
        )
        assert published.status is S.PUBLISHED
        assert published.published_at == LATER
        with pytest.raises(InvalidStateTransitionError):
            await repository.publish_version(
                agent.agent_id, 1, expected_revision=published.revision, now=LATER
            )
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        assert snapshot.agent.revision == agent.revision + 1

    async def test_publish_cannot_race_with_draft_update(self, repository: AgentRepository) -> None:
        agent, v1 = await seed(repository)
        results = await outcomes(
            repository.publish_version(agent.agent_id, 1, expected_revision=v1.revision, now=LATER),
            repository.update_draft(
                agent.agent_id,
                1,
                make_config("Late"),
                expected_revision=v1.revision,
                now=LATER,
            ),
        )
        assert len(successes(results)) == 1
        assert len(failures(results)) == 1
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        version = snapshot.versions[0]
        if version.status is S.PUBLISHED:
            assert version.config.display_name == v1.config.display_name  # update never landed
        else:
            assert version.config.display_name == "Late"

    async def test_concurrent_publish_has_one_winner(self, repository: AgentRepository) -> None:
        agent, v1 = await seed(repository)
        results = await outcomes(
            *(
                repository.publish_version(
                    agent.agent_id, 1, expected_revision=v1.revision, now=LATER
                )
                for _ in range(25)
            )
        )
        assert len(successes(results)) == 1

    async def test_concurrent_updates_have_one_winner(self, repository: AgentRepository) -> None:
        agent, v1 = await seed(repository)
        results = await outcomes(
            *(
                repository.update_draft(
                    agent.agent_id,
                    1,
                    make_config(f"U{i}"),
                    expected_revision=v1.revision,
                    now=LATER,
                )
                for i in range(25)
            )
        )
        assert len(successes(results)) == 1
        assert all(isinstance(e, VersionConflictError) for e in failures(results))

    # --- archival ----------------------------------------------------------------------

    async def test_archive_version_and_double_archive(self, repository: AgentRepository) -> None:
        agent, v1 = await seed(repository)
        archived = await repository.archive_version(
            agent.agent_id, 1, expected_revision=v1.revision, now=LATER
        )
        assert archived.status is S.ARCHIVED
        with pytest.raises(InvalidStateTransitionError):
            await repository.archive_version(
                agent.agent_id, 1, expected_revision=archived.revision, now=LATER
            )
        with pytest.raises(VersionImmutableError):
            await repository.update_draft(
                agent.agent_id, 1, make_config(), expected_revision=archived.revision, now=LATER
            )

    async def test_archive_agent_archives_every_version_atomically(
        self, repository: AgentRepository
    ) -> None:
        agent = await seed_published(repository)
        draft = await repository.create_draft(
            agent.agent_id,
            make_config(),
            version_id=uuid4(),
            expected_agent_revision=agent.revision,
            now=LATER,
        )
        assert draft.number == 2
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        result = await repository.archive_agent(
            agent.agent_id, expected_agent_revision=snapshot.agent.revision, now=LATER
        )
        assert result.agent.is_archived
        assert all(v.status is S.ARCHIVED for v in result.versions)
        assert result.agent.revision == snapshot.agent.revision + 1
        assert await repository.get_snapshot(agent.agent_id) == result

    async def test_archived_agent_rejects_every_mutation(self, repository: AgentRepository) -> None:
        agent = await seed_published(repository)
        result = await repository.archive_agent(
            agent.agent_id, expected_agent_revision=agent.revision, now=LATER
        )
        revision = result.agent.revision
        with pytest.raises(AgentArchivedError):
            await repository.create_draft(
                agent.agent_id,
                make_config(),
                version_id=uuid4(),
                expected_agent_revision=revision,
                now=LATER,
            )
        with pytest.raises(AgentArchivedError):
            await repository.update_draft(
                agent.agent_id, 1, make_config(), expected_revision=1, now=LATER
            )
        with pytest.raises(AgentArchivedError):
            await repository.publish_version(agent.agent_id, 1, expected_revision=1, now=LATER)
        with pytest.raises(AgentArchivedError):
            await repository.archive_version(agent.agent_id, 1, expected_revision=1, now=LATER)
        with pytest.raises(AgentArchivedError):
            await repository.archive_agent(
                agent.agent_id, expected_agent_revision=revision, now=LATER
            )

    async def test_agent_archival_cannot_race_with_draft_creation(
        self, repository: AgentRepository
    ) -> None:
        agent = await seed_published(repository)
        results = await outcomes(
            repository.create_draft(
                agent.agent_id,
                make_config(),
                version_id=uuid4(),
                expected_agent_revision=agent.revision,
                now=LATER,
            ),
            repository.archive_agent(
                agent.agent_id, expected_agent_revision=agent.revision, now=LATER
            ),
        )
        assert len(successes(results)) == 1
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        if snapshot.agent.is_archived:
            assert all(v.status is S.ARCHIVED for v in snapshot.versions)
        else:
            assert [v.number for v in snapshot.versions] == [1, 2]

    async def test_agent_archival_cannot_race_with_publication(
        self, repository: AgentRepository
    ) -> None:
        agent, v1 = await seed(repository)
        results = await outcomes(
            repository.publish_version(agent.agent_id, 1, expected_revision=v1.revision, now=LATER),
            repository.archive_agent(
                agent.agent_id, expected_agent_revision=agent.revision, now=LATER
            ),
        )
        assert len(successes(results)) == 1
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        if snapshot.agent.is_archived:
            assert all(v.status is S.ARCHIVED for v in snapshot.versions)
        else:
            assert snapshot.versions[0].status is S.PUBLISHED

    # --- execution resolution ------------------------------------------------------------

    async def test_resolve_default_explicit_and_fallback(self, repository: AgentRepository) -> None:
        agent = await seed_published(repository)
        draft = await repository.create_draft(
            agent.agent_id,
            make_config("V2"),
            version_id=uuid4(),
            expected_agent_revision=agent.revision + 0,
            now=LATER,
        )
        v2 = await repository.publish_version(
            agent.agent_id, 2, expected_revision=draft.revision, now=LATER
        )
        default = await repository.resolve_executable(agent.agent_id, None)
        assert default.version.number == 2
        explicit = await repository.resolve_executable(agent.agent_id, 1)
        assert explicit.version.number == 1
        await repository.archive_version(
            agent.agent_id, 2, expected_revision=v2.revision, now=LATER
        )
        assert (await repository.resolve_executable(agent.agent_id, None)).version.number == 1
        with pytest.raises(VersionNotExecutableError):
            await repository.resolve_executable(agent.agent_id, 2)
        with pytest.raises(AgentVersionNotFoundError):
            await repository.resolve_executable(agent.agent_id, 3)

    async def test_resolution_snapshot_is_unaffected_by_later_changes(
        self, repository: AgentRepository
    ) -> None:
        agent = await seed_published(repository)
        resolved = await repository.resolve_executable(agent.agent_id, None)
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        await repository.archive_agent(
            agent.agent_id, expected_agent_revision=snapshot.agent.revision, now=LATER
        )
        assert resolved.version.status is S.PUBLISHED  # existing executions keep their snapshot
        with pytest.raises(AgentNotExecutableError):
            await repository.resolve_executable(agent.agent_id, None)
        with pytest.raises(AgentNotExecutableError):
            await repository.resolve_executable(agent.agent_id, 1)

    async def test_agent_without_published_version_is_not_executable(
        self, repository: AgentRepository
    ) -> None:
        agent, _ = await seed(repository)
        with pytest.raises(AgentNotExecutableError):
            await repository.resolve_executable(agent.agent_id, None)

    # --- immutability --------------------------------------------------------------------

    async def test_stored_configuration_cannot_be_mutated_through_returned_objects(
        self, repository: AgentRepository
    ) -> None:
        agent, _ = await seed(repository)
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        config = snapshot.versions[0].config
        with pytest.raises(TypeError):
            config.input_schema["type"] = "string"  # type: ignore[index]
        with pytest.raises(AttributeError):
            config.display_name = "x"  # type: ignore[misc]
        again = await repository.get_snapshot(agent.agent_id)
        assert again is not None
        assert again.versions[0].config.input_schema["type"] == "object"

    # --- exact version lookup by key -----------------------------------------------------

    async def test_find_version_returns_the_exact_version_in_any_state(
        self, repository: AgentRepository
    ) -> None:
        agent = await seed_published(repository, "lookup-one")
        await repository.create_draft(
            agent.agent_id,
            make_config("V2"),
            version_id=uuid4(),
            expected_agent_revision=agent.revision,
            now=LATER,
        )
        first = await repository.find_version("lookup-one", 1)
        second = await repository.find_version("lookup-one", 2)
        assert first is not None
        assert second is not None
        assert (first.agent.agent_id, first.version.number) == (agent.agent_id, 1)
        assert (first.version.status, second.version.status) == (S.PUBLISHED, S.DRAFT)
        assert (first.version.config.display_name, second.version.config.display_name) == (
            "V1",
            "V2",
        )

    async def test_find_version_is_none_for_an_unknown_key_or_number(
        self, repository: AgentRepository
    ) -> None:
        await seed(repository, "lookup-one")
        assert await repository.find_version("lookup-two", 1) is None
        assert await repository.find_version("lookup-one", 2) is None
        assert await repository.find_version("lookup-one", 0) is None

    async def test_find_version_shows_archival(self, repository: AgentRepository) -> None:
        agent = await seed_published(repository, "lookup-one")
        await repository.archive_agent(
            agent.agent_id, expected_agent_revision=agent.revision, now=LATER
        )
        found = await repository.find_version("lookup-one", 1)
        assert found is not None
        assert found.agent.is_archived
        assert found.version.status is S.ARCHIVED

    # --- listing -------------------------------------------------------------------------

    async def test_listing_is_paginated_and_deterministic(
        self, repository: AgentRepository
    ) -> None:
        ids: list[UUID] = []
        for index in range(7):
            agent, _ = await seed(repository, f"agent-{index}x")
            ids.append(agent.agent_id)
        first = await repository.list_agents(AgentQuery(limit=3))
        second = await repository.list_agents(AgentQuery(limit=3, offset=3))
        third = await repository.list_agents(AgentQuery(limit=3, offset=6))
        keys = [s.agent.key for page in (first, second, third) for s in page.items]
        assert keys == sorted(keys)
        assert len(set(keys)) == 7
        assert first.total == 7
        assert await repository.list_agents(AgentQuery(limit=3)) == first

    async def test_listing_reflects_lifecycle(self, repository: AgentRepository) -> None:
        await seed_published(repository, "published-one")
        await seed(repository, "draft-one")
        published = await repository.list_agents(AgentQuery(status=S.PUBLISHED))
        drafts = await repository.list_agents(AgentQuery(status=S.DRAFT))
        assert [s.agent.key for s in published.items] == ["published-one"]
        assert published.items[0].default_version == 1
        assert [s.agent.key for s in drafts.items] == ["draft-one"]
