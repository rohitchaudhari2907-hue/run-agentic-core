"""The invocation core (M5 Phase 4): permissions, policy, record-before-dispatch, no retries.

``add-numbers`` is a real host-registered function, wired through ``create_app(python_tools=...)``
and called through an execution-scoped :class:`ToolInvoker`. Its ``calls`` counter proves exactly
how often the tool was reached. There is no HTTP way to invoke a tool.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from support.tools import (
    ADD_OUTPUT,
    ARGUMENT_SENTINEL,
    RESULT_SENTINEL,
    make_tool_config,
    start_execution,
)

from run_agentic.application.tool_invoker import ToolInvoker
from run_agentic.core.config import Settings
from run_agentic.domain.agents import ExecutionContext
from run_agentic.domain.errors import (
    PersistenceUnavailableError,
    RunAgenticError,
    ToolApprovalRequiredError,
    ToolInputInvalidError,
    ToolKindDisabledError,
    ToolLimitExceededError,
    ToolNotFoundError,
    ToolNotPermittedError,
    ToolOutcomeUnknownError,
    ToolOutputInvalidError,
    ToolTimeoutError,
    ToolUnavailableError,
)
from run_agentic.domain.json_types import thaw_json
from run_agentic.domain.tools import (
    InvocationOutcome,
    ToolInvocationRecord,
    ToolKind,
    ToolRef,
)
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory
from run_agentic.main import create_app

Outcome = InvocationOutcome


class AddNumbers:
    """The counting tool. ``behave`` replaces the answer to simulate a misbehaving function."""

    def __init__(self) -> None:
        self.calls = 0
        self.behave: Callable[[Any], Awaitable[object]] | None = None

    async def __call__(self, arguments: Any) -> object:
        self.calls += 1
        if self.behave is not None:
            return await self.behave(arguments)
        result: dict[str, Any] = {"sum": arguments["a"] + arguments["b"]}
        if "note" in arguments:
            result["note"] = arguments["note"]
        return result


class Harness:
    def __init__(self, **settings: Any) -> None:
        values: dict[str, Any] = {
            "tools_enabled_kinds": "python",
            "tools_min_invocation_seconds": 0.05,
            "environment": "test",
            "log_format": "console",
        }
        values.update(settings)
        self.tool = AddNumbers()
        app = create_app(
            Settings(_env_file=None, **values), python_tools={"add-numbers": self.tool}
        )
        self.container = app.state.container
        factory = self.container.tool_invokers
        assert factory is not None
        self.factory = factory
        records = factory.invocations
        assert isinstance(records, InMemoryExecutionHistory)
        self.records = records

    async def publish(self, key: str = "add-numbers", **config: Any) -> ToolRef:
        registry = self.container.tool_registry
        snapshot = await registry.register(key, ToolKind.PYTHON, make_tool_config(**config))
        await registry.publish(snapshot.tool.tool_id, 1, expected_revision=1)
        return ToolRef(key, 1)

    async def invoker(
        self, *pins: ToolRef, seconds: float = 5.0
    ) -> tuple[ToolInvoker, ExecutionContext]:
        context = ExecutionContext.create(correlation_id="test", timeout_seconds=seconds)
        await start_execution(self.factory.invocations, context.execution_id)
        return self.factory.create(context, pins), context

    async def log(self, context: ExecutionContext) -> tuple[ToolInvocationRecord, ...]:
        return await self.factory.invocations.list_calls(context.execution_id)


def summary(records: tuple[ToolInvocationRecord, ...]) -> list[tuple[Any, ...]]:
    return [(r.outcome, r.dispatched, r.error_code) for r in records]


# --- the successful path ------------------------------------------------------------------


async def test_a_valid_call_executes_add_numbers_exactly_once() -> None:
    harness = Harness()
    invoker, context = await harness.invoker(await harness.publish())
    result = await invoker.invoke("add-numbers", {"a": 2, "b": 3})
    assert harness.tool.calls == 1
    assert thaw_json(result.data) == {"sum": 5}
    assert result.trust == "untrusted"
    (record,) = await harness.log(context)
    assert (record.outcome, record.dispatched, record.error_code) == (Outcome.SUCCEEDED, True, None)
    assert (record.tool_key, record.tool_version, record.sequence) == ("add-numbers", 1, 1)
    assert record.argument_bytes is not None
    assert record.argument_bytes > 0
    assert record.result_bytes is not None
    assert record.result_bytes > 0


async def test_the_announcement_is_stored_before_the_tool_runs() -> None:
    harness = Harness()
    invoker, context = await harness.invoker(await harness.publish())
    seen: list[tuple[Any, ...]] = []

    async def look(_: Any) -> object:
        seen.extend((r.in_flight, r.sequence) for r in await harness.log(context))
        return {"sum": 1}

    harness.tool.behave = look
    await invoker.invoke("add-numbers", {"a": 1, "b": 0})
    assert seen == [(True, 1)]


async def test_concurrent_calls_get_distinct_sequence_numbers() -> None:
    harness = Harness()
    invoker, context = await harness.invoker(await harness.publish())
    await asyncio.gather(*(invoker.invoke("add-numbers", {"a": i, "b": 0}) for i in range(3)))
    assert [r.sequence for r in await harness.log(context)] == [1, 2, 3]
    assert harness.tool.calls == 3


# --- refused before dispatch: zero calls --------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [{"a": 1}, {"a": "1", "b": 2}, {"a": 1, "b": 2, "c": 3}, [1, 2], {"a": float("nan"), "b": 1}],
    ids=["missing", "wrong-type", "extra", "not-an-object", "not-json"],
)
async def test_invalid_arguments_call_the_tool_zero_times(arguments: Any) -> None:
    harness = Harness()
    invoker, context = await harness.invoker(await harness.publish())
    with pytest.raises(ToolInputInvalidError):
        await invoker.invoke("add-numbers", arguments)
    assert harness.tool.calls == 0
    assert summary(await harness.log(context)) == [
        (Outcome.NOT_DISPATCHED, False, "TOOL_INPUT_INVALID")
    ]


@pytest.mark.parametrize(
    ("settings", "config", "seconds", "error"),
    [
        ({"tools_enabled_kinds": ""}, {}, 5, ToolKindDisabledError),
        ({"tools_enabled_kinds": "rest,mcp"}, {}, 5, ToolKindDisabledError),
        ({}, {"requires_approval": True}, 5, ToolApprovalRequiredError),
        ({"tools_max_argument_bytes": 5}, {}, 5, ToolLimitExceededError),
        ({"tools_min_invocation_seconds": 2}, {}, 1, ToolTimeoutError),
        ({}, {}, 0, ToolTimeoutError),
    ],
    ids=["no-kinds", "other-kinds", "approval", "argument-size", "too-little-time", "expired"],
)
async def test_operator_policy_refusals_call_the_tool_zero_times(
    settings: dict[str, Any],
    config: dict[str, Any],
    seconds: float,
    error: type[RunAgenticError],
) -> None:
    harness = Harness(**settings)
    invoker, context = await harness.invoker(await harness.publish(**config), seconds=seconds)
    with pytest.raises(error):
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 0
    assert summary(await harness.log(context)) == [(Outcome.NOT_DISPATCHED, False, error.code)]


async def test_only_pinned_keys_are_permitted_whether_or_not_they_exist() -> None:
    harness = Harness()
    await harness.publish()
    invoker, context = await harness.invoker()  # this agent version pins nothing
    for key in ("add-numbers", "no-such-tool", f"not a key {ARGUMENT_SENTINEL}"):
        with pytest.raises(ToolNotPermittedError):
            await invoker.invoke(key, {"a": 1, "b": 2})
    assert harness.tool.calls == 0
    records = await harness.log(context)
    assert [r.tool_key for r in records] == ["add-numbers", "no-such-tool", "invalid-key"]
    assert {r.error_code for r in records} == {"TOOL_NOT_PERMITTED"}
    assert ARGUMENT_SENTINEL not in repr(records)


async def test_a_draft_or_missing_pinned_version_is_not_found() -> None:
    harness = Harness()
    registry = harness.container.tool_registry
    await registry.register("draft-tool", ToolKind.PYTHON, make_tool_config())
    invoker, _ = await harness.invoker(ToolRef("draft-tool", 1), ToolRef("ghost", 4))
    for key in ("draft-tool", "ghost"):
        with pytest.raises(ToolNotFoundError):
            await invoker.invoke(key, {"a": 1, "b": 2})
    assert harness.tool.calls == 0


async def test_a_function_that_is_no_longer_registered_is_unavailable() -> None:
    harness = Harness()
    pin = await harness.publish()
    harness.factory.python_tools = type(harness.factory.python_tools)()  # restarted without it
    invoker, context = await harness.invoker(pin)
    with pytest.raises(ToolUnavailableError):
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 0
    assert summary(await harness.log(context)) == [
        (Outcome.NOT_DISPATCHED, False, "TOOL_UNAVAILABLE")
    ]


async def test_the_per_execution_invocation_limit() -> None:
    harness = Harness(tools_max_invocations_per_execution=2)
    pin = await harness.publish()
    invoker, _ = await harness.invoker(pin)
    await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    with pytest.raises(ToolLimitExceededError):
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 2
    fresh, _ = await harness.invoker(pin)  # the bound is per execution
    await fresh.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 3


async def test_an_archived_version_stays_callable_under_current_operator_policy() -> None:
    harness = Harness()
    pin = await harness.publish()
    registry = harness.container.tool_registry
    tool_id = (await harness.factory.tools.find_version("add-numbers", 1))[0].tool_id
    await registry.archive_tool(tool_id, expected_tool_revision=2)
    invoker, _ = await harness.invoker(pin)
    assert thaw_json((await invoker.invoke("add-numbers", {"a": 1, "b": 2})).data) == {"sum": 3}
    harness.factory.policy = type(harness.factory.policy)()  # the operator switches tools off
    again, _ = await harness.invoker(pin)
    with pytest.raises(ToolKindDisabledError):
        await again.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 1


# --- failure to record before dispatch: fail closed ---------------------------------------


class Broken(InMemoryExecutionHistory):
    def __init__(self, *, fail: str, hang: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.hang = hang

    async def record_call_started(self, record: ToolInvocationRecord) -> bool:
        if self.fail == "start":
            if self.hang:
                await asyncio.Event().wait()
            raise PersistenceUnavailableError
        return await super().record_call_started(record)

    async def record_call_resolved(self, record: ToolInvocationRecord) -> None:
        if self.fail == "resolve":
            raise PersistenceUnavailableError
        await super().record_call_resolved(record)

    async def record_call_denied(self, record: ToolInvocationRecord) -> bool:
        if self.fail in ("start", "denial"):
            raise PersistenceUnavailableError
        return await super().record_call_denied(record)


@pytest.mark.parametrize("hang", [False, True], ids=["refused", "timed-out"])
async def test_if_the_call_cannot_be_recorded_the_tool_is_not_called(hang: bool) -> None:
    harness = Harness(execution_history_write_timeout_seconds=0.1)
    pin = await harness.publish()
    harness.factory.invocations = Broken(fail="start", hang=hang)
    invoker, _ = await harness.invoker(pin)
    with pytest.raises(PersistenceUnavailableError):
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 0


async def test_losing_a_denial_record_still_returns_the_denial() -> None:
    harness = Harness()
    pin = await harness.publish()
    harness.factory.invocations = Broken(fail="denial")
    invoker, _ = await harness.invoker(pin)
    with pytest.raises(ToolInputInvalidError):
        await invoker.invoke("add-numbers", {})
    assert harness.tool.calls == 0


async def test_an_unrecordable_success_fails_closed_and_stays_in_flight() -> None:
    harness = Harness()
    pin = await harness.publish()
    broken = Broken(fail="resolve")
    harness.factory.invocations = broken
    invoker, context = await harness.invoker(pin)
    with pytest.raises(PersistenceUnavailableError):
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 1
    (record,) = await broken.list_calls(context.execution_id)
    assert record.in_flight


# --- after dispatch -----------------------------------------------------------------------


async def _answer(value: object) -> object:
    return value


@pytest.mark.parametrize(
    "result",
    [
        {"total": 3},
        {"sum": "3"},
        [3],
        {"sum": float("inf")},
        {"sum": object()},
        {"sum": 3, "note": "x" * 2000},
    ],
    ids=["shape", "type", "array", "not-finite", "not-json", "too-large"],
)
async def test_invalid_output_is_detected_after_one_call_and_never_retried(result: object) -> None:
    harness = Harness(tools_max_result_bytes=1000)
    harness.tool.behave = lambda _: _answer(result)
    invoker, context = await harness.invoker(await harness.publish())
    with pytest.raises(ToolOutputInvalidError) as caught:
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 1
    assert caught.value.details == ()
    assert summary(await harness.log(context)) == [
        (Outcome.OUTPUT_INVALID, True, "TOOL_OUTPUT_INVALID")
    ]


async def test_a_raising_tool_is_an_unknown_outcome_and_its_message_is_dropped() -> None:
    harness = Harness()

    async def boom(_: Any) -> object:
        raise RuntimeError(RESULT_SENTINEL)

    harness.tool.behave = boom
    invoker, context = await harness.invoker(await harness.publish(side_effect="write"))
    with pytest.raises(ToolOutcomeUnknownError) as caught:
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 1
    assert RESULT_SENTINEL not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__
    records = await harness.log(context)
    assert summary(records) == [(Outcome.OUTCOME_UNKNOWN, True, "TOOL_OUTCOME_UNKNOWN")]
    assert RESULT_SENTINEL not in repr(records)


@pytest.mark.parametrize("swallow", [False, True], ids=["cooperative", "swallows-cancel"])
async def test_a_tool_that_exceeds_its_time_slice_is_an_unknown_outcome(swallow: bool) -> None:
    harness = Harness()
    cancelled: list[bool] = []

    async def slow(_: Any) -> object:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            if not swallow:
                raise
        return {"sum": 3}

    harness.tool.behave = slow
    invoker, context = await harness.invoker(await harness.publish(timeout_seconds=0.1))
    with pytest.raises(ToolOutcomeUnknownError):
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert (harness.tool.calls, cancelled) == (1, [True])
    assert summary(await harness.log(context)) == [
        (Outcome.OUTCOME_UNKNOWN, True, "TOOL_OUTCOME_UNKNOWN")
    ]


async def test_the_execution_deadline_bounds_the_call() -> None:
    harness = Harness()

    async def slow(_: Any) -> object:
        await asyncio.sleep(10)
        return {"sum": 3}

    harness.tool.behave = slow
    pin = await harness.publish(timeout_seconds=60)
    invoker, context = await harness.invoker(pin, seconds=0.4)
    with pytest.raises(ToolOutcomeUnknownError):
        await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert context.remaining_seconds() > 0  # the reserve was kept back


async def test_cancellation_propagates_and_records_an_unknown_outcome() -> None:
    harness = Harness()
    running = asyncio.Event()

    async def wait(_: Any) -> object:
        running.set()
        await asyncio.sleep(10)
        return {"sum": 3}

    harness.tool.behave = wait
    invoker, context = await harness.invoker(await harness.publish())
    task = asyncio.create_task(invoker.invoke("add-numbers", {"a": 1, "b": 2}))
    await running.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert harness.tool.calls == 1
    assert summary(await harness.log(context)) == [
        (Outcome.OUTCOME_UNKNOWN, True, "TOOL_OUTCOME_UNKNOWN")
    ]


# --- privacy ------------------------------------------------------------------------------


async def test_arguments_and_results_never_reach_logs_errors_or_records(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    harness = Harness()
    pin = await harness.publish(output_schema=ADD_OUTPUT)
    invoker, context = await harness.invoker(pin)
    await invoker.invoke("add-numbers", {"a": 1, "b": 2, "note": ARGUMENT_SENTINEL})
    errors: list[str] = []
    harness.tool.behave = lambda _: _answer({"sum": RESULT_SENTINEL})
    for arguments in (
        {"a": 1, "b": 2},
        {"a": ARGUMENT_SENTINEL, "b": 2},
        {"a": 1, "b": 2, ARGUMENT_SENTINEL: 1},
    ):
        try:
            await invoker.invoke("add-numbers", arguments)
        except RunAgenticError as exc:
            errors.append(f"{exc} {exc.details}")
    haystack = caplog.text + repr(await harness.log(context)) + "".join(errors)
    haystack += "".join(str(getattr(record, "__dict__", "")) for record in caplog.records)
    assert len(errors) == 3
    assert ARGUMENT_SENTINEL not in haystack
    assert RESULT_SENTINEL not in haystack


async def test_a_runaway_loop_cannot_grow_history_without_bound() -> None:
    harness = Harness(tools_max_invocations_per_execution=2)
    pin = await harness.publish()
    invoker, context = await harness.invoker(pin)
    for _ in range(30):
        with contextlib.suppress(ToolLimitExceededError):
            await invoker.invoke("add-numbers", {"a": 1, "b": 2})
    assert harness.tool.calls == 2
    assert len(await harness.log(context)) == 8  # four records per allowed call, no more
