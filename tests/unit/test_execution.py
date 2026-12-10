import asyncio
import dataclasses

import pytest

from run_agentic.application.execute_agent import ExecuteAgentUseCase
from run_agentic.domain.agents import (
    AgentDefinition,
    AgentInput,
    AgentResult,
    ExecutionContext,
    ExecutionStatus,
    TokenUsage,
)
from run_agentic.domain.errors import AgentExecutionError, AgentTimeoutError
from run_agentic.infrastructure.mock_runtime import MOCK_AGENT_DEFINITION, MockAgentRuntime

DEFINITION = AgentDefinition(id="t", name="T", version="1", description="")


def _context(timeout: float = 5.0, correlation_id: str = "cid-12345") -> ExecutionContext:
    return ExecutionContext.create(correlation_id=correlation_id, timeout_seconds=timeout)


class _Recorder:
    """Runtime that records every context it sees."""

    def __init__(self) -> None:
        self.contexts: list[ExecutionContext] = []

    async def execute(
        self, definition: AgentDefinition, agent_input: AgentInput, context: ExecutionContext
    ) -> AgentResult:
        self.contexts.append(context)
        await asyncio.sleep(0.01)
        return AgentResult(output=f"{context.execution_id}:{agent_input.message}")


class _Failing:
    async def execute(self, *_: object) -> AgentResult:
        raise RuntimeError("secret prompt text must not leak")


class _RaisesTimeout:
    async def execute(self, *_: object) -> AgentResult:
        raise TimeoutError("inner timeout, not our deadline")


class _Hanging:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False

    async def execute(self, *_: object) -> AgentResult:
        self.started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return AgentResult(output="unreachable")


async def test_mock_runtime_is_deterministic() -> None:
    runtime = MockAgentRuntime()
    first = await runtime.execute(MOCK_AGENT_DEFINITION, AgentInput("hi"), _context())
    second = await runtime.execute(MOCK_AGENT_DEFINITION, AgentInput("hi"), _context())
    assert first == second
    assert first.output == "Mock response: hi"
    assert first.status is ExecutionStatus.COMPLETED
    assert first.usage == TokenUsage(0, 0)
    assert first.usage.total_tokens == 0


def test_execution_ids_are_unique_and_independent_of_correlation_id() -> None:
    contexts = [_context(correlation_id="same-correlation") for _ in range(100)]
    assert len({c.execution_id for c in contexts}) == 100
    assert all(c.execution_id != c.correlation_id for c in contexts)


def test_context_is_immutable() -> None:
    context = ExecutionContext.create(
        correlation_id="cid-12345", timeout_seconds=1, metadata={"k": "v"}
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        context.execution_id = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        context.metadata["k"] = "changed"  # type: ignore[index]


def test_context_metadata_is_copied() -> None:
    source = {"k": "v"}
    context = ExecutionContext.create(
        correlation_id="cid-12345", timeout_seconds=1, metadata=source
    )
    source["k"] = "mutated"
    assert context.metadata["k"] == "v"


def test_context_deadline() -> None:
    assert 0 < _context(timeout=10).remaining_seconds() <= 10
    assert _context(timeout=0).remaining_seconds() == 0


async def test_use_case_returns_report() -> None:
    context = _context()
    report = await ExecuteAgentUseCase(MockAgentRuntime()).execute(
        MOCK_AGENT_DEFINITION, AgentInput("hello"), context
    )
    assert report.result.output == "Mock response: hello"
    assert report.context is context
    assert report.duration_ms >= 0


async def test_concurrent_executions_are_isolated() -> None:
    runtime = _Recorder()
    use_case = ExecuteAgentUseCase(runtime)
    contexts = [_context(correlation_id=f"correlation-{i}") for i in range(25)]
    reports = await asyncio.gather(
        *(use_case.execute(DEFINITION, AgentInput(str(i)), c) for i, c in enumerate(contexts))
    )
    for index, (context, report) in enumerate(zip(contexts, reports, strict=True)):
        assert report.result.output == f"{context.execution_id}:{index}"
        assert report.context.correlation_id == f"correlation-{index}"
    assert len({c.execution_id for c in runtime.contexts}) == 25


async def test_deadline_raises_agent_timeout() -> None:
    runtime = _Hanging()
    with pytest.raises(AgentTimeoutError) as info:
        await ExecuteAgentUseCase(runtime).execute(DEFINITION, AgentInput("x"), _context(0.05))
    assert info.value.code == "AGENT_TIMEOUT"
    assert runtime.cancelled  # the runtime was cancelled when the deadline expired


async def test_runtime_failure_is_normalised_without_leaking_message() -> None:
    with pytest.raises(AgentExecutionError) as info:
        await ExecuteAgentUseCase(_Failing()).execute(DEFINITION, AgentInput("x"), _context())
    assert "secret" not in info.value.message
    assert isinstance(info.value.__cause__, RuntimeError)


async def test_runtime_own_timeout_is_an_execution_error_not_a_deadline() -> None:
    with pytest.raises(AgentExecutionError):
        await ExecuteAgentUseCase(_RaisesTimeout()).execute(DEFINITION, AgentInput("x"), _context())


async def test_external_cancellation_propagates_to_runtime() -> None:
    runtime = _Hanging()
    task = asyncio.create_task(
        ExecuteAgentUseCase(runtime).execute(DEFINITION, AgentInput("x"), _context())
    )
    await runtime.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runtime.cancelled
