"""Reusable ToolRepository contract suite.

Subclass :class:`ToolRepositoryContract` and provide a ``repository`` fixture returning a fresh,
empty repository. The PostgreSQL adapter (M5 Phase 8) must pass this exact suite unchanged.
"""

import asyncio
from collections.abc import Awaitable
from datetime import timedelta
from uuid import uuid4

import pytest
from support.tools import NOW, make_tool, make_tool_config, make_tool_version

from run_agentic.application.ports import ToolRepository
from run_agentic.domain.errors import (
    DraftAlreadyExistsError,
    InvalidStateTransitionError,
    ToolArchivedError,
    ToolIdConflictError,
    ToolKeyConflictError,
    ToolNotFoundError,
    ToolVersionNotFoundError,
    VersionConflictError,
    VersionImmutableError,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.tools import Tool, ToolQuery, ToolVersion

S = AgentLifecycleStatus
LATER = NOW + timedelta(minutes=1)


async def seed(repo: ToolRepository, key: str = "tool-one") -> tuple[Tool, ToolVersion]:
    tool = make_tool(key)
    version = make_tool_version(tool, 1)
    await repo.add_tool(tool, version)
    return tool, version


async def seed_published(repo: ToolRepository, key: str = "tool-one") -> Tool:
    tool, v1 = await seed(repo, key)
    await repo.publish_version(tool.tool_id, 1, expected_revision=v1.revision, now=LATER)
    snapshot = await repo.get_snapshot(tool.tool_id)
    assert snapshot is not None
    return snapshot.tool


async def outcomes(*calls: Awaitable[object]) -> list[object]:
    return await asyncio.gather(*calls, return_exceptions=True)


def successes(results: list[object]) -> list[object]:
    return [r for r in results if not isinstance(r, BaseException)]


def failures(results: list[object]) -> list[BaseException]:
    return [r for r in results if isinstance(r, BaseException)]


class ToolRepositoryContract:
    @pytest.fixture
    def repository(self) -> ToolRepository:
        raise NotImplementedError

    # --- add and read ---------------------------------------------------------------------

    async def test_find_version_resolves_an_exact_key_and_number(
        self, repository: ToolRepository
    ) -> None:
        tool, v1 = await seed(repository, "find-me")
        found = await repository.find_version("find-me", 1)
        assert found is not None
        assert found[0].tool_id == tool.tool_id
        assert found[1].version_id == v1.version_id

    async def test_find_version_is_none_for_unknown_key_or_number(
        self, repository: ToolRepository
    ) -> None:
        await seed(repository, "find-me")
        assert await repository.find_version("nothing", 1) is None
        assert await repository.find_version("find-me", 2) is None

    async def test_add_and_get_snapshot(self, repository: ToolRepository) -> None:
        tool, version = await seed(repository)
        snapshot = await repository.get_snapshot(tool.tool_id)
        assert snapshot is not None
        assert snapshot.tool == tool
        assert snapshot.versions == (version,)

    async def test_unknown_tool_has_no_snapshot(self, repository: ToolRepository) -> None:
        assert await repository.get_snapshot(uuid4()) is None

    async def test_duplicate_key_conflicts_and_stores_nothing(
        self, repository: ToolRepository
    ) -> None:
        await seed(repository, "same-key")
        other = make_tool("same-key")
        with pytest.raises(ToolKeyConflictError):
            await repository.add_tool(other, make_tool_version(other, 1))
        assert await repository.get_snapshot(other.tool_id) is None

    async def test_duplicate_id_conflicts(self, repository: ToolRepository) -> None:
        tool, _ = await seed(repository)
        clone = make_tool("another-key", tool_id=tool.tool_id)
        with pytest.raises(ToolIdConflictError):
            await repository.add_tool(clone, make_tool_version(clone, 1))

    async def test_first_version_must_be_number_one_of_the_tool(
        self, repository: ToolRepository
    ) -> None:
        tool = make_tool()
        with pytest.raises(ValueError, match="version 1"):
            await repository.add_tool(tool, make_tool_version(tool, 2))
        with pytest.raises(ValueError, match="version 1"):
            await repository.add_tool(tool, make_tool_version(make_tool("other-key"), 1))

    async def test_two_repositories_do_not_share_state(self, repository: ToolRepository) -> None:
        from run_agentic.infrastructure.in_memory_tool_repository import (
            InMemoryToolRepository,
        )

        if not isinstance(repository, InMemoryToolRepository):
            pytest.skip("instance isolation is specific to the in-memory adapter")
        tool, _ = await seed(repository)
        assert await InMemoryToolRepository().get_snapshot(tool.tool_id) is None

    # --- drafts ---------------------------------------------------------------------------

    async def test_create_draft_requires_no_existing_draft(
        self, repository: ToolRepository
    ) -> None:
        tool, _ = await seed(repository)
        with pytest.raises(DraftAlreadyExistsError):
            await repository.create_draft(
                tool.tool_id,
                make_tool_config("N"),
                version_id=uuid4(),
                expected_tool_revision=tool.revision,
                now=LATER,
            )

    async def test_create_draft_after_publish_allocates_next_number(
        self, repository: ToolRepository
    ) -> None:
        tool = await seed_published(repository)
        draft = await repository.create_draft(
            tool.tool_id,
            make_tool_config("Two"),
            version_id=uuid4(),
            expected_tool_revision=tool.revision,
            now=LATER,
        )
        assert (draft.number, draft.status, draft.revision) == (2, S.DRAFT, 1)
        snapshot = await repository.get_snapshot(tool.tool_id)
        assert snapshot is not None
        assert snapshot.tool.last_version_number == 2
        assert snapshot.tool.revision == tool.revision + 1

    async def test_create_draft_with_stale_revision_conflicts(
        self, repository: ToolRepository
    ) -> None:
        tool = await seed_published(repository)
        with pytest.raises(VersionConflictError):
            await repository.create_draft(
                tool.tool_id,
                make_tool_config("N"),
                version_id=uuid4(),
                expected_tool_revision=tool.revision - 1,
                now=LATER,
            )

    async def test_update_draft_replaces_config_and_bumps_revision(
        self, repository: ToolRepository
    ) -> None:
        tool, v1 = await seed(repository)
        config = make_tool_config("Changed", description="New")
        updated = await repository.update_draft(
            tool.tool_id, 1, config, expected_revision=v1.revision, now=LATER
        )
        assert updated.config == config
        assert updated.revision == v1.revision + 1
        assert updated.updated_at == LATER

    async def test_update_draft_with_stale_revision_conflicts(
        self, repository: ToolRepository
    ) -> None:
        tool, v1 = await seed(repository)
        with pytest.raises(VersionConflictError):
            await repository.update_draft(
                tool.tool_id,
                1,
                make_tool_config("X"),
                expected_revision=v1.revision + 1,
                now=LATER,
            )

    async def test_published_version_is_immutable(self, repository: ToolRepository) -> None:
        tool = await seed_published(repository)
        with pytest.raises(VersionImmutableError):
            await repository.update_draft(
                tool.tool_id, 1, make_tool_config("X"), expected_revision=2, now=LATER
            )

    async def test_archived_version_is_immutable(self, repository: ToolRepository) -> None:
        tool, v1 = await seed(repository)
        archived = await repository.archive_version(
            tool.tool_id, 1, expected_revision=v1.revision, now=LATER
        )
        with pytest.raises(VersionImmutableError):
            await repository.update_draft(
                tool.tool_id,
                1,
                make_tool_config("X"),
                expected_revision=archived.revision,
                now=LATER,
            )

    async def test_update_unknown_targets(self, repository: ToolRepository) -> None:
        with pytest.raises(ToolNotFoundError):
            await repository.update_draft(
                uuid4(), 1, make_tool_config(), expected_revision=1, now=LATER
            )
        tool, _ = await seed(repository)
        with pytest.raises(ToolVersionNotFoundError):
            await repository.update_draft(
                tool.tool_id, 9, make_tool_config(), expected_revision=1, now=LATER
            )

    # --- publish and archive --------------------------------------------------------------

    async def test_publish_sets_status_timestamp_and_bumps_both_revisions(
        self, repository: ToolRepository
    ) -> None:
        tool, v1 = await seed(repository)
        published = await repository.publish_version(
            tool.tool_id, 1, expected_revision=v1.revision, now=LATER
        )
        assert published.status is S.PUBLISHED
        assert published.published_at == LATER
        assert published.revision == v1.revision + 1
        snapshot = await repository.get_snapshot(tool.tool_id)
        assert snapshot is not None
        assert snapshot.tool.revision == tool.revision + 1

    async def test_a_contract_hash_is_stored_at_publication_and_not_inherited(
        self, repository: ToolRepository
    ) -> None:
        tool, v1 = await seed(repository)
        assert v1.contract_hash is None
        published = await repository.publish_version(
            tool.tool_id, 1, expected_revision=v1.revision, now=LATER, contract_hash="a" * 64
        )
        assert published.contract_hash == "a" * 64
        snapshot = await repository.get_snapshot(tool.tool_id)
        assert snapshot is not None
        draft = await repository.create_draft(
            tool.tool_id,
            published.config,
            version_id=uuid4(),
            expected_tool_revision=snapshot.tool.revision,
            now=LATER,
        )
        assert draft.contract_hash is None
        archived = await repository.archive_version(
            tool.tool_id, 1, expected_revision=published.revision, now=LATER
        )
        assert archived.contract_hash == "a" * 64

    async def test_publish_with_stale_revision_conflicts_and_changes_nothing(
        self, repository: ToolRepository
    ) -> None:
        tool, v1 = await seed(repository)
        with pytest.raises(VersionConflictError):
            await repository.publish_version(
                tool.tool_id, 1, expected_revision=v1.revision + 5, now=LATER
            )
        snapshot = await repository.get_snapshot(tool.tool_id)
        assert snapshot is not None
        assert snapshot.versions == (v1,)

    async def test_publish_twice_is_an_invalid_transition(self, repository: ToolRepository) -> None:
        tool = await seed_published(repository)
        with pytest.raises(InvalidStateTransitionError):
            await repository.publish_version(tool.tool_id, 1, expected_revision=2, now=LATER)

    async def test_archive_version_then_no_further_transition(
        self, repository: ToolRepository
    ) -> None:
        tool = await seed_published(repository)
        archived = await repository.archive_version(tool.tool_id, 1, expected_revision=2, now=LATER)
        assert archived.status is S.ARCHIVED
        assert archived.archived_at == LATER
        with pytest.raises(InvalidStateTransitionError):
            await repository.archive_version(
                tool.tool_id, 1, expected_revision=archived.revision, now=LATER
            )

    async def test_archive_tool_archives_every_version_and_blocks_mutation(
        self, repository: ToolRepository
    ) -> None:
        tool = await seed_published(repository)
        draft = await repository.create_draft(
            tool.tool_id,
            make_tool_config("Two"),
            version_id=uuid4(),
            expected_tool_revision=tool.revision,
            now=LATER,
        )
        current = await repository.get_snapshot(tool.tool_id)
        assert current is not None
        snapshot = await repository.archive_tool(
            tool.tool_id, expected_tool_revision=current.tool.revision, now=LATER
        )
        assert snapshot.tool.is_archived
        assert {v.status for v in snapshot.versions} == {S.ARCHIVED}
        with pytest.raises(ToolArchivedError):
            await repository.update_draft(
                tool.tool_id,
                draft.number,
                make_tool_config("X"),
                expected_revision=draft.revision,
                now=LATER,
            )
        with pytest.raises(ToolArchivedError):
            await repository.archive_tool(
                tool.tool_id,
                expected_tool_revision=snapshot.tool.revision,
                now=LATER,
            )

    async def test_archive_tool_with_stale_revision_conflicts(
        self, repository: ToolRepository
    ) -> None:
        tool, _ = await seed(repository)
        with pytest.raises(VersionConflictError):
            await repository.archive_tool(
                tool.tool_id, expected_tool_revision=tool.revision + 3, now=LATER
            )

    # --- concurrency ----------------------------------------------------------------------

    async def test_concurrent_publish_of_one_draft_has_exactly_one_winner(
        self, repository: ToolRepository
    ) -> None:
        tool, v1 = await seed(repository)
        results = await outcomes(
            *(
                repository.publish_version(
                    tool.tool_id, 1, expected_revision=v1.revision, now=LATER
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
        snapshot = await repository.get_snapshot(tool.tool_id)
        assert snapshot is not None
        assert snapshot.versions[0].status is S.PUBLISHED
        assert snapshot.tool.revision == tool.revision + 1

    async def test_concurrent_draft_creation_has_exactly_one_winner(
        self, repository: ToolRepository
    ) -> None:
        tool = await seed_published(repository)
        results = await outcomes(
            *(
                repository.create_draft(
                    tool.tool_id,
                    make_tool_config(f"D{i}"),
                    version_id=uuid4(),
                    expected_tool_revision=tool.revision,
                    now=LATER,
                )
                for i in range(6)
            )
        )
        assert len(successes(results)) == 1
        snapshot = await repository.get_snapshot(tool.tool_id)
        assert snapshot is not None
        assert [v.number for v in snapshot.versions] == [1, 2]

    async def test_concurrent_registration_of_one_key_has_exactly_one_winner(
        self, repository: ToolRepository
    ) -> None:
        candidates = [make_tool("race-key") for _ in range(6)]
        results = await outcomes(
            *(repository.add_tool(p, make_tool_version(p, 1)) for p in candidates)
        )
        assert len(successes(results)) == 1
        assert all(isinstance(f, ToolKeyConflictError) for f in failures(results))
        page = await repository.list_tools(ToolQuery(key="race-key"))
        assert page.total == 1

    # --- listing --------------------------------------------------------------------------

    async def _seed_catalogue(self, repository: ToolRepository) -> None:
        for index, (key, name) in enumerate(
            [
                ("alpha-tool", "Refund policy"),
                ("beta-tool", "Shipping policy"),
                ("gamma-tool", "Greeting"),
                ("delta-tool", "REFUND helper"),
            ]
        ):
            tool = make_tool(
                key,
                created_at=NOW + timedelta(seconds=index),
                updated_at=NOW + timedelta(seconds=index),
            )
            version = make_tool_version(tool, 1)
            version = type(version)(
                version_id=version.version_id,
                tool_id=version.tool_id,
                number=1,
                status=S.DRAFT,
                config=make_tool_config(name),
                created_at=version.created_at,
                updated_at=version.updated_at,
            )
            await repository.add_tool(tool, version)
        # publish "beta-tool"
        page = await repository.list_tools(ToolQuery(key="beta-tool"))
        beta = page.items[0].tool
        await repository.publish_version(beta.tool_id, 1, expected_revision=1, now=LATER)

    async def test_filter_by_text_is_case_insensitive(self, repository: ToolRepository) -> None:
        await self._seed_catalogue(repository)
        page = await repository.list_tools(ToolQuery(text="refund"))
        assert [i.tool.key for i in page.items] == ["alpha-tool", "delta-tool"]
        assert page.total == 2

    async def test_filter_by_status_and_key(self, repository: ToolRepository) -> None:
        await self._seed_catalogue(repository)
        published = await repository.list_tools(ToolQuery(status=S.PUBLISHED))
        assert [i.tool.key for i in published.items] == ["beta-tool"]
        assert published.items[0].default_version == 1
        draft = await repository.list_tools(ToolQuery(status=S.DRAFT))
        assert draft.total == 3
        assert all(i.default_version is None for i in draft.items)
        by_key = await repository.list_tools(ToolQuery(key="gamma-tool"))
        assert by_key.total == 1

    async def test_sorting_ascending_and_descending_with_stable_ties(
        self, repository: ToolRepository
    ) -> None:
        await self._seed_catalogue(repository)
        by_key = await repository.list_tools(ToolQuery(sort="key"))
        assert [i.tool.key for i in by_key.items] == [
            "alpha-tool",
            "beta-tool",
            "delta-tool",
            "gamma-tool",
        ]
        newest = await repository.list_tools(ToolQuery(sort="-created_at"))
        assert next(i.tool.key for i in newest.items) == "delta-tool"

    async def test_pagination_reports_the_true_total_even_beyond_the_end(
        self, repository: ToolRepository
    ) -> None:
        await self._seed_catalogue(repository)
        first = await repository.list_tools(ToolQuery(limit=3, offset=0))
        second = await repository.list_tools(ToolQuery(limit=3, offset=3))
        beyond = await repository.list_tools(ToolQuery(limit=3, offset=50))
        assert (len(first.items), len(second.items), len(beyond.items)) == (3, 1, 0)
        assert first.total == second.total == beyond.total == 4
        keys = [i.tool.key for i in (*first.items, *second.items)]
        assert keys == sorted(keys)
        assert len(set(keys)) == 4
