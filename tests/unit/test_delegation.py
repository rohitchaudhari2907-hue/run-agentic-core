"""The delegation boundary (M6 Phase 2): limits, retained interfaces, records and shared budget."""

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from support.delegation import Handlers, body, relay_supervisor, settings
from support.executions import make_record
from support.llm import PRICES, fail, ok, policy, runtime_config

from run_agentic.api.container import Container
from run_agentic.application.agent_registry import AgentConfigInput, RegisterAgentCommand
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.domain.agent_registry import AgentRef, AgentRole
from run_agentic.domain.agents import ParentLink
from run_agentic.domain.delegation import (
    DelegationOutcome,
    DelegationRecord,
    delegation_outcome,
)
from run_agentic.domain.errors import (
    AgentTimeoutError,
    DelegateNotPermittedError,
    DelegationLimitExceededError,
    InvalidStateTransitionError,
    LlmBudgetExceededError,
    PersistenceUnavailableError,
)
from run_agentic.domain.executions import (
    ExecutionOutcome,
    ExecutionQuery,
    ExecutionRecord,
    ExecutionRecordStatus,
)
from run_agentic.domain.llm import AttemptOutcome, ModelRef, RunBudget
from run_agentic.domain.orchestration import resolve_pointer
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory
from run_agentic.infrastructure.llm.fake import FakeLlmProvider, FakeStep
from run_agentic.main import create_app

S = ExecutionRecordStatus
Outcome = DelegationOutcome


class World:
    def __init__(self, handlers: Handlers, **app_arguments: Any) -> None:
        self.handlers = handlers
        overrides = app_arguments.pop("overrides", {})
        app = create_app(
            settings(**overrides), python_handlers=handlers.registry(), **app_arguments
        )
        self.container: Container = app.state.container
        history = self.container.persistence.history
        assert isinstance(history, InMemoryExecutionHistory)
        self.history = history

    async def publish(self, payload: dict[str, Any], *, checked: bool = True) -> UUID:
        config = payload["config"]
        command = RegisterAgentCommand(
            payload["key"],
            payload["runtime_type"],
            AgentRole(payload["role"]),
            AgentConfigInput(
                display_name=config["display_name"],
                description="",
                input_schema=config["input_schema"],
                output_schema=config["output_schema"],
                runtime_config=config["runtime_config"],
                timeout_seconds=config.get("execution", {}).get("timeout_seconds"),
                delegates=tuple(AgentRef(**pin) for pin in config.get("delegates", [])),
            ),
        )
        agent_id = (await self.container.registry.register(command)).agent.agent_id
        if checked:
            await self.container.registry.publish(agent_id, 1, expected_revision=1)
        else:  # stored data that publication would have refused
            await self.container.repository.publish_version(
                agent_id, 1, expected_revision=1, now=make_record().started_at
            )
        return agent_id

    def limit(self, **changes: Any) -> None:
        executor = self.container.executor
        executor._delegation_policy = replace(executor._delegation_policy, **changes)

    async def run(self, agent_id: UUID, data: Mapping[str, object] | None = None) -> Any:
        return await self.container.executor.execute(
            agent_id, None, data or {}, correlation_id="delegation-0001"
        )

    async def records(self) -> list[ExecutionRecord]:
        return list((await self.history.list(ExecutionQuery(limit=100))).items)

    async def root(self, agent_id: UUID) -> ExecutionRecord:
        (found,) = [r for r in await self.records() if r.agent_id == agent_id]
        return found

    async def delegations(self, agent_id: UUID) -> tuple[DelegationRecord, ...]:
        return await self.history.list_delegations((await self.root(agent_id)).execution_id)


@pytest.fixture
def world() -> World:
    return World(Handlers())


def calls(*targets: str, **arguments: Any) -> dict[str, Any]:
    return {"targets": list(targets), "arguments": arguments}


def leaf(key: str = "lookup", handler: str = "echo") -> dict[str, Any]:
    return body(key, "specialist", "python", handler=handler)


# --- nothing outlives its parent ----------------------------------------------------------------


async def test_a_retained_interface_cannot_start_a_child(world: World) -> None:
    await world.publish(leaf())
    boss = await world.publish(relay_supervisor("boss", ("lookup", 1)))
    await world.run(boss, calls("lookup"))
    kept = world.handlers.kept[0].agents
    assert kept is not None

    with pytest.raises(DelegateNotPermittedError):
        await kept.invoke("lookup", {})

    assert world.handlers.calls == [("lookup", 1)]
    assert len(await world.delegations(boss)) == 1
    assert len(await world.records()) == 2


async def test_a_retained_interface_is_dead_after_a_failed_parent_too(world: World) -> None:
    await world.publish(leaf())
    boss = await world.publish(relay_supervisor("boss", ("lookup", 1)))
    with pytest.raises(DelegateNotPermittedError):
        await world.run(boss, calls("nobody"))
    kept = world.handlers.kept[0].agents
    assert kept is not None
    with pytest.raises(DelegateNotPermittedError):
        await kept.invoke("lookup", {})
    assert world.handlers.calls == []


async def test_a_child_still_running_is_cancelled_with_its_parent(world: World) -> None:
    await world.publish(leaf("sleeper", "slow"))
    boss = await world.publish(relay_supervisor("boss", ("sleeper", 1), handler="detach"))

    await world.run(boss)

    statuses = {r.agent_key: r.status for r in await world.records()}
    assert statuses == {"boss": S.COMPLETED, "sleeper": S.CANCELLED}
    (made,) = await world.delegations(boss)
    assert made.outcome is Outcome.CANCELLED
    with pytest.raises(asyncio.CancelledError):
        await world.handlers.spawned[0]


# --- limits --------------------------------------------------------------------------------------


async def test_the_delegation_count_is_tree_wide(world: World) -> None:
    await world.publish(leaf())
    await world.publish(relay_supervisor("middle", ("lookup", 1)))
    top = await world.publish(relay_supervisor("top", ("middle", 1), ("lookup", 1)))
    world.limit(max_delegations=2)

    with pytest.raises(DelegationLimitExceededError):
        await world.run(
            top,
            {
                "targets": ["middle", "lookup"],
                "arguments": {"targets": ["lookup"], "arguments": {}},
            },
        )

    assert world.handlers.calls == [("lookup", 1)]  # middle's child; the third is refused
    refused = (await world.delegations(top))[1]
    assert (refused.outcome, refused.child_execution_id) == (Outcome.NOT_DISPATCHED, None)


async def test_the_depth_limit_applies_at_run_time(world: World) -> None:
    await world.publish(leaf())
    await world.publish(relay_supervisor("middle", ("lookup", 1)))
    top = await world.publish(relay_supervisor("top", ("middle", 1)))
    world.limit(max_depth=1)  # lowered after publication

    with pytest.raises(DelegationLimitExceededError) as info:
        await world.run(
            top, {"targets": ["middle"], "arguments": {"targets": ["lookup"], "arguments": {}}}
        )

    assert info.value.details[0].type == "depth"
    assert world.handlers.calls == []
    depths = sorted(r.parent.depth for r in await world.records() if r.parent)
    assert depths == [1]


async def test_a_key_already_on_the_stack_is_refused(world: World) -> None:
    """Publication forbids such a graph, so it is stored directly."""
    await world.publish(leaf())
    await world.publish(relay_supervisor("bee", ("ant", 1)), checked=False)
    top = await world.publish(relay_supervisor("ant", ("bee", 1)), checked=False)

    with pytest.raises(DelegationLimitExceededError) as info:
        await world.run(
            top, {"targets": ["bee"], "arguments": {"targets": ["ant"], "arguments": {}}}
        )

    assert info.value.details[0].type == "recursion"
    assert len(await world.records()) == 2


async def test_concurrent_delegations_are_bounded(world: World) -> None:
    await world.publish(leaf())
    boss = await world.publish(relay_supervisor("boss", ("lookup", 1), handler="tolerant"))
    world.limit(max_parallel=2)

    report = await world.run(boss, calls("lookup", "lookup", "lookup"))

    assert report.output["codes"] == ("ok", "ok", "DELEGATION_LIMIT_EXCEEDED")
    assert len(world.handlers.calls) == 2
    assert [d.outcome for d in report.delegations] == [
        Outcome.SUCCEEDED,
        Outcome.SUCCEEDED,
        Outcome.NOT_DISPATCHED,
    ]


async def test_no_child_starts_without_enough_time(world: World) -> None:
    await world.publish(leaf())
    boss = await world.publish(relay_supervisor("boss", ("lookup", 1)))
    world.limit(reserve_seconds=60.0)

    with pytest.raises(AgentTimeoutError):
        await world.run(boss, calls("lookup"))

    assert world.handlers.calls == []
    (made,) = await world.delegations(boss)
    assert (made.outcome, made.error_code) == (Outcome.NOT_DISPATCHED, "AGENT_TIMEOUT")


# --- records tell the truth ----------------------------------------------------------------------


async def test_a_child_has_exactly_one_start_write(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.publish(leaf())
    boss = await world.publish(relay_supervisor("boss", ("lookup", 1)))
    writes: list[str] = []
    for name in ("record_started", "create_child", "mark_delegation_started"):
        original = getattr(world.history, name)

        async def spy(*args: Any, _name: str = name, _original: Any = original) -> Any:
            writes.append(_name)
            return await _original(*args)

        monkeypatch.setattr(world.history, name, spy)

    await world.run(boss, calls("lookup"))

    assert writes == ["record_started", "create_child", "mark_delegation_started"]


async def test_the_delegate_is_not_invoked_if_its_start_cannot_be_recorded(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.publish(leaf())
    boss = await world.publish(relay_supervisor("boss", ("lookup", 1)))

    async def not_recorded(*args: Any) -> bool:
        return False

    monkeypatch.setattr(world.history, "mark_delegation_started", not_recorded)
    with pytest.raises(PersistenceUnavailableError):
        await world.run(boss, calls("lookup"))

    assert world.handlers.calls == []
    (made,) = await world.delegations(boss)
    assert (made.outcome, made.dispatched) == (Outcome.NOT_DISPATCHED, False)
    assert made.child_execution_id is not None  # the child record exists and says it failed
    child = await world.history.get(made.child_execution_id)
    assert child is not None
    assert (child.status, child.error_code) == (S.FAILED, "PERSISTENCE_UNAVAILABLE")


async def test_no_room_for_a_child_means_no_child() -> None:
    world = World(Handlers(), overrides={"memory_execution_history_limit": 1})
    await world.publish(leaf())
    boss = await world.publish(relay_supervisor("boss", ("lookup", 1)))

    with pytest.raises(PersistenceUnavailableError):
        await world.run(boss, calls("lookup"))

    assert world.handlers.calls == []
    (made,) = await world.delegations(boss)
    assert (made.child_execution_id, made.error_code) == (None, "EXECUTION_HISTORY_FULL")


async def test_a_refusal_loop_cannot_grow_history_without_bound(world: World) -> None:
    await world.publish(leaf())
    boss = await world.publish(relay_supervisor("boss", ("lookup", 1), handler="tolerant"))
    world.limit(max_delegations=1)

    report = await world.run(boss, calls(*(["nobody"] * 10)))

    assert len(report.delegations) == 4
    assert report.output["codes"].count("DELEGATION_LIMIT_EXCEEDED") == 6


# --- shared budget (offline fake provider) -------------------------------------------------------


def llm_leaf() -> dict[str, Any]:
    return body("writer", "specialist", "llm", runtime_config=runtime_config())


def llm_world(*steps: FakeStep, limit_micros: int) -> tuple[World, FakeLlmProvider]:
    provider = FakeLlmProvider(script=steps)
    gateway = LlmGateway({"fake": provider}, policy(), PRICES)
    world = World(Handlers(), llm_gateway=gateway)
    world.limit(max_run_cost_micros=limit_micros)
    return world, provider


ACTUAL = 100 * 1 + 10 * 2  # micro-USD of one reported answer


async def test_each_attempt_of_the_run_is_counted_once() -> None:
    world, provider = llm_world(
        fail(AttemptOutcome.RATE_LIMITED), ok(), ok(), limit_micros=1_000_000
    )
    await world.publish(llm_leaf())
    boss = await world.publish(relay_supervisor("boss", ("writer", 1)))

    await world.run(boss, calls("writer", "writer"))

    budget = world.handlers.kept[0].context.tree.budget  # type: ignore[union-attr]
    assert budget is not None
    attempts = {
        (str(r.execution_id), a.number): a
        for r in await world.records()
        for a in await world.history.get_attempts(r.execution_id)
    }
    assert provider.calls == 3 == len(attempts) == len(budget.entries)
    assert set(budget.entries) == set(attempts)
    for key, attempt in attempts.items():
        if attempt.estimated_cost_micros is None:  # unknown usage keeps the worst case
            assert budget.entries[key] > ACTUAL
        else:
            assert budget.entries[key] == attempt.estimated_cost_micros == ACTUAL
    assert (await world.root(boss)).model_run is None  # the parent made no model call


async def test_the_budget_is_shared_by_the_children() -> None:
    probe, _ = llm_world(ok(), limit_micros=1_000_000)
    await probe.publish(llm_leaf())
    boss = await probe.publish(relay_supervisor("boss", ("writer", 1)))
    reservations: list[int] = []
    original = RunBudget.for_execution

    def observed(self: RunBudget, execution_id: str) -> Any:
        share = original(self, execution_id)
        reserve = share.reserve

        def spy(number: int, micros: int) -> None:
            reservations.append(micros)
            reserve(number, micros)

        share.reserve = spy  # type: ignore[method-assign]
        return share

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RunBudget, "for_execution", observed)
        await probe.run(boss, calls("writer"))
    (worst,) = reservations

    # Room for two answers and one more worst case, but not a third.
    world, provider = llm_world(ok(), ok(), ok(), limit_micros=ACTUAL + worst)
    await world.publish(llm_leaf())
    boss = await world.publish(relay_supervisor("boss", ("writer", 1)))

    with pytest.raises(LlmBudgetExceededError):
        await world.run(boss, calls("writer", "writer", "writer"))

    assert provider.calls == 2
    third = (await world.delegations(boss))[2]
    assert (third.outcome, third.error_code) == (Outcome.FAILED, "LLM_BUDGET_EXCEEDED")
    assert third.child_execution_id is not None
    (attempt,) = await world.history.get_attempts(third.child_execution_id)
    assert (attempt.outcome, attempt.dispatched) == (AttemptOutcome.NOT_DISPATCHED, False)


async def test_a_standalone_run_has_no_run_budget() -> None:
    world, provider = llm_world(ok(), limit_micros=1)
    agent = await world.publish(llm_leaf())
    await world.run(agent)
    assert provider.calls == 1


def test_a_route_without_a_price_cannot_be_reserved() -> None:
    share = RunBudget(10).for_execution("x")
    assert not share.allows(None)
    assert share.allows(10)
    assert not share.allows(11)


def test_the_fake_model_is_priced_in_these_tests() -> None:
    assert PRICES.price(ModelRef("fake", "primary")) is not None


# --- outcomes, records and reconciliation --------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "started", "expected"),
    [
        (S.COMPLETED, True, Outcome.SUCCEEDED),
        (S.FAILED, False, Outcome.NOT_DISPATCHED),
        (S.CANCELLED, False, Outcome.NOT_DISPATCHED),
        (S.FAILED, True, Outcome.FAILED),
        (S.TIMED_OUT, True, Outcome.TIMED_OUT),
        (S.CANCELLED, True, Outcome.CANCELLED),
        (S.INTERRUPTED, True, Outcome.OUTCOME_UNKNOWN),
    ],
)
def test_delegation_outcomes(status: S, started: bool, expected: Outcome) -> None:
    assert delegation_outcome(status, started=started) is expected


def family() -> tuple[ExecutionRecord, ExecutionRecord, DelegationRecord]:
    parent = make_record()
    child_id = uuid4()
    child = replace(
        make_record(execution_id=child_id), parent=ParentLink(parent.execution_id, 1, 1)
    )
    delegation = DelegationRecord(
        parent_execution_id=parent.execution_id,
        sequence=1,
        depth=1,
        agent_key="lookup",
        version=1,
        created_at=parent.started_at,
        child_execution_id=child_id,
    )
    return parent, child, delegation


@pytest.mark.parametrize(
    ("started", "status", "code", "outcome"),
    [
        (False, S.FAILED, "DELEGATION_NOT_STARTED", Outcome.NOT_DISPATCHED),
        (True, S.INTERRUPTED, "EXECUTION_INTERRUPTED", Outcome.OUTCOME_UNKNOWN),
    ],
)
async def test_reconciliation_closes_a_stale_tree(
    started: bool, status: S, code: str, outcome: Outcome
) -> None:
    parent, child, delegation = family()
    history = InMemoryExecutionHistory(clock=lambda: parent.deadline_at + timedelta(hours=1))
    await history.record_started(parent)
    assert await history.create_child(child, delegation)
    if started:
        assert await history.mark_delegation_started(child.execution_id, parent.started_at)

    assert await history.reconcile_stale(timedelta(0)) == 2

    closed = await history.get(child.execution_id)
    assert closed is not None
    assert (closed.status, closed.error_code) == (status, code)
    (resolved,) = await history.list_delegations(parent.execution_id)
    assert resolved.outcome is outcome


async def test_no_child_or_refusal_is_recorded_on_a_finished_parent() -> None:
    parent, child, delegation = family()
    history = InMemoryExecutionHistory()
    await history.record_started(parent)
    done = ExecutionOutcome(status=S.COMPLETED, completed_at=parent.started_at)
    await history.record_finished(parent.execution_id, done)

    assert not await history.create_child(child, delegation)
    assert await history.get(child.execution_id) is None
    refusal = replace(delegation, child_execution_id=None).refused("X", parent.started_at)
    assert not await history.record_refusal(refusal)
    assert await history.list_delegations(parent.execution_id) == ()
    assert not await history.mark_delegation_started(child.execution_id, parent.started_at)


def test_a_delegation_resolves_once() -> None:
    parent, _, delegation = family()
    started = delegation.started(parent.started_at)
    done = started.resolved(Outcome.SUCCEEDED, None, parent.started_at)
    with pytest.raises(InvalidStateTransitionError):
        done.resolved(Outcome.FAILED, "X", parent.started_at)
    with pytest.raises(InvalidStateTransitionError):
        done.started(parent.started_at)
    with pytest.raises(InvalidStateTransitionError):
        delegation.refused("X", parent.started_at)


@pytest.mark.parametrize(
    ("pointer", "expected"),
    [
        ("/input/a", (True, 1)),
        ("/input/list/1", (True, "two")),
        ("/input/a~1b", (True, "slash")),
        ("/input/c~0d", (True, "tilde")),
        ("/input/none", (True, None)),
        ("/input/absent", (False, None)),
        ("/input/list/2", (False, None)),
        ("/input/list/01", (False, None)),
        ("/input/a/deeper", (False, None)),
    ],
)
def test_pointers(pointer: str, expected: tuple[bool, object]) -> None:
    document = {
        "input": {"a": 1, "list": ("one", "two"), "a/b": "slash", "c~d": "tilde", "none": None}
    }
    assert resolve_pointer(document, pointer) == expected
