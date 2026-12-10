"""FastAPI dependency providers (the composition root for request handling)."""

from typing import Annotated

from fastapi import Depends, Request

from run_agentic.application.execute_agent import ExecuteAgentUseCase
from run_agentic.application.ports import AgentRuntime
from run_agentic.core.config import Settings
from run_agentic.domain.agents import AgentDefinition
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
