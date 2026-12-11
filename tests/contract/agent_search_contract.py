"""Additive AgentRepository contract: search, sorting, filters, displayed version and totals.

Runs against every adapter. The expected values come from the domain reference implementation
(``summarize`` + ``query_summaries``, i.e. Python ``casefold`` semantics) and from hard-coded
cases, so an adapter cannot "agree with itself" while differing from the in-memory behaviour.
"""

from dataclasses import replace
from datetime import timedelta
from itertools import product
from uuid import uuid4

import pytest
from support.builders import NOW, make_agent, make_config, make_version

from run_agentic.application.ports import AgentRepository
from run_agentic.domain.agent_registry import (
    SORT_FIELDS,
    AgentLifecycleStatus,
    AgentQuery,
    AgentRole,
    AgentSummary,
    fold_for_search,
    query_summaries,
    summarize,
)
from run_agentic.domain.errors import AgentNotExecutableError, AgentNotFoundError

S = AgentLifecycleStatus
LATER = NOW + timedelta(hours=1)


async def add(repo: AgentRepository, key: str, name: str, description: str = "d", **agent: object):
    created = make_agent(key, last_version_number=1, **agent)
    version = replace(make_version(created, 1), config=make_config(name, description=description))
    await repo.add_agent(created, version)
    return created, version


async def reference(repo: AgentRepository, query: AgentQuery, ids: list) -> tuple[list, int]:
    """Expected result computed by the domain reference from consistent snapshots."""
    summaries: list[AgentSummary] = []
    for agent_id in ids:
        snapshot = await repo.get_snapshot(agent_id)
        assert snapshot is not None
        summaries.append(summarize(snapshot))
    page = query_summaries(summaries, query)
    return [s.agent.agent_id for s in page.items], page.total


async def assert_matches_reference(repo: AgentRepository, query: AgentQuery, ids: list) -> None:
    expected_ids, expected_total = await reference(repo, query, ids)
    page = await repo.list_agents(query)
    assert [s.agent.agent_id for s in page.items] == expected_ids
    assert page.total == expected_total
    assert (page.limit, page.offset) == (query.limit, query.offset)


class AgentSearchContract:
    @pytest.fixture
    def repository(self) -> AgentRepository:
        raise NotImplementedError

    # --- casefold semantics ---------------------------------------------------------------

    async def test_strasse_matches_in_both_directions(self, repository: AgentRepository) -> None:
        agent, _ = await add(repository, "sharp-s", "Straße")
        other, _ = await add(repository, "plain", "Strasse nearby")
        for text, expected in (
            ("STRASSE", {agent.agent_id, other.agent_id}),
            ("strasse", {agent.agent_id, other.agent_id}),
            ("Straße", {agent.agent_id, other.agent_id}),
            ("STRAßE", {agent.agent_id, other.agent_id}),
            ("ße", {agent.agent_id}),  # casefolds to "sse": only the folded name contains it
        ):
            page = await repository.list_agents(AgentQuery(text=text))
            found = {s.agent.agent_id for s in page.items}
            reference_ids, _ = await reference(
                repository, AgentQuery(text=text), [agent.agent_id, other.agent_id]
            )
            assert found == set(reference_ids), text
            assert found >= {agent.agent_id} or text == "ße"
            if text != "ße":
                assert found == expected, text

    async def test_curated_unicode_agrees_with_python_casefold(
        self, repository: AgentRepository
    ) -> None:
        names = ["Straße", "ΟΔΥΣΣΕΥΣ", "Οδυσσευς", "İstanbul", "Ǆemo ǅ", "Ångström", "ﬁne", "café"]
        ids = [
            (await add(repository, f"unicode-{i}", name))[0].agent_id
            for i, name in enumerate(names)
        ]
        queries = set()
        for name in names:
            queries.update({name, name.upper(), name.lower(), name.casefold(), name.swapcase()})
        queries.update({"ss", "sigma", "i̇", "ǆ", "fi", "ÅNG", "CAFÉ", "ς", "σ", "Σ"})
        for text in sorted(queries):
            await assert_matches_reference(repository, AgentQuery(text=text, limit=100), ids)

    async def test_percent_and_underscore_are_literal(self, repository: AgentRepository) -> None:
        percent, _ = await add(repository, "pct", "100% genuine")
        under, _ = await add(repository, "under", "a_b value")
        plain, _ = await add(repository, "plain", "axb value")
        ids = [percent.agent_id, under.agent_id, plain.agent_id]
        for text, expected in (("%", {percent.agent_id}), ("a_b", {under.agent_id}),
                               ("_", {under.agent_id}), ("100%", {percent.agent_id}),
                               ("a%b", set()), ("\\", set())):  # fmt: skip
            page = await repository.list_agents(AgentQuery(text=text))
            assert {s.agent.agent_id for s in page.items} == expected, text
            await assert_matches_reference(repository, AgentQuery(text=text), ids)

    async def test_search_covers_key_name_and_description(
        self, repository: AgentRepository
    ) -> None:
        by_key, _ = await add(repository, "billing-helper", "One", "x")
        by_name, _ = await add(repository, "other-one", "Invoice Robot", "x")
        by_description, _ = await add(repository, "other-two", "Two", "Handles REFUNDS daily")
        for text, expected in (
            ("billing", by_key),
            ("invoice", by_name),
            ("refunds", by_description),
        ):
            page = await repository.list_agents(AgentQuery(text=text))
            assert [s.agent.agent_id for s in page.items] == [expected.agent_id]

    async def test_empty_and_unmatched_text(self, repository: AgentRepository) -> None:
        agent, _ = await add(repository, "only-one", "Only")
        assert (await repository.list_agents(AgentQuery(text=""))).total == 1  # empty = no filter
        page = await repository.list_agents(AgentQuery(text="zzz"))
        assert (page.items, page.total) == ((), 0)
        assert (await repository.list_agents(AgentQuery(text="a\x00b"))).total == 0
        assert (await repository.list_agents(AgentQuery(key="a\x00b"))).total == 0
        assert agent.agent_id

    # --- edits, publication and the displayed version ------------------------------------

    async def test_an_edited_draft_is_searchable_by_its_new_text_only(
        self, repository: AgentRepository
    ) -> None:
        agent, v1 = await add(repository, "edited", "Alpha Original", "first words")
        await repository.update_draft(
            agent.agent_id, 1, make_config("Omega STRASSE", description="Zweiter Text"),
            expected_revision=v1.revision, now=LATER,
        )  # fmt: skip
        for text, hits in (("alpha", 0), ("first", 0), ("omega", 1), ("straße", 1), ("zweiter", 1)):
            assert (await repository.list_agents(AgentQuery(text=text))).total == hits, text
        await assert_matches_reference(repository, AgentQuery(text="omega"), [agent.agent_id])

    async def test_displayed_version_follows_published_then_latest(
        self, repository: AgentRepository
    ) -> None:
        agent, v1 = await add(repository, "shown", "Name One", "desc one")
        ids = [agent.agent_id]

        async def check() -> AgentSummary:
            for text in ("name", "one", "two", "three", "draft", "desc"):
                await assert_matches_reference(repository, AgentQuery(text=text), ids)
            await assert_matches_reference(repository, AgentQuery(), ids)
            item = (await repository.list_agents(AgentQuery())).items[0]
            return item

        item = await check()  # only a draft: latest version is displayed
        assert (item.display_name, item.status, item.default_version) == ("Name One", S.DRAFT, None)

        await repository.publish_version(
            agent.agent_id, 1, expected_revision=v1.revision, now=LATER
        )
        item = await check()
        assert (item.status, item.default_version, item.latest_version) == (S.PUBLISHED, 1, 1)

        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        draft = await repository.create_draft(
            agent.agent_id, make_config("Name Two", description="desc two"),
            version_id=uuid4(), expected_agent_revision=snapshot.agent.revision, now=LATER,
        )  # fmt: skip
        item = await check()  # the published v1 is still displayed; v2 is only a draft
        assert (item.display_name, item.latest_version, item.default_version) == ("Name One", 2, 1)
        assert (await repository.list_agents(AgentQuery(text="two"))).total == 0

        await repository.publish_version(
            agent.agent_id, 2, expected_revision=draft.revision, now=LATER
        )
        item = await check()
        assert (item.display_name, item.default_version) == ("Name Two", 2)

        await repository.archive_version(agent.agent_id, 2, expected_revision=2, now=LATER)
        item = await check()  # fallback to the next-highest published version
        assert (item.display_name, item.default_version, item.latest_version) == ("Name One", 1, 2)

        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        await repository.archive_agent(
            agent.agent_id, expected_agent_revision=snapshot.agent.revision, now=LATER
        )
        item = await check()  # archived agent: latest version text, no default version
        assert (item.status, item.default_version) == (S.ARCHIVED, None)

    # --- filters, sorting, paging ----------------------------------------------------------

    async def _population(self, repository: AgentRepository) -> list:
        ids = []
        specs = [
            ("alpha", "mock", AgentRole.STANDALONE, 0),
            ("bravo", "mock", AgentRole.SUPERVISOR, 0),  # same timestamps as alpha: tie-break
            ("charlie", "python", AgentRole.STANDALONE, 1),
            ("delta", "python", AgentRole.SPECIALIST, 1),
            ("echo", "mock", AgentRole.STANDALONE, 2),
            ("foxtrot", "python", AgentRole.SUPERVISOR, 2),
            ("golf", "mock", AgentRole.SPECIALIST, 3),
        ]
        for key, runtime, role, minutes in specs:
            at = NOW + timedelta(minutes=minutes)
            agent, version = await add(
                repository, key, f"Agent {key.title()}", f"about {key}",
                runtime_type=runtime, role=role, created_at=at, updated_at=at,
            )  # fmt: skip
            ids.append(agent.agent_id)
        for number, agent_id in enumerate(ids):
            if number % 2 == 0:
                await repository.publish_version(agent_id, 1, expected_revision=1, now=LATER)
        snapshot = await repository.get_snapshot(ids[2])
        assert snapshot is not None
        await repository.archive_agent(
            ids[2],
            expected_agent_revision=snapshot.agent.revision,
            now=LATER + timedelta(minutes=5),
        )
        return ids

    async def test_every_sort_with_pagination_matches_the_reference(
        self, repository: AgentRepository
    ) -> None:
        ids = await self._population(repository)
        for sort, (limit, offset) in product(
            SORT_FIELDS, ((100, 0), (3, 0), (3, 3), (3, 6), (2, 5))
        ):
            await assert_matches_reference(
                repository, AgentQuery(sort=sort, limit=limit, offset=offset), ids
            )

    async def test_filters_and_combinations_match_the_reference(
        self, repository: AgentRepository
    ) -> None:
        ids = await self._population(repository)
        queries = [
            AgentQuery(status=S.PUBLISHED), AgentQuery(status=S.DRAFT), AgentQuery(status=S.ARCHIVED),
            AgentQuery(runtime_type="python"), AgentQuery(role=AgentRole.SUPERVISOR),
            AgentQuery(key="echo"), AgentQuery(key="missing"),
            AgentQuery(status=S.PUBLISHED, runtime_type="mock", sort="-created_at"),
            AgentQuery(role=AgentRole.STANDALONE, text="agent", sort="-key", limit=2),
            AgentQuery(status=S.DRAFT, runtime_type="python", role=AgentRole.SPECIALIST),
            AgentQuery(text="about", status=S.PUBLISHED, sort="updated_at", limit=2, offset=1),
        ]  # fmt: skip
        for query in queries:
            await assert_matches_reference(repository, query, ids)

    async def test_offset_past_the_last_page_still_reports_the_true_total(
        self, repository: AgentRepository
    ) -> None:
        ids = await self._population(repository)
        page = await repository.list_agents(AgentQuery(limit=5, offset=500))
        assert page.items == ()
        assert page.total == len(ids)
        filtered = await repository.list_agents(AgentQuery(status=S.PUBLISHED, limit=1, offset=99))
        assert filtered.items == ()
        assert filtered.total == 3  # four were published, one of them was then archived
        empty_match = await repository.list_agents(AgentQuery(text="nothing", offset=3))
        assert (empty_match.items, empty_match.total) == ((), 0)

    async def test_an_empty_registry_lists_nothing(self, repository: AgentRepository) -> None:
        page = await repository.list_agents(AgentQuery())
        assert (page.items, page.total, page.limit, page.offset) == ((), 0, 20, 0)

    async def test_pages_partition_the_result_without_overlap(
        self, repository: AgentRepository
    ) -> None:
        ids = await self._population(repository)
        seen = []
        for offset in range(0, 10, 3):
            page = await repository.list_agents(
                AgentQuery(limit=3, offset=offset, sort="-updated_at")
            )
            seen.extend(s.agent.agent_id for s in page.items)
        assert sorted(seen, key=str) == sorted(ids, key=str)
        assert len(set(seen)) == len(ids)

    # --- executable-version resolution -------------------------------------------------------

    async def test_resolution_follows_the_m2_rules_after_each_archival(
        self, repository: AgentRepository
    ) -> None:
        agent, v1 = await add(repository, "resolve-me", "R")
        await repository.publish_version(
            agent.agent_id, 1, expected_revision=v1.revision, now=LATER
        )
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        draft = await repository.create_draft(
            agent.agent_id, make_config("R2"), version_id=uuid4(),
            expected_agent_revision=snapshot.agent.revision, now=LATER,
        )  # fmt: skip
        await repository.publish_version(
            agent.agent_id, 2, expected_revision=draft.revision, now=LATER
        )
        resolved = await repository.resolve_executable(agent.agent_id, None)
        assert resolved.version.number == 2
        await repository.archive_version(agent.agent_id, 2, expected_revision=2, now=LATER)
        assert (await repository.resolve_executable(agent.agent_id, None)).version.number == 1
        snapshot = await repository.get_snapshot(agent.agent_id)
        assert snapshot is not None
        await repository.archive_agent(
            agent.agent_id, expected_agent_revision=snapshot.agent.revision, now=LATER
        )
        with pytest.raises(AgentNotExecutableError):
            await repository.resolve_executable(agent.agent_id, None)
        assert resolved.version.number == 2  # an earlier resolution is a stable immutable snapshot
        with pytest.raises(AgentNotFoundError):
            await repository.resolve_executable(uuid4(), None)
        assert fold_for_search("Straße") == "strasse"
