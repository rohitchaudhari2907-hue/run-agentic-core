import dataclasses

import pytest
from support.builders import make_agent, make_config, make_version
from support.handlers import ALL, echo

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.python_handlers import (
    HandlerRequest,
    HandlerResult,
    PythonHandlerRegistry,
    build_frozen_registry,
)
from run_agentic.domain.agent_registry import AgentVersion
from run_agentic.domain.agents import AgentInput, AgentResult, ExecutionContext
from run_agentic.domain.errors import (
    AgentOutputInvalidError,
    DuplicateRegistrationError,
    HandlerNotRegisteredError,
    InvalidAgentConfigurationError,
    RegistryFrozenError,
    UnsupportedRuntimeError,
)
from run_agentic.infrastructure.runtimes.mock_json import MockJsonRuntimeProvider
from run_agentic.infrastructure.runtimes.python_handler import PythonHandlerRuntimeProvider

# --- handler registry -------------------------------------------------------------------------


def test_register_get_and_keys() -> None:
    registry = PythonHandlerRegistry({"echo": echo})
    assert registry.get("echo") is echo
    assert registry.keys() == ("echo",)
    assert "echo" in registry
    assert "other" not in registry


def test_unknown_handler_rejected() -> None:
    with pytest.raises(HandlerNotRegisteredError):
        PythonHandlerRegistry().get("os.system")


@pytest.mark.parametrize(
    "key", ["", "A", "x", "os.system", "a/b", "pkg.mod:func", "has space", "é"]
)
def test_invalid_handler_keys_rejected(key: str) -> None:
    with pytest.raises(ValueError, match="Handler keys"):
        PythonHandlerRegistry().register(key, echo)


def test_duplicate_and_non_async_handlers_rejected() -> None:
    registry = PythonHandlerRegistry({"echo": echo})
    with pytest.raises(DuplicateRegistrationError):
        registry.register("echo", echo)

    def sync_handler(request: HandlerRequest) -> HandlerResult:
        return HandlerResult({})

    with pytest.raises(TypeError, match="async"):
        registry.register("sync-one", sync_handler)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="async"):
        registry.register("not-callable", "print")  # type: ignore[arg-type]


def test_registry_is_immutable_after_freeze() -> None:
    registry = build_frozen_registry({"echo": echo}.items())
    assert registry.is_frozen
    with pytest.raises(RegistryFrozenError):
        registry.register("another", echo)
    assert registry.keys() == ("echo",)


def test_callable_objects_are_accepted() -> None:
    registry = PythonHandlerRegistry()
    registry.register("counter", ALL["counter"])
    assert registry.keys() == ("counter",)


def test_handler_result_freezes_output() -> None:
    source = {"a": [1]}
    result = HandlerResult(source)
    source["a"].append(2)
    assert result.output == {"a": (1,)}


# --- factory and providers ----------------------------------------------------------------------


def _factory() -> AgentFactory:
    registry = build_frozen_registry(ALL.items())
    return AgentFactory([MockJsonRuntimeProvider(), PythonHandlerRuntimeProvider(registry)])


def test_factory_lists_and_describes_runtimes() -> None:
    factory = _factory()
    assert factory.supported_runtime_types() == ("mock", "python")
    described = {d.runtime_type: d for d in factory.describe()}
    assert "echo" in described["python"].details["handlers"]  # type: ignore[operator]
    assert described["mock"].runtime_config_schema["additionalProperties"] is False


def test_unsupported_runtime_rejected_with_standard_error() -> None:
    with pytest.raises(UnsupportedRuntimeError) as info:
        _factory().validate_runtime_config("openai", {})
    assert info.value.code == "UNSUPPORTED_RUNTIME"
    assert "mock, python" in info.value.message
    agent = make_agent(runtime_type="openai")
    with pytest.raises(UnsupportedRuntimeError):
        _factory().create_runtime(agent, make_version(agent, 1))


def test_duplicate_provider_registration_rejected() -> None:
    with pytest.raises(DuplicateRegistrationError):
        AgentFactory([MockJsonRuntimeProvider(), MockJsonRuntimeProvider()])


@pytest.mark.parametrize(
    "config", [{}, {"handler": 1}, {"handler": "echo", "module": "os"}, {"handler": "a.b:c"}]
)
def test_python_config_must_be_exactly_a_valid_handler_key(config: dict[str, object]) -> None:
    with pytest.raises(InvalidAgentConfigurationError):
        _factory().validate_runtime_config("python", config)  # type: ignore[arg-type]


def test_unregistered_handler_key_rejected() -> None:
    with pytest.raises(HandlerNotRegisteredError):
        _factory().validate_runtime_config("python", {"handler": "not-registered"})


def test_mock_provider_rejects_any_config() -> None:
    _factory().validate_runtime_config("mock", {})
    with pytest.raises(InvalidAgentConfigurationError):
        _factory().validate_runtime_config("mock", {"latency_ms": 5})  # type: ignore[arg-type]


def _context() -> ExecutionContext:
    return ExecutionContext.create(correlation_id="corr-12345678", timeout_seconds=5)


async def test_python_runtime_runs_registered_handler_with_request_context() -> None:
    agent = make_agent(runtime_type="python")
    version = _with_handler(make_version(agent, 2), "metadata-probe")
    runtime = _factory().create_runtime(agent, version)
    context = _context()
    result = await runtime.execute(version.definition(), AgentInput(data={"text": "x"}), context)
    assert result.data == {
        "text": context.execution_id,
        "correlation": "corr-12345678",
        "agent_key": agent.key,
    }


def _with_handler(version: AgentVersion, handler: str) -> AgentVersion:
    return dataclasses.replace(version, config=make_config(runtime_config={"handler": handler}))


@pytest.mark.parametrize("handler", ["raw-non-json", "wrong-type"])
async def test_python_runtime_rejects_invalid_handler_results(handler: str) -> None:
    agent = make_agent(runtime_type="python")
    version = _with_handler(make_version(agent, 1), handler)
    runtime = _factory().create_runtime(agent, version)
    with pytest.raises(AgentOutputInvalidError):
        await runtime.execute(version.definition(), AgentInput(data={"text": "x"}), _context())


async def test_runtimes_require_structured_input() -> None:
    agent = make_agent(runtime_type="python")
    version = _with_handler(make_version(agent, 1), "echo")
    for runtime in (
        _factory().create_runtime(agent, version),
        _factory().create_runtime(make_agent(), make_version(make_agent(), 1)),
    ):
        with pytest.raises(TypeError):
            await runtime.execute(version.definition(), AgentInput("legacy text"), _context())


async def test_mock_runtime_echoes_structured_input_immutably() -> None:
    agent = make_agent()
    version = make_version(agent, 1)
    runtime = _factory().create_runtime(agent, version)
    result = await runtime.execute(version.definition(), AgentInput(data={"a": [1]}), _context())
    assert isinstance(result, AgentResult)
    assert result.data == {"echo": {"a": (1,)}}
