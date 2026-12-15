"""Conditional steps, parallel groups, handoff and tree-wide limits (M6 Phase 3; offline).

Concurrency is controlled with events, never with sleeping: a ``gated`` handler counts the
delegates running at the same time and finishes only when the test opens its gate.
"""

import asyncio
import time
from typing import Any

import pytest
from support.delegation import Handlers, World, body
from support.llm import PRICES, ok, policy, runtime_config

from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.domain.delegation import DelegationOutcome as Outcome
from run_agentic.domain.errors import (
    AgentOutputInvalidError,
    AgentTimeoutError,
    DelegationLimitExceededError,
    InvalidAgentConfigurationError,
    LlmBudgetExceededError,
    RunAgenticError,
)
from run_agentic.domain.executions import ExecutionRecordStatus as S
from run_agentic.domain.llm import AttemptOutcome, RunBudget
from run_agentic.infrastructure.llm.fake import FakeLlmProvider

ECHO = "/steps/{}/output/echo"


def leaf(key: str, handler: str = "gated", **kwargs: Any) -> dict[str, Any]:
    return body(key, "specialist", "python", handler=handler, **kwargs)


def supervisor(
    key: str, items: list[dict[str, Any]], output: dict[str, Any] | None, *pins: str, **extra: Any
) -> dict[str, Any]:
    config: dict[str, Any] = {"steps": items}
    if output is not None:
        config["output"] = output
    config.update(extra.pop("workflow", {}))
    return body(
        key,
        "supervisor",
        "workflow",
        pins=tuple((pin, 1) for pin in pins),
        runtime_config=config,
        **extra,
    )


def step(step_id: str, delegate: str | None = None, **inputs: str) -> dict[str, Any]:
    return {"id": step_id, "delegate": delegate or step_id, "input": inputs}


def group(*steps: dict[str, Any]) -> dict[str, Any]:
    return {"parallel": list(steps)}


async def until(event: asyncio.Event) -> None:
    async with asyncio.timeout(5):
        await event.wait()


def keys(letters: str) -> list[str]:
    """Agent keys need two characters: ``"ab"`` stands for ``["aa", "bb"]``."""
    return [letter * 2 for letter in letters]


async def settle() -> None:
    """Let every task that can run do so; used only to show that something did NOT start."""
    for _ in range(20):
        await asyncio.sleep(0)


async def statuses(world: World) -> dict[str, S]:
    return {r.agent_key: r.status for r in await world.records()}


# --- conditional routing (offline fake router) ---------------------------------------------------

ROUTE = {
    "type": "object",
    "properties": {
        "echo": {
            "type": "object",
            "properties": {"route": {"enum": ["alpha", "beta"]}},
            "required": ["route"],
        }
    },
    "required": ["echo"],
}


async def routed_world() -> tuple[World, Any]:
    world = World(Handlers())
    await world.publish(body("router", input_schema={"type": "object"}, output_schema=ROUTE))
    await world.publish(leaf("alpha", "echo"))
    await world.publish(leaf("beta", "echo"))
    chosen = "/steps/route/output/echo/route"
    boss = await world.publish(
        supervisor(
            "boss",
            [
                step("route", "router", route="/input/route"),
                step("alpha", payload="/input/payload") | {"when": {"equals": [chosen, "alpha"]}},
                step("beta", payload="/input/payload") | {"when": {"equals": [chosen, "beta"]}},
            ],
            {"answer": {"first_of": [ECHO.format("alpha"), ECHO.format("beta")]}},
            "router",
            "alpha",
            "beta",
        )
    )
    return world, boss


@pytest.mark.parametrize("choice", ["alpha", "beta"])
async def test_the_router_chooses_exactly_one_branch(choice: str) -> None:
    world, boss = await routed_world()

    report = await world.run(boss, {"route": choice, "payload": "p"})

    assert report.output == {"answer": {"payload": "p"}}
    other = "beta" if choice == "alpha" else "alpha"
    assert await statuses(world) == {
        "boss": S.COMPLETED,
        "router": S.COMPLETED,
        choice: S.COMPLETED,
    }
    assert world.handlers.calls == [(choice, 1)]
    assert [(d.step, d.agent_key, d.outcome) for d in await world.delegations(boss)] == [
        ("route", "router", Outcome.SUCCEEDED),
        (choice, choice, Outcome.SUCCEEDED),
    ]
    assert other not in await statuses(world)


async def test_an_invalid_route_stops_after_the_router() -> None:
    world, boss = await routed_world()

    with pytest.raises(AgentOutputInvalidError):
        await world.run(boss, {"route": "gamma", "payload": "p"})

    assert await statuses(world) == {"boss": S.FAILED, "router": S.FAILED}  # the router DID run
    assert world.handlers.calls == []  # no downstream specialist was dispatched
    (made,) = await world.delegations(boss)
    assert (made.agent_key, made.outcome, made.dispatched) == (
        "router",
        Outcome.FAILED,
        True,
    )
    assert made.error_code == "AGENT_OUTPUT_INVALID"


async def test_a_skipped_step_creates_no_delegation_and_no_output() -> None:
    world = World(Handlers())
    await world.publish(leaf("alpha", "echo"))
    boss = await world.publish(
        supervisor(
            "boss",
            [step("alpha", n="/input/n") | {"when": {"exists": "/input/go"}}],
            {"answer": {"first_of": [ECHO.format("alpha"), "/input/fallback"]}},
            "alpha",
        )
    )
    report = await world.run(boss, {"n": "1", "fallback": "none"})
    assert report.output == {"answer": "none"}
    assert await world.delegations(boss) == ()
    assert world.handlers.calls == []


async def test_a_missing_output_source_fails_the_supervisor() -> None:
    world = World(Handlers())
    await world.publish(leaf("alpha", "echo"))
    boss = await world.publish(
        supervisor(
            "boss",
            [step("alpha", n="/input/n") | {"when": {"exists": "/input/go"}}],
            {"answer": {"first_of": [ECHO.format("alpha")]}},
            "alpha",
        )
    )
    with pytest.raises(AgentOutputInvalidError):
        await world.run(boss, {"n": "1"})


# --- parallel groups ----------------------------------------------------------------------------


async def parallel_world(*keys: str, **overrides: Any) -> tuple[World, Any]:
    world = World(Handlers(), overrides=overrides)
    for key in keys:
        await world.publish(leaf(key))
    boss = await world.publish(
        supervisor(
            "boss",
            [group(*(step(key, n="/input/n") for key in keys))],
            {key: ECHO.format(key) for key in keys},
            *keys,
        )
    )
    return world, boss


@pytest.mark.parametrize("finishing", [("aa", "bb", "cc"), ("cc", "bb", "aa"), ("bb", "cc", "aa")])
async def test_outputs_do_not_depend_on_the_finishing_order(finishing: tuple[str, ...]) -> None:
    world, boss = await parallel_world("aa", "bb", "cc")
    run = asyncio.create_task(world.run(boss, {"n": "1"}))
    for key in keys("abc"):
        await until(world.handlers.entry(key))
    assert world.handlers.active == 3
    for key in finishing:
        world.handlers.gate(key).set()
        await settle()

    report = await run

    assert list(report.output) == ["aa", "bb", "cc"]  # declaration order, whatever finished first
    assert report.output == {key: {"n": "1"} for key in keys("abc")}
    assert [d.step for d in await world.delegations(boss)] == ["aa", "bb", "cc"]


async def test_the_parallel_cap_is_never_exceeded() -> None:
    world, boss = await parallel_world(
        "aa", "bb", "cc", "dd", orchestration_max_parallel_branches=2
    )
    run = asyncio.create_task(world.run(boss, {"n": "1"}))
    await until(world.handlers.entry("aa"))
    await until(world.handlers.entry("bb"))
    await settle()
    assert world.handlers.active == 2
    assert not world.handlers.entry("cc").is_set()  # waits for a free place, is not refused

    world.handlers.gate("aa").set()
    await until(world.handlers.entry("cc"))
    world.handlers.gate("bb").set()
    await until(world.handlers.entry("dd"))
    for key in keys("cd"):
        world.handlers.gate(key).set()
    await run

    assert world.handlers.peak == 2
    assert len(await world.delegations(boss)) == 4


async def test_a_supervisor_can_lower_the_cap_but_not_raise_it() -> None:
    for wanted, operator, expected in [(1, 4, 1), (8, 2, 2)]:
        world = World(Handlers(), overrides={"orchestration_max_parallel_branches": operator})
        for key in ("aa", "bb", "cc"):
            await world.publish(leaf(key))
        boss = await world.publish(
            supervisor(
                "boss",
                [group(*(step(key, n="/input/n") for key in keys("abc")))],
                {},
                "aa",
                "bb",
                "cc",
                workflow={"limits": {"max_parallel": wanted}},
            )
        )
        run = asyncio.create_task(world.run(boss, {"n": "1"}))
        for key in keys("abc"):
            await until(world.handlers.entry(key))
            await settle()
            world.handlers.gate(key).set()
        await run
        assert world.handlers.peak == expected


async def test_a_supervisor_can_lower_the_delegation_count() -> None:
    world = World(Handlers())
    await world.publish(leaf("aa", "echo"))
    boss = await world.publish(
        supervisor(
            "boss",
            [step("one", "aa", n="/input/n"), step("two", "aa", n="/input/n")],
            {},
            "aa",
            workflow={"limits": {"max_delegations": 1}},
        )
    )
    with pytest.raises(DelegationLimitExceededError):
        await world.run(boss, {"n": "1"})
    assert world.handlers.calls == [("aa", 1)]  # the second was refused before any child existed
    second = (await world.delegations(boss))[1]
    assert (second.child_execution_id, second.outcome) == (None, Outcome.NOT_DISPATCHED)


async def nested_world(cap: int) -> tuple[World, Any]:
    world = World(Handlers(), overrides={"orchestration_max_parallel_branches": cap})
    for key in keys("abcd"):
        await world.publish(leaf(key))
    for name, pair in (("left", keys("ab")), ("right", keys("cd"))):
        await world.publish(
            supervisor(name, [group(*(step(key, n="/input/n") for key in pair))], {}, *pair)
        )
    boss = await world.publish(
        supervisor(
            "boss",
            [group(step("left", n="/input/n"), step("right", n="/input/n"))],
            {},
            "left",
            "right",
        )
    )
    return world, boss


async def test_a_nested_supervisor_makes_progress_at_a_cap_of_one() -> None:
    world, boss = await nested_world(1)
    run = asyncio.create_task(world.run(boss, {"n": "1"}))
    for _ in range(4):  # strictly one leaf at a time
        async with asyncio.timeout(5):
            key = await world.handlers.arrivals.get()
        await settle()
        assert world.handlers.active == 1
        assert world.handlers.arrivals.empty()
        world.handlers.gate(key).set()
    await run

    assert world.handlers.peak == 1
    assert (await statuses(world))["boss"] is S.COMPLETED
    assert len(await world.records()) == 7  # boss, two supervisors, four leaves


async def test_the_cap_covers_the_whole_tree_not_each_supervisor() -> None:
    world, boss = await nested_world(2)  # four leaves could run: two per nested supervisor
    run = asyncio.create_task(world.run(boss, {"n": "1"}))
    for _ in range(2):
        async with asyncio.timeout(5):
            await world.handlers.arrivals.get()
    await settle()
    assert world.handlers.active == 2
    assert world.handlers.arrivals.empty()  # the other two wait for a place

    for key in keys("abcd"):
        world.handlers.gate(key).set()
    await run

    assert world.handlers.peak == 2


# --- failure, timeouts and cancellation of a group -----------------------------------------------


async def test_no_new_branch_starts_after_a_failure_but_started_ones_settle() -> None:
    world = World(Handlers(), overrides={"orchestration_max_parallel_branches": 2})
    await world.publish(leaf("aa"))
    await world.publish(leaf("bb", "boom"))
    await world.publish(leaf("cc", "echo"))
    await world.publish(leaf("dd", "echo"))
    boss = await world.publish(
        supervisor(
            "boss",
            [group(*(step(key, n="/input/n") for key in keys("abcd")))],
            {},
            *keys("abcd"),
        )
    )
    run = asyncio.create_task(world.run(boss, {"n": "1"}))
    await until(world.handlers.entry("aa"))
    await settle()  # b has failed by now; a is still running
    assert not run.done()
    world.handlers.gate("aa").set()

    with pytest.raises(RunAgenticError) as failure:
        await run

    assert failure.value.code == "AGENT_EXECUTION_FAILED"
    assert world.handlers.calls == [("aa", 1), ("bb", 1)]  # c and d were never started
    assert await statuses(world) == {"boss": S.FAILED, "aa": S.COMPLETED, "bb": S.FAILED}
    assert [(d.step, d.outcome) for d in await world.delegations(boss)] == [
        ("aa", Outcome.SUCCEEDED),
        ("bb", Outcome.FAILED),
    ]


async def test_the_group_fails_with_the_first_failure_in_declaration_order() -> None:
    world = World(Handlers(), overrides={"orchestration_max_parallel_branches": 2})
    strict = {"type": "object", "required": ["missing"]}
    await world.publish(leaf("aa", output_schema=strict))  # fails later: invalid output
    await world.publish(leaf("bb", "boom"))  # fails first: the handler fails
    boss = await world.publish(
        supervisor(
            "boss", [group(step("aa", n="/input/n"), step("bb", n="/input/n"))], {}, "aa", "bb"
        )
    )
    run = asyncio.create_task(world.run(boss, {"n": "1"}))
    await until(world.handlers.entry("aa"))
    await settle()
    world.handlers.gate("aa").set()
    with pytest.raises(AgentOutputInvalidError):
        await run
    assert (await statuses(world))["boss"] is S.FAILED


async def test_a_childs_own_shorter_timeout_ends_the_group_early() -> None:
    world = World(Handlers())
    await world.publish(leaf("quick", "slow", timeout=0.3))
    await world.publish(leaf("other"))
    boss = await world.publish(
        supervisor(
            "boss",
            [group(step("quick", n="/input/n"), step("other", n="/input/n"))],
            {},
            "quick",
            "other",
            timeout=5.0,
        )
    )
    started = time.monotonic()
    with pytest.raises(AgentTimeoutError):
        await world.run(boss, {"n": "1"})
    # The sibling cannot finish by itself: it is bounded by the shared deadline, not forever.
    assert time.monotonic() - started < 5.0
    found = await statuses(world)
    assert found["quick"] is S.TIMED_OUT
    assert found["other"] is S.TIMED_OUT  # cut at the shared deadline (slice), not left running
    assert found["boss"] is S.TIMED_OUT
    outcomes = {d.step: d.outcome for d in await world.delegations(boss)}
    assert outcomes == {"quick": Outcome.TIMED_OUT, "other": Outcome.TIMED_OUT}


async def test_the_childs_slice_ends_before_the_root_deadline() -> None:
    world = World(Handlers())
    await world.publish(leaf("slowpoke", "slow"))  # no timeout of its own
    boss = await world.publish(
        supervisor("boss", [step("slowpoke", n="/input/n")], {}, "slowpoke", timeout=1.0)
    )
    started = time.monotonic()
    with pytest.raises(AgentTimeoutError):
        await world.run(boss, {"n": "1"})
    elapsed = time.monotonic() - started
    assert 0.5 < elapsed < 1.0  # the child stopped at the deadline minus the reserve
    assert await statuses(world) == {"boss": S.TIMED_OUT, "slowpoke": S.TIMED_OUT}
    (made,) = await world.delegations(boss)
    assert made.outcome is Outcome.TIMED_OUT


async def test_a_branch_waiting_for_a_slot_is_refused_when_no_time_is_left() -> None:
    world = World(Handlers(), overrides={"orchestration_max_parallel_branches": 1})
    await world.publish(leaf("holder"))
    await world.publish(leaf("waiter", "echo"))
    boss = await world.publish(
        supervisor(
            "boss",
            [group(step("holder", n="/input/n"), step("waiter", n="/input/n"))],
            {},
            "holder",
            "waiter",
            timeout=1.0,
        )
    )
    with pytest.raises(AgentTimeoutError):
        await world.run(boss, {"n": "1"})
    assert "waiter" not in await statuses(world)  # never created
    assert world.handlers.calls == [("holder", 1)]


async def test_cancelling_the_run_cancels_every_started_branch() -> None:
    world, boss = await parallel_world("aa", "bb")
    run = asyncio.create_task(world.run(boss, {"n": "1"}))
    await until(world.handlers.entry("aa"))
    await until(world.handlers.entry("bb"))

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    assert await statuses(world) == {"boss": S.CANCELLED, "aa": S.CANCELLED, "bb": S.CANCELLED}
    assert {d.outcome for d in await world.delegations(boss)} == {Outcome.CANCELLED}
    assert world.handlers.active == 0


# --- handoff ------------------------------------------------------------------------------------

SAME = {"type": "object", "properties": {"echo": {"type": "object"}}, "required": ["echo"]}


async def handoff_world(
    writer_schema: dict[str, Any] = SAME, boss_schema: dict[str, Any] = SAME
) -> tuple[World, Any]:
    world = World(Handlers())
    await world.publish(leaf("research", "echo"))
    await world.publish(leaf("writer", "echo", output_schema=writer_schema))
    boss = await world.publish(
        supervisor(
            "boss",
            [
                step("research", n="/input/n"),
                {"id": "final", "handoff": "writer", "input": {"facts": ECHO.format("research")}},
            ],
            None,
            "research",
            "writer",
            output_schema=boss_schema,
        )
    )
    return world, boss


async def test_a_handoff_output_is_the_supervisors_output() -> None:
    world, boss = await handoff_world()
    report = await world.run(boss, {"n": "1"})
    assert report.output == {"version": 1, "echo": {"facts": {"n": "1"}}}
    assert [(d.step, d.outcome) for d in await world.delegations(boss)] == [
        ("research", Outcome.SUCCEEDED),
        ("final", Outcome.SUCCEEDED),
    ]


async def test_a_handoff_to_a_different_output_schema_is_refused_at_publication() -> None:
    with pytest.raises(InvalidAgentConfigurationError) as info:
        await handoff_world({"type": "object"})
    (issue,) = info.value.details
    assert (issue.loc, issue.type) == (("runtime_config", "steps", 1, "handoff"), "handoff_schema")


async def test_a_handoff_output_is_validated_at_the_child_boundary() -> None:
    strict = {**SAME, "required": ["echo", "never"]}
    world, boss = await handoff_world(strict, strict)
    with pytest.raises(AgentOutputInvalidError):
        await world.run(boss, {"n": "1"})
    found = await statuses(world)
    assert (found["writer"], found["boss"]) == (S.FAILED, S.FAILED)


# --- the budget is spent once, whichever sibling asks first --------------------------------------


async def siblings(limit_micros: int) -> tuple[World, Any, FakeLlmProvider]:
    provider = FakeLlmProvider(script=(ok(), ok()))
    world = World(Handlers(), llm_gateway=LlmGateway({"fake": provider}, policy(), PRICES))
    world.limit(max_run_cost_micros=limit_micros)
    for key in ("one", "two"):
        await world.publish(body(key, "specialist", "llm", runtime_config=runtime_config()))
    boss = await world.publish(
        supervisor(
            "boss",
            [group(step("one", q="/input/q"), step("two", q="/input/q"))],
            {},
            "one",
            "two",
        )
    )
    return world, boss, provider


async def test_two_siblings_cannot_both_spend_the_same_remaining_budget() -> None:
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

    probe, boss, _ = await siblings(10_000_000)  # learn the worst case of one attempt
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RunBudget, "for_execution", observed)
        await probe.run(boss, {"q": "x"})
    assert len(reservations) == 2
    worst = max(reservations)

    world, boss, provider = await siblings(worst + 1)  # room for one reservation, not two
    with pytest.raises(LlmBudgetExceededError):
        await world.run(boss, {"q": "x"})

    assert provider.calls == 1  # exactly one sibling reached the provider
    attempts = [
        attempt
        for record in await world.records()
        for attempt in await world.history.get_attempts(record.execution_id)
    ]
    assert sorted((a.outcome, a.dispatched) for a in attempts) == [
        (AttemptOutcome.NOT_DISPATCHED, False),
        (AttemptOutcome.SUCCEEDED, True),
    ]
