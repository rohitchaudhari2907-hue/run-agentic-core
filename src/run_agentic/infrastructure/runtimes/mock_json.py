"""Structured-JSON mock runtime (``mock``). Deterministic, offline, no LLM and no network.

Distinct from the M1 ``MockAgentRuntime`` (plain-text echo behind ``/agents/mock/execute``), which
is unchanged. This runtime returns ``{"echo": <input object>}``.
"""

from run_agentic.application.ports import AgentRuntime, RuntimeDescriptor
from run_agentic.domain.agent_registry import Agent, AgentVersion
from run_agentic.domain.agents import AgentDefinition, AgentInput, AgentResult, ExecutionContext
from run_agentic.domain.errors import ErrorIssue, InvalidAgentConfigurationError
from run_agentic.domain.json_types import JsonObject


class MockJsonRuntime:
    """Stateless; safe for concurrent executions."""

    async def execute(
        self, definition: AgentDefinition, agent_input: AgentInput, context: ExecutionContext
    ) -> AgentResult:
        if agent_input.data is None:
            msg = "The mock JSON runtime requires structured input."
            raise TypeError(msg)
        return AgentResult(data={"echo": agent_input.data})


class MockJsonRuntimeProvider:
    runtime_type = "mock"

    def describe(self) -> RuntimeDescriptor:
        return RuntimeDescriptor(
            runtime_type=self.runtime_type,
            description="Deterministic echo runtime returning {'echo': <input>}. No LLM/network.",
            runtime_config_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        )

    def validate_config(self, runtime_config: JsonObject) -> None:
        if runtime_config:
            raise InvalidAgentConfigurationError(
                "The mock runtime accepts no configuration.",
                details=[
                    ErrorIssue((), "No configuration fields are supported.", "extra_forbidden")
                ],
            )

    def create_runtime(self, agent: Agent, version: AgentVersion) -> AgentRuntime:
        return MockJsonRuntime()
