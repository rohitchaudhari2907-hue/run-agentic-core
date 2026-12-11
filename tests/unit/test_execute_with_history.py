"""Recording around registered-agent execution. Memory-backed and fake-backed; no PostgreSQL."""

import asyncio
import logging
from uuid import UUID

import pytest
from support.executions import S
from support.wiring import Stack, build_stack, python_command

from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentInputInvalidError,
    AgentNotFoundError,
    AgentTimeoutError,
    ExecutionHistoryCapacityError,
    PersistenceUnavailableError,
)
from run_agentic.domain.executions import ExecutionQuery
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory

CORR = "corr-12345678"


class FlakyHistory(InMemoryExecutionHistory):
    """In-memory history whose writes can be made to fail or hang."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_start: Exception | None = None
        self.fail_finish: Exception | None = None
        self.hang_finish = False

    async def record_started(self, record):  # type: ignore[no-untyped-def]
        if self.fail_start is not None:
            raise self.fail_start
        await super().record_started(record)

    async def record_finished(self, execution_id, outcome):  # type: ignore[no-untyped-def]
        if self.hang_finish:
            await asyncio.sleep(10)
        if self.fail_finish is not None:
            raise self.fail_finish
        return await super().record_finished(execution_id, outcome)


def stack_with(history: InMemoryExecutionHistory, **kwargs: object) -> Stack:
    return build_stack(history=history, **kwargs)  # type: ignore[arg-type]


async def only_record(history: InMemoryExecutionHistory):  # type: ignore[no-untyped-def]
    page = await history.list(ExecutionQuery())
    assert page.total == 1
    return page.items[0]


async def run(stack: Stack, agent_id: UUID, data: dict, **kwargs: object):
    return await stack.executor.execute(agent_id, None, data, correlation_id=CORR, **kwargs)


async def test_success_is_recorded_with_usage_and_exact_version() -> None:
    history = InMemoryExecutionHistory()
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command())
    report = await run(stack, agent_id, {"text": "hi"})
    record = await only_record(history)
    assert record.status is S.COMPLETED
    assert record.agent_id == agent_id
    assert record.version_number == 1
    assert record.correlation_id == CORR
    assert report.output["text"] == "hi"
    assert record.duration_ms is not None
    assert record.error_code is None


async def test_history_holds_no_input_or_output_data() -> None:
    history = InMemoryExecutionHistory()
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command())
    await run(stack, agent_id, {"text": "TOP-SECRET-PAYLOAD"})
    record = await only_record(history)
    assert "TOP-SECRET-PAYLOAD" not in repr(record)


async def test_start_record_failure_fails_closed_and_never_starts_the_runtime() -> None:
    from support.handlers import CALLS

    history = FlakyHistory()
    history.fail_start = ConnectionError("db password=hunter2 host=10.0.0.5")
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command())
    CALLS.clear()
    with pytest.raises(PersistenceUnavailableError) as excinfo:
        await run(stack, agent_id, {"text": "hi"})
    assert CALLS == []  # the agent was not started
    assert "hunter2" not in str(excinfo.value) + repr(excinfo.value.details)
    assert history.size == 0


async def test_start_record_capacity_failure_is_surfaced_without_running() -> None:
    from support.executions import make_record
    from support.handlers import CALLS

    from run_agentic.domain.agent_registry import utc_now

    history = InMemoryExecutionHistory(capacity=1)
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command())
    # Occupy the only slot with a live RUNNING record (inside its deadline, so not reconcilable).
    await history.record_started(make_record(started_at=utc_now(), deadline_seconds=3600))
    CALLS.clear()
    with pytest.raises(ExecutionHistoryCapacityError):
        await run(stack, agent_id, {"text": "hi"})
    assert CALLS == []  # the agent did not start


async def test_start_record_timeout_fails_closed() -> None:
    class Hung(FlakyHistory):
        async def record_started(self, record):  # type: ignore[no-untyped-def]
            await asyncio.sleep(10)

    stack = stack_with(Hung(), history_write_timeout_seconds=0.05)
    agent_id = await stack.publish_new(python_command())
    with pytest.raises(PersistenceUnavailableError):
        await run(stack, agent_id, {"text": "hi"})


async def test_terminal_write_failure_after_success_returns_the_result_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    history = FlakyHistory()
    history.fail_finish = ConnectionError("password=hunter2")
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command())
    with caplog.at_level(logging.WARNING):
        report = await run(stack, agent_id, {"text": "hi"})
    assert report.output["text"] == "hi"  # the caller's result is untouched
    record = await only_record(history)
    assert record.status is S.RUNNING  # reconciliation will mark it INTERRUPTED
    assert "could not be recorded" in caplog.text
    assert "hunter2" not in caplog.text


async def test_terminal_write_timeout_does_not_block_or_change_the_result() -> None:
    history = FlakyHistory()
    history.hang_finish = True
    stack = stack_with(history, history_write_timeout_seconds=0.05)
    agent_id = await stack.publish_new(python_command())
    report = await asyncio.wait_for(run(stack, agent_id, {"text": "hi"}), timeout=2)
    assert report.output["text"] == "hi"
    assert (await only_record(history)).status is S.RUNNING


async def test_terminal_write_failure_after_error_keeps_the_original_error() -> None:
    history = FlakyHistory()
    history.fail_finish = ConnectionError("x")
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "boom"}))
    with pytest.raises(AgentExecutionError):
        await run(stack, agent_id, {"text": "hi"})


async def test_handler_failure_is_recorded_failed_with_its_code() -> None:
    history = InMemoryExecutionHistory()
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "boom"}))
    with pytest.raises(AgentExecutionError):
        await run(stack, agent_id, {"text": "hi"})
    record = await only_record(history)
    assert record.status is S.FAILED
    assert record.error_code == "AGENT_EXECUTION_FAILED"
    assert record.usage is None


async def test_invalid_input_is_recorded_failed() -> None:
    history = InMemoryExecutionHistory()
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command())
    with pytest.raises(AgentInputInvalidError):
        await run(stack, agent_id, {"wrong": 1})
    record = await only_record(history)
    assert record.status is S.FAILED
    assert record.error_code == "AGENT_INPUT_INVALID"


async def test_timeout_is_recorded_timed_out() -> None:
    history = InMemoryExecutionHistory()
    stack = stack_with(history, default_timeout=0.2)
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "slow"}))
    with pytest.raises(AgentTimeoutError):
        await run(stack, agent_id, {"text": "hi"})
    record = await only_record(history)
    assert record.status is S.TIMED_OUT
    assert record.error_code == "AGENT_TIMEOUT"
    # one deadline for the whole request: the recorded duration is bounded by it, not doubled
    assert record.duration_ms is not None
    assert record.duration_ms < 1500


async def test_cancellation_is_recorded_and_propagates() -> None:
    history = InMemoryExecutionHistory()
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "slow"}))
    task = asyncio.create_task(run(stack, agent_id, {"text": "hi"}))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if history.running_count():
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await stack.executor.drain()
    record = await only_record(history)
    assert record.status is S.CANCELLED
    assert record.error_code == "EXECUTION_CANCELLED"


async def test_cancellation_during_the_terminal_write_still_finalises() -> None:
    history = InMemoryExecutionHistory()
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "slow"}))
    task = asyncio.create_task(run(stack, agent_id, {"text": "hi"}))
    for _ in range(200):
        if history.running_count():
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await stack.executor.drain()
    assert (await only_record(history)).status is not S.RUNNING


async def test_no_record_when_the_agent_cannot_be_resolved() -> None:
    history = InMemoryExecutionHistory()
    stack = stack_with(history)
    with pytest.raises(AgentNotFoundError):
        await run(stack, UUID(int=1), {"text": "hi"})
    assert history.size == 0


async def test_without_history_behaviour_is_unchanged() -> None:
    stack = build_stack()
    agent_id = await stack.publish_new(python_command())
    report = await run(stack, agent_id, {"text": "hi"})
    assert report.output["text"] == "hi"
    await stack.executor.drain()  # a no-op without history


async def test_unexpected_exception_in_history_start_becomes_unavailable() -> None:
    history = FlakyHistory()
    history.fail_start = RuntimeError("boom")
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command())
    with pytest.raises(PersistenceUnavailableError):
        await run(stack, agent_id, {"text": "hi"})


async def test_repeated_reconciliation_never_replays_the_agent() -> None:
    from datetime import timedelta

    from support.handlers import CALLS

    history = FlakyHistory()
    history.fail_finish = ConnectionError("x")
    stack = stack_with(history)
    agent_id = await stack.publish_new(python_command())
    CALLS.clear()
    await run(stack, agent_id, {"text": "hi"})
    calls_after_run = len(CALLS)
    assert await history.reconcile_stale(timedelta(seconds=-1_000_000_000)) in (0, 1)
    record = await only_record(history)
    assert len(CALLS) == calls_after_run == 1
    assert record.status in (S.RUNNING, S.INTERRUPTED)
