"""Helpers to assemble the M2 application stack for tests."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from support.handlers import ALL

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.agent_registry import (
    AgentConfigInput,
    AgentRegistryService,
    RegisterAgentCommand,
)
from run_agentic.application.execute_registered_agent import ExecuteRegisteredAgentUseCase
from run_agentic.application.limits import PayloadLimits, SchemaLimits
from run_agentic.application.ports import AgentRepository
from run_agentic.application.python_handlers import build_frozen_registry
from run_agentic.domain.agent_registry import AgentRole
from run_agentic.infrastructure.in_memory_agent_repository import InMemoryAgentRepository
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter
from run_agentic.infrastructure.runtimes.mock_json import MockJsonRuntimeProvider
from run_agentic.infrastructure.runtimes.python_handler import PythonHandlerRuntimeProvider

TEXT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"text": {"type": "string", "maxLength": 50}},
    "required": ["text"],
    "additionalProperties": False,
}
OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}
ANY_OBJECT: dict[str, Any] = {"type": "object"}


def config_input(
    name: str = "Agent",
    *,
    input_schema: dict[str, Any] | None = None,
    output_schema: dict[str, Any] | None = None,
    runtime_config: dict[str, Any] | None = None,
    timeout_seconds: float | None = None,
) -> AgentConfigInput:
    return AgentConfigInput(
        display_name=name,
        description="desc",
        input_schema=input_schema or TEXT_SCHEMA,
        output_schema=output_schema or OUTPUT_SCHEMA,
        runtime_config=runtime_config if runtime_config is not None else {"handler": "echo"},
        timeout_seconds=timeout_seconds,
    )


def python_command(key: str = "echo-agent", **kwargs: Any) -> RegisterAgentCommand:
    return RegisterAgentCommand(
        key=key, runtime_type="python", role=AgentRole.STANDALONE, config=config_input(**kwargs)
    )


def mock_command(key: str = "mock-agent", **kwargs: Any) -> RegisterAgentCommand:
    kwargs.setdefault("runtime_config", {})
    kwargs.setdefault("input_schema", ANY_OBJECT)
    kwargs.setdefault("output_schema", ANY_OBJECT)
    return RegisterAgentCommand(
        key=key, runtime_type="mock", role=AgentRole.STANDALONE, config=config_input(**kwargs)
    )


@dataclass
class Stack:
    repository: AgentRepository
    factory: AgentFactory
    registry: AgentRegistryService
    executor: ExecuteRegisteredAgentUseCase

    async def publish_new(self, command: RegisterAgentCommand) -> UUID:
        snapshot = await self.registry.register(command)
        version = snapshot.versions[0]
        await self.registry.publish(snapshot.agent.agent_id, 1, expected_revision=version.revision)
        return snapshot.agent.agent_id


def build_stack(
    *,
    payload_limits: PayloadLimits | None = None,
    schema_limits: SchemaLimits | None = None,
    default_timeout: float = 5.0,
    handlers: dict[str, Any] | None = None,
    repository: AgentRepository | None = None,
    history: Any = None,
    history_write_timeout_seconds: float = 2.0,
) -> Stack:
    repository = repository or InMemoryAgentRepository()
    validator = JsonSchemaValidatorAdapter(schema_limits)
    registry_handlers = build_frozen_registry((handlers or ALL).items())
    factory = AgentFactory(
        [MockJsonRuntimeProvider(), PythonHandlerRuntimeProvider(registry_handlers)]
    )
    registry = AgentRegistryService(
        repository, factory, validator, max_timeout_seconds=default_timeout
    )
    executor = ExecuteRegisteredAgentUseCase(
        repository,
        factory,
        validator,
        default_timeout_seconds=default_timeout,
        payload_limits=payload_limits,
        history=history,
        history_write_timeout_seconds=history_write_timeout_seconds,
    )
    return Stack(repository, factory, registry, executor)
