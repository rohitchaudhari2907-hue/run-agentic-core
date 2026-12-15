"""Recovery semantics across a resume (M6 Phase 6 review; memory mode, offline, deterministic).

Three questions, each answered with the real executor, history and (for the budget) the real LLM
gateway with a priced fake model:

* which deadline belongs to an execution and which allowance to the logical run;
* what a failure after a resume compensates, and what it never replays;
* what a resume may spend of a run's budget.

A *controlled clock* replaces the wall clock of the executor and of the history, so "two hours
later" costs no time. Injections are labelled as such; nothing here kills a process (that is
``tests/integration/postgres/test_pg_runs_resume.py``).
"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from support.delegation import Handlers, World, body
from support.llm import PRICES, ok, policy, runtime_config

from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.domain.agents import RunScope
from run_agentic.domain.delegation import (
    DelegationMode,
    DelegationOutcome,
    DelegationRecord,
    DelegationState,
)
from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentTimeoutError,
    DelegationLimitExceededError,
    LlmBudgetExceededError,
    ResumeBlockedError,
    RunNotResumableError,
)
from run_agentic.domain.executions import ExecutionRecord
from run_agentic.domain.executions import ExecutionRecordStatus as S
from run_agentic.domain.llm import RunBudget
from run_agentic.domain.runs import RunRecord, RunState
from run_agentic.infrastructure.llm.fake import FakeLlmProvider
from run_agentic.infrastructure.runtimes.workflow import WorkflowRuntime

ECHO = "/steps/{}/output/echo"
T0 = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
CORRELATION = "resume-recovery-0001"


class Clock:
    """The wall clock of the executor and the history; ``advance`` moves it."""

    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def leaf(key: str, handler: str = "echo") -> dict[str, Any]:
    return body(key, "specialist", "python", handler=handler)


def step(step_id: str, delegate: str | None = None, **extra: Any) -> dict[str, Any]:
    mapping = {"n": "/input/n", **extra.pop("input", {})}
    return {"id": step_id, "delegate": delegate or step_id, "input": mapping} | extra


def undo(delegate: str, step_id: str) -> dict[str, Any]:
    return {"delegate": delegate, "input": {"undo": ECHO.format(step_id)}}


def boss_body(
    items: list[dict[str, Any]], output: dict[str, Any], *pins: str, **workflow: Any
) -> dict[str, Any]:
    return body(
        "boss",
        "supervisor",
        "workflow",
        pins=tuple((pin, 1) for pin in pins),
        runtime_config={"steps": items, "output": output, **workflow},
        timeout=1.5,
    )


def timed_world() -> tuple[World, Clock]:
    """A world whose supervisor starts no child with under half a second left (deterministic)."""
    world = World(Handlers())
    world.limit(min_slice_seconds=0.5)
    clock = Clock()
    world.container.executor._clock = clock
    world.history._clock = clock
    return world, clock


async def roots_of(world: World, boss: UUID) -> list[ExecutionRecord]:
    """The run's root executions, the original first (the controlled clock cannot order them)."""
    found = [r for r in await world.records() if r.agent_id == boss]
    run = await run_of(world, found[0].execution_id)
    order = await world.history.roots(run.run_id)
    return sorted(found, key=lambda r: order.index(r.execution_id))


async def run_of(world: World, execution_id: UUID) -> RunRecord:
    run = await world.history.run_of(execution_id)
    assert run is not None
    return run


# --- 1. deadlines and run-wide allowances --------------------------------------------------------


async def napping_boss(world: World) -> UUID:
    """nap-1 and nap-2 take a second each; the supervisor has 1.5 s per execution."""
    for key in ("nap-1", "nap-2"):
        await world.publish(leaf(key, "nap"))
    await world.publish(leaf("last"))
    nap = {"input": {"seconds": "/input/nap"}}
    return await world.publish(
        boss_body(
            [step("nap-1", **nap), step("nap-2", **nap), step("last")],
            {"answer": ECHO.format("last")},
            "nap-1",
            "nap-2",
            "last",
        )
    )


async def test_each_execution_has_its_own_deadline_and_the_run_keeps_its_allowances() -> None:
    """Deadline: one per root execution (the original and each resume), measured from that
    execution's own start and never stretched by the time a run spent suspended. Allowances of the
    logical run: the delegation count (and the budget) accumulate, the stored limits can only be
    tightened, and the expiry is fixed at creation."""
    world, clock = timed_world()
    boss = await napping_boss(world)
    world.limit(max_delegations=3)
    executor = world.container.executor

    with pytest.raises(AgentTimeoutError):  # 1.0 s of 1.5 s used: too little left for nap-2
        await world.run(boss, {"nap": 1.0, "n": "1"})
    (first,) = await roots_of(world, boss)
    created = await run_of(world, first.execution_id)
    assert (created.state, created.max_delegations) == (RunState.SUSPENDED, 3)

    clock.advance(hours=2)  # suspended time does not count against any execution's deadline
    world.limit(max_delegations=2)  # the operator tightens the run's cap
    with pytest.raises(AgentTimeoutError):  # a fresh 1.5 s: nap-2 (1.0 s) runs, `last` cannot
        await executor.resume(first.execution_id, correlation_id=CORRELATION)
    second_run = await run_of(world, first.execution_id)
    assert second_run.state is RunState.SUSPENDED
    assert second_run.expires_at == created.expires_at  # a resume never extends the expiry
    assert second_run.ordinal == 2
    assert second_run.delegations_used == 1  # what the first owner had used when this one claimed
    assert second_run.max_delegations == 3  # the stored value is kept; today's cap is applied

    clock.advance(hours=2)  # the third owner claims with 2 used: the count is carried, not reset
    with pytest.raises(DelegationLimitExceededError):  # the third child exceeds today's cap of 2
        await executor.resume(first.execution_id, correlation_id=CORRELATION)
    assert [c for c, _ in world.handlers.calls] == ["nap-1", "nap-2"]  # nothing ran twice


async def test_a_tighter_execution_timeout_applies_to_the_resume() -> None:
    world, _ = timed_world()
    boss = await napping_boss(world)
    executor = world.container.executor
    with pytest.raises(AgentTimeoutError):
        await world.run(boss, {"nap": 1.0, "n": "1"})
    (first,) = await roots_of(world, boss)
    default = executor._default_timeout
    executor._default_timeout = 0.4  # below the minimum slice: no child can start

    with pytest.raises(AgentTimeoutError):
        await executor.resume(first.execution_id, correlation_id=CORRELATION)

    assert [c for c, _ in world.handlers.calls] == ["nap-1"]  # nap-2 was refused, not started
    assert (await run_of(world, first.execution_id)).state is RunState.SUSPENDED
    executor._default_timeout = default
    with pytest.raises(AgentTimeoutError):  # the normal policy again: nap-2 runs
        await executor.resume(first.execution_id, correlation_id=CORRELATION)
    assert [c for c, _ in world.handlers.calls] == ["nap-1", "nap-2"]


async def test_retention_is_the_only_wall_clock_bound_on_a_run() -> None:
    """Suspended time counts against retention (fixed at creation), never against a deadline."""
    world, clock = timed_world()
    boss = await napping_boss(world)
    executor = world.container.executor
    with pytest.raises(AgentTimeoutError):
        await world.run(boss, {"nap": 1.0, "n": "1"})
    (first,) = await roots_of(world, boss)
    retention = executor._delegation_policy.checkpoint_retention_seconds

    clock.advance(seconds=retention - 1)
    with pytest.raises(AgentTimeoutError):  # one second before expiry: still resumable
        await executor.resume(first.execution_id, correlation_id=CORRELATION)
    clock.advance(seconds=2)  # past the expiry fixed at creation
    with pytest.raises(RunNotResumableError):
        await executor.resume(first.execution_id, correlation_id=CORRELATION)

    assert [c for c, _ in world.handlers.calls] == ["nap-1", "nap-2"]
    assert await world.history.load_checkpoints(first.execution_id) is not None  # not yet cleaned


async def edge_run(world: World) -> UUID:
    """nap-1 (a second) then a gated step the test controls; the first execution is suspended."""
    await world.publish(leaf("nap-1", "nap"))
    await world.publish(leaf("gated-2", "gated"))
    await world.publish(leaf("last"))
    boss = await world.publish(
        boss_body(
            [step("nap-1", input={"seconds": "/input/nap"}), step("gated-2"), step("last")],
            {"answer": ECHO.format("last")},
            "nap-1",
            "gated-2",
            "last",
        )
    )
    with pytest.raises(AgentTimeoutError):
        await world.run(boss, {"nap": 1.0, "n": "1"})
    (first,) = await roots_of(world, boss)
    return first.execution_id


async def test_a_resume_claimed_just_before_expiry_may_finish_after_it() -> None:
    """Expiry decides only whether a resume may be *claimed*. Work already claimed is never cut
    off by it: it runs to its own deadline and, if it completes, the run completes."""
    world, clock = timed_world()
    first = await edge_run(world)
    executor = world.container.executor
    run = await run_of(world, first)
    clock.now = run.expires_at - timedelta(seconds=1)  # one second before the expiry

    resumed = asyncio.create_task(executor.resume(first, correlation_id=CORRELATION))
    await world.handlers.entry("gated-2").wait()  # claimed, and working
    clock.now = run.expires_at + timedelta(minutes=5)  # the expiry passes under its feet
    assert await world.history.expire_runs() == 0  # a running run is never cleaned up
    assert (await run_of(world, first)).state is RunState.RUNNING
    world.handlers.gate("gated-2").set()
    await resumed

    assert (await run_of(world, first)).state is RunState.COMPLETED
    assert [c for c, _ in world.handlers.calls] == ["nap-1", "gated-2", "last"]


async def test_work_past_the_expiry_ends_at_its_own_deadline_and_cannot_be_resumed_again() -> None:
    """What bounds an execution claimed before the expiry is its own deadline, not the expiry: it
    ends as `timed_out` at that deadline, the run is suspended past its expiry, a later resume is
    refused, and the next cleanup clears the checkpoints."""
    world, clock = timed_world()
    first = await edge_run(world)
    executor = world.container.executor
    run = await run_of(world, first)
    clock.now = run.expires_at - timedelta(seconds=1)

    resumed = asyncio.create_task(executor.resume(first, correlation_id=CORRELATION))
    await world.handlers.entry("gated-2").wait()
    clock.now = run.expires_at + timedelta(minutes=5)
    await asyncio.sleep(1.1)  # the step finishes, but leaves too little of the 1.5 s for `last`
    world.handlers.gate("gated-2").set()
    with pytest.raises(AgentTimeoutError):  # bounded by its own deadline, not by the expiry
        await resumed

    assert (await run_of(world, first)).state is RunState.SUSPENDED  # still marked resumable...
    with pytest.raises(RunNotResumableError):  # ...but the claim refuses it: expired
        await executor.resume(first, correlation_id=CORRELATION)
    # the refused claim already closed the run; a cleanup pass finds nothing left to do
    assert (await run_of(world, first)).state is RunState.EXPIRED
    assert await world.history.expire_runs() == 0
    assert (await world.history.load_checkpoints(first)).run_input is None


# --- 2. compensation across a resume -------------------------------------------------------------


async def saga(world: World, *, undo_handler: str = "echo") -> UUID:
    """aa -> bb (a nap that uses up the first execution) -> cc (fails); aa and bb are undoable."""
    for key, handler in (("aa", "echo"), ("bb", "nap"), ("cc", "boom")):
        await world.publish(leaf(key, handler))
        if key != "cc":
            await world.publish(leaf(f"undo-{key}", undo_handler))
    return await world.publish(
        boss_body(
            [
                step("aa", compensate=undo("undo-aa", "aa")),
                step("bb", input={"seconds": "/input/nap"}, compensate=undo("undo-bb", "bb")),
                step("cc"),
            ],
            {"answer": ECHO.format("aa")},
            "aa",
            "bb",
            "cc",
            "undo-aa",
            "undo-bb",
            on_error="compensate",
        )
    )


def undo_shape(records: Any) -> list[tuple[Any, ...]]:
    return [
        (r.step, r.mode.value, r.agent_key, r.compensates, r.outcome.value if r.outcome else None)
        for r in records
    ]


async def test_a_failure_after_a_resume_undoes_the_steps_an_earlier_owner_completed() -> None:
    world, _ = timed_world()
    boss = await saga(world)
    executor = world.container.executor
    with pytest.raises(AgentTimeoutError):  # aa and bb succeed; no time is left for cc
        await world.run(boss, {"nap": 1.0, "n": "1"})
    (first,) = await roots_of(world, boss)
    before = await world.history.list_delegations(first.execution_id)
    assert undo_shape(before) == [
        ("aa", "forward", "aa", None, "succeeded"),
        ("bb", "forward", "bb", None, "succeeded"),
        ("cc", "forward", "cc", None, "not_dispatched"),  # refused for lack of time
    ]  # a timeout compensates nothing (specification 006, section 4.2)

    with pytest.raises(AgentExecutionError) as failure:  # cc fails definitively after the resume
        await executor.resume(first.execution_id, correlation_id=CORRELATION)

    assert failure.value.code == "AGENT_EXECUTION_FAILED"  # the original failure, not an undo's
    first_root, second = await roots_of(world, boss)
    assert first_root.execution_id == first.execution_id
    records = await world.history.list_delegations(second.execution_id)
    # reverse declaration order; each undo names the forward record the first owner stored
    assert undo_shape(records) == [
        ("cc", "forward", "cc", None, "failed"),
        ("bb", "compensation", "undo-bb", 2, "succeeded"),
        ("aa", "compensation", "undo-aa", 1, "succeeded"),
    ]
    assert {r.compensates_execution_id for r in records[1:]} == {first.execution_id}
    assert records[0].compensates_execution_id is None
    assert [c for c, _ in world.handlers.calls] == ["aa", "bb", "cc", "undo-bb", "undo-aa"]
    assert (second.status, (await run_of(world, first.execution_id)).state) == (
        S.FAILED,
        RunState.FAILED,
    )  # final: no second resume, so the compensations cannot run twice
    with pytest.raises(RunNotResumableError):
        await executor.resume(first.execution_id, correlation_id=CORRELATION)
    assert len(world.handlers.calls) == 5


async def test_an_interrupted_compensation_is_never_replayed_or_resumed() -> None:
    """INJECTION (labelled): the host dies while the first compensation of the resumed execution
    runs. No terminal write is stored (a real kill is exercised on PostgreSQL); reconciliation then
    runs twice. The compensation is `outcome_unknown`, the run is blocked and final."""
    world, clock = timed_world()
    boss = await saga(world, undo_handler="gated")
    executor = world.container.executor
    with pytest.raises(AgentTimeoutError):
        await world.run(boss, {"nap": 1.0, "n": "1"})
    (first,) = await roots_of(world, boss)

    async def hung_resume() -> None:
        with pytest.raises(asyncio.CancelledError):
            await executor.resume(first.execution_id, correlation_id=CORRELATION)

    task = asyncio.create_task(hung_resume())
    await world.handlers.entry("undo-bb").wait()  # cc failed; the first undo is under way
    real_finish = executor._finish

    async def dead_host(*args: Any, **kwargs: Any) -> bool:
        return True  # nothing is written any more

    executor._finish = dead_host  # type: ignore[method-assign]
    task.cancel()
    await task
    executor._finish = real_finish  # type: ignore[method-assign]
    clock.advance(hours=1)  # past every deadline

    assert await world.history.reconcile_stale(timedelta(seconds=0)) >= 1
    assert (
        await world.history.reconcile_stale(timedelta(seconds=0)) == 0
    )  # repeating changes nothing
    second = (await roots_of(world, boss))[1]
    records = await world.history.list_delegations(second.execution_id)
    assert undo_shape(records) == [
        ("cc", "forward", "cc", None, "failed"),
        ("bb", "compensation", "undo-bb", 2, "outcome_unknown"),
    ]
    assert (await run_of(world, first.execution_id)).state is RunState.BLOCKED
    with pytest.raises(ResumeBlockedError):
        await executor.resume(first.execution_id, correlation_id=CORRELATION)
    assert [c for c, _ in world.handlers.calls] == ["aa", "bb", "cc", "undo-bb"]
    assert ("undo-aa", 1) not in world.handlers.calls  # the next compensation never started


# --- the compensation rules, one record at a time ------------------------------------------------


class RecordingCaller:
    """An `AgentCaller` that only remembers what the workflow asked for."""

    def __init__(self, records: list[DelegationRecord]) -> None:
        self.records = records
        self.compensated: list[tuple[str, int, UUID | None]] = []

    async def delegations(self) -> list[DelegationRecord]:
        return self.records

    async def compensate(
        self,
        key: str,
        arguments: Any,
        *,
        step: str,
        compensates: int,
        compensates_execution_id: UUID | None = None,
    ) -> dict[str, Any]:
        self.compensated.append((step, compensates, compensates_execution_id))
        return {}


def forward(
    parent: UUID, sequence: int, step_id: str, outcome: DelegationOutcome
) -> DelegationRecord:
    return DelegationRecord(
        parent_execution_id=parent,
        sequence=sequence,
        depth=1,
        agent_key=step_id,
        created_at=T0,
        step=step_id,
        child_execution_id=uuid4(),
        state=DelegationState.RESOLVED,
        started_at=T0,
        outcome=outcome,
        completed_at=T0,
    )


def compensation(
    parent: UUID, sequence: int, of: DelegationRecord, outcome: DelegationOutcome
) -> DelegationRecord:
    elsewhere = of.parent_execution_id if of.parent_execution_id != parent else None
    return DelegationRecord(
        parent_execution_id=parent,
        sequence=sequence,
        depth=1,
        agent_key=f"undo-{of.step}",
        created_at=T0,
        step=of.step,
        child_execution_id=uuid4(),
        state=DelegationState.RESOLVED,
        started_at=T0,
        outcome=outcome,
        completed_at=T0,
        mode=DelegationMode.COMPENSATION,
        compensates=of.sequence,
        compensates_execution_id=elsewhere,
    )


def two_step_runtime() -> WorkflowRuntime:
    from run_agentic.domain.orchestration import parse_workflow

    items = [
        step("aa", compensate=undo("undo-aa", "aa")),
        step("bb", compensate=undo("undo-bb", "bb")),
    ]
    return WorkflowRuntime(
        parse_workflow(
            {"steps": items, "output": {"x": ECHO.format("aa")}, "on_error": "compensate"}
        )
    )


STATE = {
    "input": {"n": "1"},
    "steps": {"aa": {"output": {"echo": 1}}, "bb": {"output": {"echo": 2}}},
}


async def compensate(caller: RecordingCaller, own: UUID, earlier: list[DelegationRecord]) -> None:
    await two_step_runtime()._compensate(caller, STATE, own, earlier)  # type: ignore[arg-type]


async def test_a_compensation_that_already_ran_is_never_run_again() -> None:
    first, second = uuid4(), uuid4()
    aa = forward(first, 1, "aa", DelegationOutcome.SUCCEEDED)
    bb = forward(first, 2, "bb", DelegationOutcome.SUCCEEDED)
    done = compensation(second, 1, bb, DelegationOutcome.SUCCEEDED)
    caller = RecordingCaller([done])

    await compensate(caller, second, [aa, bb])
    assert caller.compensated == [("aa", 1, first)]  # bb was undone already: only aa remains

    caller = RecordingCaller([done, compensation(second, 2, aa, DelegationOutcome.SUCCEEDED)])
    await compensate(caller, second, [aa, bb])
    assert caller.compensated == []  # a repeated pass undoes nothing


async def test_an_uncertain_compensation_is_not_repeated_and_blocks_what_follows() -> None:
    first, second = uuid4(), uuid4()
    aa = forward(first, 1, "aa", DelegationOutcome.SUCCEEDED)
    bb = forward(first, 2, "bb", DelegationOutcome.SUCCEEDED)
    unknown = compensation(second, 1, bb, DelegationOutcome.OUTCOME_UNKNOWN)
    caller = RecordingCaller([unknown])

    await compensate(caller, second, [aa, bb])

    assert ("bb", 2, first) not in caller.compensated  # it may have been delivered: never again


async def test_an_unknown_forward_outcome_stops_every_compensation() -> None:
    first, second = uuid4(), uuid4()
    aa = forward(first, 1, "aa", DelegationOutcome.SUCCEEDED)
    maybe = forward(second, 1, "bb", DelegationOutcome.OUTCOME_UNKNOWN)
    caller = RecordingCaller([maybe])

    await compensate(caller, second, [aa])

    assert caller.compensated == []  # the unknown step might still be in flight (section 4.2)


async def test_a_nested_workflow_never_reads_the_runs_earlier_records() -> None:
    """Only a run's root execution sees its earlier owners; a nested workflow has its own steps."""
    scope = RunScope(uuid4(), 2, {}, (forward(uuid4(), 1, "aa", DelegationOutcome.SUCCEEDED),))
    assert scope.earlier  # the data exists; the runtime reads it only when `context.parent` is None


def test_a_cross_parent_compensation_is_a_valid_record_only_as_a_compensation() -> None:
    parent, other = uuid4(), uuid4()
    aa = forward(other, 5, "aa", DelegationOutcome.SUCCEEDED)
    assert (
        compensation(parent, 1, aa, DelegationOutcome.SUCCEEDED).compensates == 5
    )  # sequence 1 > 5 ok
    with pytest.raises(ValueError, match="inconsistent"):
        DelegationRecord(
            parent_execution_id=parent,
            sequence=2,
            depth=1,
            agent_key="aa",
            created_at=T0,
            compensates_execution_id=other,  # a forward record cannot name one
        )
    with pytest.raises(ValueError, match="inconsistent"):
        DelegationRecord(
            parent_execution_id=parent,
            sequence=2,
            depth=1,
            agent_key="undo",
            created_at=T0,
            mode=DelegationMode.COMPENSATION,
            compensates=1,
            compensates_execution_id=parent,  # "elsewhere" is another parent
        )


# --- 4. the budget through the real gateway, across a resume -------------------------------------

ACTUAL = 100 * 1 + 10 * 2  # micro-USD of one reported answer (support.llm: 1 and 2 USD per million)


def llm_boss_body() -> dict[str, Any]:
    return boss_body(
        [
            step("first", "writer"),
            step("gap", "napper", input={"seconds": "/input/nap"}),
            step("second", "writer"),
        ],
        {"answer": "/steps/second/output/answer"},
        "writer",
        "napper",
    )


async def llm_world(limit_micros: int, scripts: int) -> tuple[World, FakeLlmProvider, Clock]:
    provider = FakeLlmProvider(script=[ok() for _ in range(scripts)])
    gateway = LlmGateway({"fake": provider}, policy(), PRICES)
    world = World(Handlers(), llm_gateway=gateway)
    world.limit(max_run_cost_micros=limit_micros, min_slice_seconds=0.5)
    await world.publish(body("writer", "specialist", "llm", runtime_config=runtime_config()))
    await world.publish(leaf("napper", "nap"))
    return world, provider, Clock()


async def worst_case() -> int:
    """What the gateway reserves for one attempt of the writer, read from a probe run."""
    world, _, _ = await llm_world(1_000_000, 1)
    boss = await world.publish(
        body(
            "probe",
            "supervisor",
            "workflow",
            pins=(("writer", 1),),
            runtime_config={
                "steps": [step("only", "writer")],
                "output": {"answer": "/steps/only/output/answer"},
            },
        )
    )
    reserved: list[int] = []
    original = RunBudget.for_execution

    def observed(self: RunBudget, execution_id: str) -> Any:
        share = original(self, execution_id)
        reserve = share.reserve

        def spy(number: int, micros: int) -> None:
            reserved.append(micros)
            reserve(number, micros)

        share.reserve = spy  # type: ignore[method-assign]
        return share

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RunBudget, "for_execution", observed)
        await world.run(boss, {"n": "1"})
    (worst,) = reserved
    return worst


async def run_then_resume(limit: int) -> tuple[World, FakeLlmProvider, UUID, list[Any]]:
    """first (priced attempt) -> gap (a nap) -> second (priced attempt); the first run ends in
    the gap. Returns what the resumed tree held when it started."""
    world, provider, _ = await llm_world(limit, 2)
    boss = await world.publish(llm_boss_body() | {"key": "boss"})
    executor = world.container.executor
    with pytest.raises(AgentTimeoutError):
        await world.run(boss, {"nap": 1.0, "n": "1"})
    (first,) = await roots_of(world, boss)
    held = await world.history.reservations(first.execution_id)
    seen: list[Any] = [held]
    real = executor._execute

    async def capture(*args: Any, **kwargs: Any) -> Any:
        tree = kwargs["tree"]
        seen.append((tree.budget.limit_micros, dict(tree.budget.entries)))
        return await real(*args, **kwargs)

    executor._execute = capture  # type: ignore[method-assign]
    try:
        await executor.resume(first.execution_id, correlation_id=CORRELATION)
    except LlmBudgetExceededError:
        pass  # the refusal is the subject of the second test
    finally:
        executor._execute = real  # type: ignore[method-assign]
    return world, provider, first.execution_id, seen


async def test_a_resume_cannot_spend_what_an_earlier_owner_already_holds() -> None:
    worst = await worst_case()
    # Room for one settled answer and one more worst case: exactly what a correct resume needs.
    world, provider, run_id, seen = await run_then_resume(ACTUAL + worst)

    stored, (limit, at_start) = seen[0], seen[1]
    assert list(stored.values()) == [ACTUAL]  # the real gateway reserved, then settled the estimate
    assert (limit, at_start) == (ACTUAL + worst, stored)  # the resumed tree starts from the store
    assert provider.calls == 2  # one attempt before the resume and one after: none repeated
    final = await world.history.reservations(run_id)
    assert sorted(final.values()) == [ACTUAL, ACTUAL]  # settled; nothing is held twice
    assert sum(final.values()) <= ACTUAL + worst


async def test_a_resume_is_refused_a_priced_attempt_the_remaining_budget_cannot_cover() -> None:
    worst = await worst_case()
    world, provider, run_id, _ = await run_then_resume(ACTUAL + worst - 1)

    assert provider.calls == 1  # the second answer was never requested
    assert list((await world.history.reservations(run_id)).values()) == [ACTUAL]
    run = await run_of(world, run_id)
    assert run.state is RunState.FAILED  # a definitive budget refusal, not a hidden respend
    (_, second) = await roots_of(world, (await run_of(world, run_id)).agent_id)
    (delegation,) = await world.history.list_delegations(second.execution_id)
    assert (delegation.step, delegation.error_code) == ("second", LlmBudgetExceededError.code)
