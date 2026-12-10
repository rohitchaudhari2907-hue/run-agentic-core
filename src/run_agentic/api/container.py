"""Composition root for agent management: wires ports to adapters.

Trusted Python handlers and extra runtime providers are supplied by the *host application* when
it creates the app (``create_app(python_handlers=...)``). Both registries are frozen here, before
the first request, and nothing in the HTTP API can modify them.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.agent_registry import AgentRegistryService
from run_agentic.application.execute_registered_agent import ExecuteRegisteredAgentUseCase
from run_agentic.application.limits import PayloadLimits, SchemaLimits
from run_agentic.application.ports import AgentRepository, RuntimeProvider
from run_agentic.application.python_handlers import (
    PythonAgentHandler,
    PythonHandlerRegistry,
    build_frozen_registry,
)
from run_agentic.application.schema_cache import CompiledSchemaCache
from run_agentic.application.validation_executor import ValidationExecutor
from run_agentic.core.config import Settings
from run_agentic.infrastructure.in_memory_agent_repository import InMemoryAgentRepository
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter
from run_agentic.infrastructure.runtimes.mock_json import MockJsonRuntimeProvider
from run_agentic.infrastructure.runtimes.python_handler import PythonHandlerRuntimeProvider


@dataclass(frozen=True, slots=True)
class Container:
    repository: AgentRepository
    factory: AgentFactory
    registry: AgentRegistryService
    executor: ExecuteRegisteredAgentUseCase
    handler_registry: PythonHandlerRegistry
    validation_executor: ValidationExecutor

    def close(self) -> None:
        """Release background resources (called when the application stops)."""
        self.validation_executor.shutdown()


def build_container(
    settings: Settings,
    python_handlers: Mapping[str, PythonAgentHandler] | None = None,
    runtime_providers: Sequence[RuntimeProvider] = (),
) -> Container:
    repository = InMemoryAgentRepository()  # M3 swaps this for the PostgreSQL adapter
    validator = JsonSchemaValidatorAdapter(
        SchemaLimits(
            max_bytes=settings.max_schema_bytes,
            max_nodes=settings.max_schema_nodes,
            max_depth=settings.max_schema_depth,
            max_combinator_depth=settings.max_schema_combinator_depth,
            max_combinator_branches=settings.max_schema_combinator_branches,
        )
    )
    handler_registry = build_frozen_registry((python_handlers or {}).items())
    factory = AgentFactory(
        [
            MockJsonRuntimeProvider(),
            PythonHandlerRuntimeProvider(handler_registry),
            *runtime_providers,
        ]
    )
    registry = AgentRegistryService(
        repository,
        factory,
        validator,
        max_timeout_seconds=settings.execution_timeout_seconds,
    )
    validation_executor = ValidationExecutor(settings.max_concurrent_validations)
    executor = ExecuteRegisteredAgentUseCase(
        repository,
        factory,
        validator,
        default_timeout_seconds=settings.execution_timeout_seconds,
        payload_limits=PayloadLimits(
            max_bytes=settings.max_payload_bytes,
            max_depth=settings.max_payload_depth,
            max_nodes=settings.max_payload_nodes,
            max_validation_work=settings.max_validation_work,
        ),
        cache=CompiledSchemaCache(settings.compiled_schema_cache_size),
        validation_executor=validation_executor,
    )
    return Container(repository, factory, registry, executor, handler_registry, validation_executor)
