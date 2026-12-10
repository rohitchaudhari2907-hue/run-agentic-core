import asyncio
import logging
import time
from typing import Any
from uuid import UUID, uuid4

import pytest
from support.handlers import ALL, SECRET
from support.wiring import Stack, build_stack, config_input, mock_command, python_command

from run_agentic.application.limits import PayloadLimits
from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.application.schema_cache import CompiledSchemaCache, SchemaKind
from run_agentic.domain.agent_registry import AgentLifecycleStatus
from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentInputInvalidError,
    AgentNotExecutableError,
    AgentNotFoundError,
    AgentOutputInvalidError,
    AgentTimeoutError,
    AgentVersionNotFoundError,
    PayloadTooLargeError,
    VersionNotExecutableError,
)
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter

CORR = "corr-12345678"


async def run(stack: Stack, agent_id: UUID, data: dict[str, Any], version: int | None = None):
    return await stack.executor.execute(agent_id, version, data, correlation_id=CORR)


@pytest.fixture
def stack() -> Stack:
    return build_stack()


async def _publish_version(stack: Stack, agent_id: UUID, number: int, handler: str) -> None:
    summary = await stack.registry.get_agent(agent_id)
    draft = await stack.registry.create_draft(
        agent_id, expected_agent_revision=summary.agent.revision
    )
    assert draft.number == number
    updated = await stack.registry.update_draft(
        agent_id,
        number,
        expected_revision=draft.revision,
        config=config_input(f"V{number}", runtime_config={"handler": handler}),
    )
    await stack.registry.publish(agent_id, number, expected_revision=updated.revision)


# --- selection --------------------------------------------------------------------------------


async def test_executes_default_published_version(stack: Stack) -> None:
    agent_id = await stack.publish_new(python_command())
    result = await run(stack, agent_id, {"text": "hi"})
    assert result.output == {"text": "hi"}
    assert (result.agent.agent_id, result.version.number) == (agent_id, 1)
    assert result.report.context.correlation_id == CORR
    assert result.report.definition.version == "1"
    assert result.duration_ms >= 0


async def test_default_and_explicit_version_and_archive_fallback(stack: Stack) -> None:
    agent_id = await stack.publish_new(python_command())
    await _publish_version(stack, agent_id, 2, "shout")
    default = await run(stack, agent_id, {"text": "hi"})
    assert (default.version.number, default.output) == (2, {"text": "HI", "v": 2})
    explicit = await run(stack, agent_id, {"text": "hi"}, version=1)
    assert (explicit.version.number, explicit.output) == (1, {"text": "hi"})

    v2 = await stack.registry.get_version(agent_id, 2)
    await stack.registry.archive_version(agent_id, 2, expected_revision=v2.revision)
    fallback = await run(stack, agent_id, {"text": "hi"})
    assert fallback.version.number == 1
    with pytest.raises(VersionNotExecutableError):
        await run(stack, agent_id, {"text": "hi"}, version=2)


async def test_non_executable_targets_are_rejected(stack: Stack) -> None:
    draft_only = (await stack.registry.register(python_command("draft-only"))).agent.agent_id
    with pytest.raises(AgentNotExecutableError):
        await run(stack, draft_only, {"text": "x"})
    with pytest.raises(VersionNotExecutableError):
        await run(stack, draft_only, {"text": "x"}, version=1)
    with pytest.raises(AgentNotFoundError):
        await run(stack, uuid4(), {"text": "x"})
    agent_id = await stack.publish_new(python_command())
    with pytest.raises(AgentVersionNotFoundError):
        await run(stack, agent_id, {"text": "x"}, version=9)

    summary = await stack.registry.get_agent(agent_id)
    await stack.registry.archive_agent(agent_id, expected_agent_revision=summary.agent.revision)
    with pytest.raises(AgentNotExecutableError):
        await run(stack, agent_id, {"text": "x"})
    with pytest.raises(AgentNotExecutableError):
        await run(stack, agent_id, {"text": "x"}, version=1)


async def test_mock_runtime_executes_with_structured_json(stack: Stack) -> None:
    agent_id = await stack.publish_new(mock_command())
    result = await run(stack, agent_id, {"a": [1, {"b": None}]})
    assert result.output == {"echo": {"a": (1, {"b": None})}}


async def test_execution_in_flight_keeps_its_snapshot_after_archival() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def gated(request: HandlerRequest) -> HandlerResult:
        started.set()
        await release.wait()
        return HandlerResult({"text": "finished"})

    stack = build_stack(handlers={**ALL, "gated": gated})
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "gated"}))
    task = asyncio.create_task(run(stack, agent_id, {"text": "x"}))
    await started.wait()
    summary = await stack.registry.get_agent(agent_id)
    await stack.registry.archive_agent(agent_id, expected_agent_revision=summary.agent.revision)
    release.set()
    assert (await task).output == {"text": "finished"}
    with pytest.raises(AgentNotExecutableError):
        await run(stack, agent_id, {"text": "x"})


# --- input validation -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [{}, {"text": 5}, {"text": "x", "extra": 1}, {"text": "x" * 51}, {"text": None}],
)
async def test_invalid_input_rejected_before_execution(stack: Stack, data: dict[str, Any]) -> None:
    agent_id = await stack.publish_new(python_command())
    calls_before = len(ALL_CALLS())
    with pytest.raises(AgentInputInvalidError) as info:
        await run(stack, agent_id, data)
    assert info.value.details
    assert len(ALL_CALLS()) == calls_before  # runtime never ran


def ALL_CALLS() -> list[HandlerRequest]:
    from support.handlers import CALLS

    return CALLS


async def test_input_errors_never_contain_submitted_values(stack: Stack) -> None:
    agent_id = await stack.publish_new(python_command())
    with pytest.raises(AgentInputInvalidError) as info:
        await run(stack, agent_id, {"text": 1, SECRET: SECRET, "x": {SECRET: [SECRET]}})
    assert SECRET not in repr(info.value.details)
    assert SECRET not in info.value.message


async def test_non_json_and_non_finite_input_rejected(stack: Stack) -> None:
    agent_id = await stack.publish_new(mock_command())
    for bad in ({"a": float("nan")}, {"a": object()}, {1: "x"}):
        with pytest.raises(AgentInputInvalidError):
            await run(stack, agent_id, bad)  # type: ignore[arg-type]


async def test_payload_limits_enforced_for_input() -> None:
    stack = build_stack(payload_limits=PayloadLimits(max_bytes=100, max_depth=4, max_nodes=20))
    agent_id = await stack.publish_new(mock_command())
    for data in (
        {"a": "x" * 200},  # bytes
        {"a": [[[[[1]]]]]},  # depth
        {"a": list(range(30))},  # nodes
    ):
        with pytest.raises(PayloadTooLargeError):
            await run(stack, agent_id, data)
    assert (await run(stack, agent_id, {"a": 1})).output == {"echo": {"a": 1}}


async def test_validation_work_budget_rejects_oversized_workloads() -> None:
    stack = build_stack(payload_limits=PayloadLimits(max_validation_work=5))
    agent_id = await stack.publish_new(python_command())
    with pytest.raises(PayloadTooLargeError):
        await run(stack, agent_id, {"text": "hi"})


# --- output validation ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "handler", ["bad-output", "secret-output", "huge-output", "wrong-type", "raw-non-json"]
)
async def test_invalid_output_is_a_sanitized_server_failure(stack: Stack, handler: str) -> None:
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": handler}))
    with pytest.raises(AgentOutputInvalidError) as info:
        await run(stack, agent_id, {"text": "hi"})
    assert info.value.details == ()
    assert SECRET not in info.value.message


async def test_runtime_returning_legacy_text_output_is_rejected() -> None:
    class LegacyProvider:
        runtime_type = "legacy"

        def describe(self):
            raise NotImplementedError

        def validate_config(self, runtime_config: Any) -> None: ...

        def create_runtime(self, agent: Any, version: Any) -> Any:
            class Runtime:
                async def execute(self, *_: Any) -> Any:
                    from run_agentic.domain.agents import AgentResult

                    return AgentResult(output="plain text")

            return Runtime()

    from run_agentic.application.agent_factory import AgentFactory

    stack = build_stack()
    stack.executor._factory = AgentFactory([LegacyProvider()])
    stack.registry._factory = stack.executor._factory
    from run_agentic.application.agent_registry import RegisterAgentCommand
    from run_agentic.domain.agent_registry import AgentRole

    snapshot = await stack.registry.register(
        RegisterAgentCommand("legacy-agent", "legacy", AgentRole.STANDALONE, config_input())
    )
    await stack.registry.publish(
        snapshot.agent.agent_id, 1, expected_revision=snapshot.versions[0].revision
    )
    with pytest.raises(AgentOutputInvalidError):
        await run(stack, snapshot.agent.agent_id, {"text": "x"})


# --- failures, logging, timeout, cancellation -------------------------------------------------


async def test_handler_exceptions_are_sanitized_and_not_logged(
    stack: Stack, caplog: pytest.LogCaptureFixture
) -> None:
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "boom"}))
    with caplog.at_level(logging.INFO), pytest.raises(AgentExecutionError) as info:
        await run(stack, agent_id, {"text": "hi"})
    assert SECRET not in info.value.message
    assert SECRET not in caplog.text
    assert "hi" not in " ".join(r.getMessage() for r in caplog.records)


async def test_timeout_from_agent_configuration() -> None:
    stack = build_stack()
    agent_id = await stack.publish_new(
        python_command(runtime_config={"handler": "slow"}, timeout_seconds=0.05)
    )
    started = time.monotonic()
    with pytest.raises(AgentTimeoutError):
        await run(stack, agent_id, {"text": "hi"})
    assert time.monotonic() - started < 2


async def test_global_timeout_caps_execution() -> None:
    stack = build_stack(default_timeout=0.05)
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "slow"}))
    with pytest.raises(AgentTimeoutError):
        await run(stack, agent_id, {"text": "hi"})


async def test_deadline_covers_input_validation_stage() -> None:
    """A slow validation stage consumes the same deadline; the runtime is never started."""

    class SlowCompiled:
        node_count = 50_000  # forces the worker-thread path

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def validate(self, instance: Any) -> Any:
            time.sleep(0.4)
            return self._inner.validate(instance)

    class SlowValidator(JsonSchemaValidatorAdapter):
        def compile_schema(self, schema: Any) -> Any:
            return SlowCompiled(super().compile_schema(schema))

    stack = build_stack(default_timeout=0.1)
    agent_id = await stack.publish_new(python_command())
    stack.executor._schema_validator = SlowValidator()
    before = len(ALL_CALLS())
    started = time.monotonic()
    with pytest.raises(AgentTimeoutError):
        await run(stack, agent_id, {"text": "hi"})
    assert time.monotonic() - started < 0.35  # the awaiting task was released at the deadline
    assert len(ALL_CALLS()) == before


async def test_cancellation_propagates(stack: Stack) -> None:
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "slow"}))
    task = asyncio.create_task(run(stack, agent_id, {"text": "hi"}))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# --- isolation and metadata -------------------------------------------------------------------


async def test_concurrent_executions_are_isolated(stack: Stack) -> None:
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "metadata-probe"}))
    echo_id = await stack.publish_new(python_command("echo-two"))
    results = await asyncio.gather(
        *(run(stack, echo_id, {"text": f"msg-{i}"}) for i in range(100)),
        *(run(stack, agent_id, {"text": "x"}) for _ in range(20)),
    )
    for index, result in enumerate(results[:100]):
        assert result.output == {"text": f"msg-{index}"}
    contexts = {r.report.context.execution_id for r in results}
    assert len(contexts) == 120
    probes = results[100:]
    assert all(r.output["text"] == r.report.context.execution_id for r in probes)


async def test_context_metadata_is_immutable_and_per_execution(stack: Stack) -> None:
    agent_id = await stack.publish_new(mock_command())
    first = await run(stack, agent_id, {"a": 1})
    second = await run(stack, agent_id, {"a": 2})
    assert first.report.context.metadata["agent_key"] == "mock-agent"
    with pytest.raises(TypeError):
        first.report.context.metadata["agent_key"] = "x"  # type: ignore[index]
    assert first.report.context is not second.report.context


async def test_outputs_and_inputs_are_deeply_immutable(stack: Stack) -> None:
    agent_id = await stack.publish_new(mock_command())
    payload = {"a": {"b": [1, 2]}}
    result = await run(stack, agent_id, payload)
    payload["a"]["b"].append(3)
    assert result.output["echo"]["a"]["b"] == (1, 2)  # type: ignore[index]
    with pytest.raises(TypeError):
        result.output["echo"]["a"]["b"] = ()  # type: ignore[index]


# --- compiled schema cache --------------------------------------------------------------------


async def test_compiled_schemas_cached_per_published_version_and_kind() -> None:
    compiles = 0

    class Counting(JsonSchemaValidatorAdapter):
        def compile_schema(self, schema: Any) -> Any:
            nonlocal compiles
            compiles += 1
            return super().compile_schema(schema)

    stack = build_stack()
    agent_id = await stack.publish_new(python_command())
    stack.executor._schema_validator = Counting()
    compiles = 0
    for _ in range(5):
        await run(stack, agent_id, {"text": "hi"})
    assert compiles == 2  # one input + one output validator, then reused

    await _publish_version(stack, agent_id, 2, "shout")
    for _ in range(3):
        await run(stack, agent_id, {"text": "hi"}, version=2)
    assert compiles == 4  # new version, new validators


def test_cache_is_bounded_lru_and_distinguishes_kinds() -> None:
    cache = CompiledSchemaCache(max_entries=2)
    made: list[str] = []

    def make(name: str):
        def build() -> Any:
            made.append(name)
            return name

        return build

    first, second, third = uuid4(), uuid4(), uuid4()
    assert cache.get_or_compile(first, SchemaKind.INPUT, make("a-in")) == "a-in"
    assert cache.get_or_compile(first, SchemaKind.OUTPUT, make("a-out")) == "a-out"
    assert cache.get_or_compile(first, SchemaKind.INPUT, make("again")) == "a-in"  # hit
    cache.get_or_compile(second, SchemaKind.INPUT, make("b-in"))  # evicts a-out (LRU)
    assert len(cache) == 2
    assert cache.get_or_compile(first, SchemaKind.OUTPUT, make("a-out-2")) == "a-out-2"
    cache.get_or_compile(third, SchemaKind.INPUT, make("c-in"))
    assert len(cache) == 2
    with pytest.raises(ValueError, match="at least 1"):
        CompiledSchemaCache(0)


async def test_draft_schemas_are_never_cached(stack: Stack) -> None:
    snapshot = await stack.registry.register(python_command())
    assert len(stack.executor._cache) == 0
    assert snapshot.versions[0].status is AgentLifecycleStatus.DRAFT


async def test_unexpected_timeout_error_that_is_not_the_deadline_is_a_generic_failure() -> None:
    class RaisingValidator(JsonSchemaValidatorAdapter):
        def compile_schema(self, schema: Any) -> Any:
            compiled = super().compile_schema(schema)

            class Raising:
                node_count = compiled.node_count

                def validate(self, instance: Any) -> Any:
                    raise TimeoutError

            return Raising()

    stack = build_stack()
    agent_id = await stack.publish_new(python_command())
    stack.executor._schema_validator = RaisingValidator()
    with pytest.raises(AgentExecutionError):
        await run(stack, agent_id, {"text": "hi"})


async def test_runtime_does_not_start_when_inline_validation_exhausts_the_deadline() -> None:
    """Small validations run inline (no await point); the deadline must still be honoured."""

    class SlowInline:
        node_count = 1  # below the offload threshold, so validate() runs on the event loop

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def validate(self, instance: Any) -> Any:
            time.sleep(0.2)
            return self._inner.validate(instance)

    class SlowValidator(JsonSchemaValidatorAdapter):
        def compile_schema(self, schema: Any) -> Any:
            return SlowInline(super().compile_schema(schema))

    stack = build_stack(default_timeout=0.05)
    agent_id = await stack.publish_new(python_command())
    stack.executor._schema_validator = SlowValidator()
    before = len(ALL_CALLS())
    with pytest.raises(AgentTimeoutError):
        await run(stack, agent_id, {"text": "hi"})
    assert len(ALL_CALLS()) == before  # the handler never started


async def test_output_is_not_validated_or_returned_after_the_deadline() -> None:
    stack = build_stack(default_timeout=0.05)
    agent_id = await stack.publish_new(python_command(runtime_config={"handler": "blocking"}))
    with pytest.raises(AgentTimeoutError):
        await run(stack, agent_id, {"text": "hi"})


async def test_deadline_covers_waiting_for_validation_capacity() -> None:
    from run_agentic.application.validation_executor import ValidationExecutor

    class BigCompiled:
        node_count = 50_000  # forces the worker pool

        def validate(self, instance: Any) -> Any:
            return ()

    class BigValidator(JsonSchemaValidatorAdapter):
        def compile_schema(self, schema: Any) -> Any:
            return BigCompiled()

    stack = build_stack(default_timeout=0.1)
    agent_id = await stack.publish_new(python_command())
    pool = ValidationExecutor(1)
    stack.executor._validation_executor = pool
    stack.executor._schema_validator = BigValidator()
    release = __import__("threading").Event()
    holder = asyncio.create_task(pool.run(release.wait, 5))  # occupies the only slot
    await asyncio.sleep(0.05)
    before = len(ALL_CALLS())
    started = time.monotonic()
    with pytest.raises(AgentTimeoutError):
        await run(stack, agent_id, {"text": "hi"})
    assert time.monotonic() - started < 0.5
    assert len(ALL_CALLS()) == before
    assert pool.in_flight == 1  # the abandoned wait did not consume or leak capacity
    release.set()
    await holder
    pool.shutdown()


async def test_draft_versions_cannot_execute_so_their_schemas_are_never_cached(
    stack: Stack,
) -> None:
    snapshot = await stack.registry.register(python_command())
    agent_id = snapshot.agent.agent_id
    with pytest.raises(VersionNotExecutableError):
        await run(stack, agent_id, {"text": "x"}, version=1)
    with pytest.raises(AgentNotExecutableError):
        await run(stack, agent_id, {"text": "x"})
    await stack.registry.update_draft(
        agent_id, 1, expected_revision=1, config=config_input("Edited")
    )
    assert len(stack.executor._cache) == 0
