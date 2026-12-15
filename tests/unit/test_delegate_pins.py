"""Publication-time checks of delegate pins, including the graph below them."""

from uuid import uuid4

from support.builders import NOW, make_agent, make_config

from run_agentic.application.delegate_pins import DelegatePinService
from run_agentic.domain.agent_registry import (
    AgentLifecycleStatus,
    AgentRef,
    AgentRole,
    AgentVersion,
)
from run_agentic.infrastructure.in_memory_agent_repository import InMemoryAgentRepository

S = AgentLifecycleStatus


class Registry:
    """Stores agents directly, so graphs the service would refuse can also be built."""

    def __init__(self) -> None:
        self.repository = InMemoryAgentRepository()

    async def add(
        self,
        key: str,
        *pins: str,
        role: AgentRole | None = None,
        status: S = S.PUBLISHED,
    ) -> None:
        delegates = tuple(AgentRef(pin, 1) for pin in pins)
        agent = make_agent(
            key,
            last_version_number=1,
            role=role or (AgentRole.SUPERVISOR if pins else AgentRole.SPECIALIST),
        )
        version = AgentVersion(
            version_id=uuid4(),
            agent_id=agent.agent_id,
            number=1,
            status=S.DRAFT,
            config=make_config(delegates=delegates),
            created_at=NOW,
            updated_at=NOW,
        )
        await self.repository.add_agent(agent, version)
        if status is not S.DRAFT:
            await self.repository.publish_version(agent.agent_id, 1, expected_revision=1, now=NOW)
        if status is S.ARCHIVED:
            await self.repository.archive_version(agent.agent_id, 1, expected_revision=2, now=NOW)

    async def issues(
        self, *pins: tuple[str, int], publisher: str = "root", max_depth: int = 3
    ) -> list[tuple[tuple[str | int, ...], str]]:
        service = DelegatePinService(self.repository, max_depth=max_depth)
        found = await service.new_pin_issues(publisher, [AgentRef(*pin) for pin in pins])
        return [(issue.loc, issue.type) for issue in found]


async def test_published_specialists_and_supervisors_are_eligible() -> None:
    registry = Registry()
    await registry.add("leaf")
    await registry.add("middle", "leaf")
    assert await registry.issues(("leaf", 1), ("middle", 1)) == []


async def test_every_ineligible_pin_is_reported_at_its_position() -> None:
    registry = Registry()
    await registry.add("draft", status=S.DRAFT)
    await registry.add("archived", status=S.ARCHIVED)
    await registry.add("standalone", role=AgentRole.STANDALONE)
    await registry.add("leaf")
    assert await registry.issues(
        ("unknown", 1),
        ("leaf", 2),
        ("draft", 1),
        ("archived", 1),
        ("standalone", 1),
        ("root", 1),
    ) == [
        (("delegates", 0, "key"), "not_found"),
        (("delegates", 1, "version"), "not_found"),
        (("delegates", 2, "version"), "not_published"),
        (("delegates", 3, "version"), "archived"),
        (("delegates", 4, "key"), "wrong_role"),
        (("delegates", 5, "key"), "self_reference"),
    ]


async def test_the_publisher_may_not_appear_anywhere_below() -> None:
    registry = Registry()
    await registry.add("leaf")
    await registry.add("root", "leaf")  # an earlier version of the publisher
    await registry.add("middle", "root")
    await registry.add("top", "middle")
    assert await registry.issues(("middle", 1)) == [(("delegates", 0, "key"), "self_reference")]
    assert await registry.issues(("top", 1), max_depth=10) == [
        (("delegates", 0, "key"), "self_reference")
    ]


async def test_the_depth_limit_counts_delegation_levels() -> None:
    registry = Registry()
    await registry.add("leaf")
    await registry.add("one", "leaf")
    await registry.add("two", "one")
    await registry.add("three", "two")
    assert await registry.issues(("two", 1)) == []  # root -> two -> one -> leaf: 3 levels
    assert await registry.issues(("three", 1)) == [(("delegates", 0, "key"), "depth_exceeded")]
    assert await registry.issues(("leaf", 1), max_depth=1) == []
    assert await registry.issues(("one", 1), max_depth=1) == [
        (("delegates", 0, "key"), "depth_exceeded")
    ]


async def test_a_shared_delegate_is_counted_by_its_longest_path() -> None:
    registry = Registry()
    await registry.add("leaf")
    await registry.add("one", "leaf")
    await registry.add("two", "leaf", "one")
    assert await registry.issues(("leaf", 1), ("one", 1), ("two", 1)) == []
    assert await registry.issues(("two", 1), max_depth=2) == [
        (("delegates", 0, "key"), "depth_exceeded")
    ]


async def test_corrupt_stored_cycles_and_gaps_do_not_loop() -> None:
    registry = Registry()
    await registry.add("ping", "pong")  # impossible through publication
    await registry.add("pong", "ping")
    await registry.add("dangling", "missing")
    assert await registry.issues(("ping", 1)) == [(("delegates", 0, "key"), "self_reference")]
    assert await registry.issues(("dangling", 1)) == []
