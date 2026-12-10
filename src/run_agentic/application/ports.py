"""Ports (interfaces) that infrastructure adapters implement."""

from typing import Protocol

from run_agentic.domain.agents import AgentDefinition, AgentInput, AgentResult, ExecutionContext


class AgentRuntime(Protocol):
    """Provider-independent, asynchronous agent execution contract.

    Implementations must be safe for concurrent use, must not keep per-execution state on
    ``self``, and must let ``asyncio.CancelledError`` propagate.
    """

    async def execute(
        self,
        definition: AgentDefinition,
        agent_input: AgentInput,
        context: ExecutionContext,
    ) -> AgentResult: ...
