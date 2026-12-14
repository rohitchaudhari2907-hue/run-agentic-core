"""FastAPI dependency providers (the composition root for request handling)."""

from typing import Annotated

from fastapi import Depends, Request

from run_agentic.api.container import Container
from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.agent_registry import AgentRegistryService
from run_agentic.application.execute_agent import ExecuteAgentUseCase
from run_agentic.application.execute_registered_agent import ExecuteRegisteredAgentUseCase
from run_agentic.application.execution_history import ExecutionHistoryService
from run_agentic.application.ports import AgentRuntime
from run_agentic.application.prompt_registry import PromptRegistryService
from run_agentic.application.readiness import ReadinessService
from run_agentic.application.tool_registry import ToolCatalog, ToolRegistryService
from run_agentic.core.config import Settings
from run_agentic.domain.agents import AgentDefinition
from run_agentic.domain.errors import (
    PromptRegistryUnavailableError,
    ToolRegistryUnavailableError,
)
from run_agentic.domain.tools import ToolKind
from run_agentic.infrastructure.mock_runtime import MOCK_AGENT_DEFINITION, MockAgentRuntime


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_agent_runtime() -> AgentRuntime:
    """The runtime used by the mock endpoint. Override in tests to inject other runtimes."""
    return MockAgentRuntime()


def get_mock_agent_definition() -> AgentDefinition:
    return MOCK_AGENT_DEFINITION


SettingsDep = Annotated[Settings, Depends(get_settings)]
MockAgentDefinitionDep = Annotated[AgentDefinition, Depends(get_mock_agent_definition)]


def get_execute_agent_use_case(
    runtime: Annotated[AgentRuntime, Depends(get_agent_runtime)],
) -> ExecuteAgentUseCase:
    return ExecuteAgentUseCase(runtime)


ExecuteAgentUseCaseDep = Annotated[ExecuteAgentUseCase, Depends(get_execute_agent_use_case)]


# --- M2 agent management ----------------------------------------------------------------------


def get_container(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


ContainerDep = Annotated[Container, Depends(get_container)]


def get_registry_service(container: ContainerDep) -> AgentRegistryService:
    return container.registry


def get_registered_executor(container: ContainerDep) -> ExecuteRegisteredAgentUseCase:
    return container.executor


def get_agent_factory(container: ContainerDep) -> AgentFactory:
    return container.factory


RegistryServiceDep = Annotated[AgentRegistryService, Depends(get_registry_service)]
RegisteredExecutorDep = Annotated[ExecuteRegisteredAgentUseCase, Depends(get_registered_executor)]
AgentFactoryDep = Annotated[AgentFactory, Depends(get_agent_factory)]


# --- M3 execution history and readiness -------------------------------------------------------


def get_execution_history_service(container: ContainerDep) -> ExecutionHistoryService:
    return container.history


def get_readiness_service(container: ContainerDep) -> ReadinessService:
    return container.readiness


ExecutionHistoryServiceDep = Annotated[
    ExecutionHistoryService, Depends(get_execution_history_service)
]
ReadinessServiceDep = Annotated[ReadinessService, Depends(get_readiness_service)]


# --- M5 prompt registry -----------------------------------------------------------------------


def get_prompt_registry(container: ContainerDep) -> PromptRegistryService:
    if container.prompt_registry is None:
        raise PromptRegistryUnavailableError
    return container.prompt_registry


PromptRegistryDep = Annotated[PromptRegistryService, Depends(get_prompt_registry)]


# --- M5 tool registry -------------------------------------------------------------------------


def get_tool_registry(container: ContainerDep) -> ToolRegistryService:
    if container.tool_registry is None:
        raise ToolRegistryUnavailableError
    return container.tool_registry


def get_tool_catalog(container: ContainerDep, settings: SettingsDep) -> ToolCatalog:
    """Operator policy and registered names; available with every storage backend."""
    enabled = sorted(settings.enabled_tool_kinds)
    handlers = container.python_tools.keys() if container.python_tools is not None else ()
    return ToolCatalog(
        enabled_kinds=tuple(ToolKind(kind) for kind in enabled),
        implemented_kinds=(ToolKind.PYTHON, ToolKind.REST, ToolKind.MCP),
        connections=tuple(sorted(container.tool_connections)),
        python_handlers=handlers,
    )


ToolRegistryDep = Annotated[ToolRegistryService, Depends(get_tool_registry)]
ToolCatalogDep = Annotated[ToolCatalog, Depends(get_tool_catalog)]
