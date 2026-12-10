"""Deterministic, offline agent runtime used for development and tests."""

import asyncio

from run_agentic.domain.agents import AgentDefinition, AgentInput, AgentResult, ExecutionContext

MOCK_AGENT_DEFINITION = AgentDefinition(
    id="mock",
    name="Mock Agent",
    version="1.0.0",
    description="Deterministic echo agent. Makes no network calls and uses no LLM.",
)


class MockAgentRuntime:
    """Echoes the input. Stateless, so safe for concurrent executions."""

    async def execute(
        self,
        definition: AgentDefinition,
        agent_input: AgentInput,
        context: ExecutionContext,
    ) -> AgentResult:
        await asyncio.sleep(0)  # yield to the event loop like a real runtime would
        return AgentResult(output=f"Mock response: {agent_input.message}")
