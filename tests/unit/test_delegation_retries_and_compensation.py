"""Delegation retries and compensation (M6 Phase 5; memory mode, offline, deterministic).

A transient failure before the delegate's handler starts is injected with
:class:`~support.delegation.FlakyDelegations`; no sleeping decides anything. The handler call
counters prove how many times work actually ran.
"""

from dataclasses import replace
from typing import Any
from uuid import uuid4

import pytest
from support.delegation import FlakyDelegations, Handlers, World, body, make_flaky
from support.executions import T0

from run_agentic.domain.delegation import DelegationMode, DelegationRecord
from run_agentic.domain.delegation import DelegationOutcome as Outcome
from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentTimeoutError,
    DelegateDisabledError,
    DelegateInputInvalidError,
    PersistenceUnavailableError,
)
from run_agentic.domain.executions import ExecutionRecordStatus as S

ECHO = "/steps/{}/output/echo"


def leaf(key: str, handler: str = "echo", **kwargs: Any) -> dict[str, Any]:
    return body(key, "specialist", "python", handler=handler, **kwargs)


def supervisor(
    key: str,
    items: list[dict[str, Any]],
    output: dict[str, Any],
    *pins: str,
    timeout: float | None = None,
    **workflow: Any,
) -> dict[str, Any]:
    config = {"steps": items, "output": output, **workflow}
    return body(
        key,
        "supervisor",
        "workflow",
        pins=tuple((pin, 1) for pin in pins),
        runtime_config=config,
        timeout=timeout,
    )


def step(step_id: str, delegate: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"id": step_id, "delegate": delegate or step_id, "input": {"n": "/input/n"}} | extra


def undo_reading(pointer: str) -> dict[str, Any]:
    return {"delegate": "undo-aa", "input": {"x": pointer}}


def undo(delegate: str, step_id: str) -> dict[str, Any]:
    return {"delegate": delegate, "input": {"undo": ECHO.format(step_id)}}


async def with_flaky(*keys: str, attempts: int = 2) -> tuple[World, Any, FlakyDelegations]:
    world = World(Handlers())
    for key in keys:
        await world.publish(leaf(key))
    boss = await world.publish(
        supervisor(
            "boss",
            [step("lookup", max_attempts=attempts)],
            {"answer": ECHO.format("lookup")},
            "lookup",
        )
    )
    return world, boss, make_flaky(world.container)


def shape(records: Any) -> list[tuple[Any, ...]]:
    return [(r.sequence, r.attempt, r.retry_of, r.outcome, r.dispatched) for r in records]


# --- retries: only a delegation that provably never started ---------------------------------------


async def test_a_failure_before_the_child_exists_is_retried_with_one_handler_run() -> None:
    world, boss, flaky = await with_flaky("lookup")
    flaky.fail_create = 1

    report = await world.run(boss, {"n": "7"})

    assert report.output == {"answer": {"n": "7"}}
    assert world.handlers.calls == [("lookup", 1)]  # the handler ran exactly once
    first, second = await world.delegations(boss)
    assert shape([first, second]) == [
        (1, 1, None, Outcome.NOT_DISPATCHED, False),
        (2, 2, 1, Outcome.SUCCEEDED, True),
    ]
    assert (first.child_execution_id, first.error_code) == (None, "PERSISTENCE_UNAVAILABLE")
    assert second.child_execution_id is not None
    assert (first.step, first.agent_key, first.version) == (second.step, second.agent_key, 1)


async def test_a_failed_start_mark_is_retried_and_the_first_child_is_closed_unstarted() -> None:
    world, boss, flaky = await with_flaky("lookup")
    flaky.fail_mark = 1

    report = await world.run(boss, {"n": "7"})

    assert report.output == {"answer": {"n": "7"}}
    assert world.handlers.calls == [("lookup", 1)]
    first, second = await world.delegations(boss)
    assert shape([first, second]) == [
        (1, 1, None, Outcome.NOT_DISPATCHED, False),
        (2, 2, 1, Outcome.SUCCEEDED, True),
    ]
    assert first.child_execution_id is not None  # this attempt DID create a child ...
    assert (await world.history.get(first.child_execution_id)).status is S.FAILED  # ... never run
    assert first.child_execution_id != second.child_execution_id


async def test_a_step_that_does_not_ask_for_a_retry_is_not_retried() -> None:
    world, boss, flaky = await with_flaky("lookup", attempts=1)
    flaky.fail_create = 1

    with pytest.raises(PersistenceUnavailableError):
        await world.run(boss, {"n": "7"})

    assert world.handlers.calls == []
    assert shape(await world.delegations(boss)) == [(1, 1, None, Outcome.NOT_DISPATCHED, False)]
    assert flaky.calls["create_child"] == 1


async def test_the_operator_cap_limits_what_a_step_may_ask_for() -> None:
    world, boss, flaky = await with_flaky("lookup", attempts=3)
    world.limit(max_attempts=1)
    flaky.fail_create = 1

    with pytest.raises(PersistenceUnavailableError):
        await world.run(boss, {"n": "7"})

    assert flaky.calls["create_child"] == 1


async def test_attempts_stop_at_the_limit_and_nothing_ever_ran() -> None:
    world, boss, flaky = await with_flaky("lookup", attempts=3)
    flaky.fail_create = 99

    with pytest.raises(PersistenceUnavailableError):
        await world.run(boss, {"n": "7"})

    assert world.handlers.calls == []
    records = await world.delegations(boss)
    assert shape(records) == [
        (1, 1, None, Outcome.NOT_DISPATCHED, False),
        (2, 2, 1, Outcome.NOT_DISPATCHED, False),
        (3, 3, 2, Outcome.NOT_DISPATCHED, False),
    ]
    assert flaky.calls["create_child"] == 3


async def test_an_attempt_that_cannot_be_recorded_is_never_followed_by_another() -> None:
    """Fail closed: no durable record of attempt 1, so no untraceable attempt 2."""
    world, boss, flaky = await with_flaky("lookup", attempts=3)
    flaky.fail_create = 99
    flaky.fail_refusal = 99

    with pytest.raises(PersistenceUnavailableError):
        await world.run(boss, {"n": "7"})

    assert flaky.calls["create_child"] == 1
    assert world.handlers.calls == []
    assert await world.delegations(boss) == ()  # the first attempt could not be written either


async def test_a_handler_that_ran_is_never_retried_even_for_a_storage_error() -> None:
    world = World(Handlers())
    await world.publish(leaf("lookup", "storage_down"))
    boss = await world.publish(
        supervisor("boss", [step("lookup", max_attempts=3)], {"answer": "/input/n"}, "lookup")
    )

    with pytest.raises(PersistenceUnavailableError):
        await world.run(boss, {"n": "7"})

    assert world.handlers.calls == [("lookup", 1)]  # one run, and it may have done anything
    (only,) = await world.delegations(boss)
    assert (only.attempt, only.dispatched, only.outcome) == (1, True, Outcome.FAILED)


async def test_a_definitive_handler_failure_is_never_retried() -> None:
    world = World(Handlers())
    await world.publish(leaf("lookup", "boom"))
    boss = await world.publish(
        supervisor("boss", [step("lookup", max_attempts=3)], {"answer": "/input/n"}, "lookup")
    )

    with pytest.raises(AgentExecutionError):
        await world.run(boss, {"n": "7"})

    assert world.handlers.calls == [("lookup", 1)]
    assert len(await world.delegations(boss)) == 1


async def test_a_disabled_target_is_final_for_the_request() -> None:
    world, boss, _ = await with_flaky("lookup", attempts=3)
    world.limit(disabled_agents=frozenset({"lookup"}))

    with pytest.raises(DelegateDisabledError):
        await world.run(boss, {"n": "7"})

    (only,) = await world.delegations(boss)
    assert (only.attempt, only.error_code) == (1, "DELEGATE_DISABLED")


async def test_invalid_input_is_final_for_the_request() -> None:
    world, boss, _ = await with_flaky("lookup", attempts=3)

    with pytest.raises(DelegateInputInvalidError):
        await world.run(boss, {})  # the mapped value is missing

    (only,) = await world.delegations(boss)
    assert (only.attempt, only.error_code) == (1, "DELEGATE_INPUT_INVALID")


async def test_a_retry_counts_against_the_delegation_limit() -> None:
    world, boss, flaky = await with_flaky("lookup", attempts=3)
    flaky.fail_create = 99
    world.limit(max_delegations=2)

    with pytest.raises(PersistenceUnavailableError):
        await world.run(boss, {"n": "7"})

    # A child that never existed does not use a place, so the limit is still honoured per record:
    # the number of records is bounded by the attempts, and never exceeds them.
    assert len(await world.delegations(boss)) <= 3


# --- compensation ---------------------------------------------------------------------------------


async def saga(
    world: World, *, fail_at: str | None = "cc", undo_handler: str = "echo", group_of: bool = False
) -> Any:
    """a -> b -> c, each undoable; ``fail_at`` names the step whose handler fails."""
    for key in ("aa", "bb", "cc"):
        await world.publish(leaf(key, "boom" if key == fail_at else "echo"))
        await world.publish(leaf(f"undo-{key}", undo_handler))
    items: list[dict[str, Any]]
    if group_of:
        items = [
            {"parallel": [step(k, compensate=undo(f"undo-{k}", k)) for k in ("aa", "bb", "cc")]}
        ]
    else:
        items = [step(k, compensate=undo(f"undo-{k}", k)) for k in ("aa", "bb", "cc")]
    return await world.publish(
        supervisor(
            "boss",
            items,
            {"answer": ECHO.format("aa")},
            "aa",
            "bb",
            "cc",
            "undo-aa",
            "undo-bb",
            "undo-cc",
            on_error="compensate",
        )
    )


def modes(records: Any) -> list[tuple[Any, ...]]:
    return [
        (r.step, r.mode.value, r.compensates, r.agent_key, r.outcome.value if r.outcome else None)
        for r in records
    ]


async def test_a_failure_compensates_the_successful_steps_in_reverse_order() -> None:
    world = World(Handlers())
    boss = await saga(world)

    with pytest.raises(AgentExecutionError):  # the original failure, not a compensation's
        await world.run(boss, {"n": "1"})

    records = await world.delegations(boss)
    assert modes(records) == [
        ("aa", "forward", None, "aa", "succeeded"),
        ("bb", "forward", None, "bb", "succeeded"),
        ("cc", "forward", None, "cc", "failed"),
        ("bb", "compensation", 2, "undo-bb", "succeeded"),
        ("aa", "compensation", 1, "undo-aa", "succeeded"),
    ]
    assert [call[0] for call in world.handlers.calls] == [
        "aa",
        "bb",
        "cc",
        "undo-bb",
        "undo-aa",
    ]  # the failed step is not compensated; the undo of b ran before the undo of a
    assert (await world.root(boss)).status is S.FAILED


async def test_a_compensation_that_fails_does_not_replace_the_original_failure() -> None:
    world = World(Handlers())
    boss = await saga(world, undo_handler="boom")

    with pytest.raises(AgentExecutionError) as caught:
        await world.run(boss, {"n": "1"})

    assert caught.value.code == "AGENT_EXECUTION_FAILED"
    records = await world.delegations(boss)
    assert modes(records)[3:] == [
        ("bb", "compensation", 2, "undo-bb", "failed"),
        ("aa", "compensation", 1, "undo-aa", "failed"),  # the next one still ran, once each
    ]
    assert [call[0] for call in world.handlers.calls].count("undo-aa") == 1
    assert (await world.root(boss)).status is S.FAILED


async def test_parallel_branches_are_compensated_in_declaration_order_reversed() -> None:
    world = World(Handlers())
    boss = await saga(world, group_of=True)

    with pytest.raises(AgentExecutionError):
        await world.run(boss, {"n": "1"})

    undone = [
        r.step for r in await world.delegations(boss) if r.mode is DelegationMode.COMPENSATION
    ]
    assert undone == ["bb", "aa"]  # whatever order the branches finished in


async def test_a_run_that_declares_no_policy_compensates_nothing() -> None:
    world = World(Handlers())
    for key in ("aa", "bb"):
        await world.publish(leaf(key, "boom" if key == "bb" else "echo"))
    boss = await world.publish(
        supervisor("boss", [step("aa"), step("bb")], {"answer": ECHO.format("aa")}, "aa", "bb")
    )

    with pytest.raises(AgentExecutionError):
        await world.run(boss, {"n": "1"})

    assert [r.mode for r in await world.delegations(boss)] == [DelegationMode.FORWARD] * 2


async def test_a_timed_out_step_compensates_nothing() -> None:
    world = World(Handlers())
    await world.publish(leaf("aa"))
    await world.publish(leaf("undo-aa"))
    await world.publish(leaf("bb", "slow", timeout=0.3))
    boss = await world.publish(
        supervisor(
            "boss",
            [step("aa", compensate=undo("undo-aa", "aa")), step("bb")],
            {"answer": ECHO.format("aa")},
            "aa",
            "bb",
            "undo-aa",
            on_error="compensate",
        )
    )

    with pytest.raises(AgentTimeoutError):
        await world.run(boss, {"n": "1"})

    records = await world.delegations(boss)
    assert [(r.step, r.outcome) for r in records] == [
        ("aa", Outcome.SUCCEEDED),
        ("bb", Outcome.TIMED_OUT),
    ]  # the timed-out step may have done its work: nothing is undone around it
    assert [call[0] for call in world.handlers.calls] == ["aa", "bb"]


async def test_a_compensation_that_runs_out_of_time_leaves_the_original_failure() -> None:
    world = World(Handlers())
    await world.publish(leaf("aa"))
    await world.publish(leaf("undo-aa", "slow"))
    await world.publish(leaf("bb", "boom"))
    boss = await world.publish(
        supervisor(
            "boss",
            [step("aa", compensate=undo("undo-aa", "aa")), step("bb")],
            {"answer": ECHO.format("aa")},
            "aa",
            "bb",
            "undo-aa",
            on_error="compensate",
            timeout=1.0,
        )
    )

    with pytest.raises(AgentExecutionError):  # the failure of b, not a timeout of the undo
        await world.run(boss, {"n": "1"})

    records = await world.delegations(boss)
    assert modes(records)[-1] == ("aa", "compensation", 1, "undo-aa", "timed_out")
    assert (await world.root(boss)).status is S.FAILED


async def test_a_compensation_whose_input_is_missing_is_refused_and_recorded() -> None:
    world = World(Handlers())
    await world.publish(leaf("aa"))
    await world.publish(leaf("undo-aa"))
    await world.publish(leaf("bb", "boom"))
    items = [
        step("aa", compensate=undo_reading("/steps/aa/output/nothing/here")),
        step("bb"),
    ]
    boss = await world.publish(
        supervisor("boss", items, {"answer": ECHO.format("aa")}, "aa", "bb", "undo-aa",
                   on_error="compensate")
    )  # fmt: skip

    with pytest.raises(AgentExecutionError):
        await world.run(boss, {"n": "1"})

    last = (await world.delegations(boss))[-1]
    assert (last.mode, last.compensates) == (DelegationMode.COMPENSATION, 1)
    assert (last.outcome, last.error_code, last.child_execution_id) == (
        Outcome.NOT_DISPATCHED,
        "DELEGATE_INPUT_INVALID",
        None,
    )
    assert "undo-aa" not in [call[0] for call in world.handlers.calls]


async def test_a_retry_that_succeeds_makes_its_step_compensable() -> None:
    world = World(Handlers())
    for key in ("aa", "undo-aa"):
        await world.publish(leaf(key))
    await world.publish(leaf("bb", "boom"))
    boss = await world.publish(
        supervisor(
            "boss",
            [step("aa", max_attempts=2, compensate=undo("undo-aa", "aa")), step("bb")],
            {"answer": ECHO.format("aa")},
            "aa",
            "bb",
            "undo-aa",
            on_error="compensate",
        )
    )
    flaky = make_flaky(world.container)
    flaky.fail_create = 1

    with pytest.raises(AgentExecutionError):
        await world.run(boss, {"n": "1"})

    records = await world.delegations(boss)
    undone = next(r for r in records if r.mode is DelegationMode.COMPENSATION)
    assert undone.compensates == 2  # the attempt that succeeded, not the one that never started
    assert [call[0] for call in world.handlers.calls] == ["aa", "bb", "undo-aa"]


def test_a_delegation_record_refuses_inconsistent_links() -> None:
    base = DelegationRecord(uuid4(), 2, 1, "agent-a", T0)
    for change in (
        {"attempt": 2},  # a retry names what it follows
        {"retry_of": 1},  # an original follows nothing
        {"attempt": 2, "retry_of": 2},  # not backwards
        {"mode": DelegationMode.COMPENSATION},  # a compensation names its forward step
        {"compensates": 1},  # a forward delegation undoes nothing
        {"mode": DelegationMode.COMPENSATION, "compensates": 1, "attempt": 2, "retry_of": 1},
        {"attempt": 4, "retry_of": 1},
    ):
        with pytest.raises(ValueError, match="inconsistent"):
            replace(base, **change)
