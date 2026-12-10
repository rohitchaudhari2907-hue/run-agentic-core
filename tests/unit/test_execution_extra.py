import pytest

from run_agentic.application.execute_agent import ExecuteAgentUseCase
from run_agentic.domain.agents import AgentDefinition, AgentInput, AgentResult, ExecutionContext
from run_agentic.domain.errors import AgentExecutionError, RunAgenticError


class _RaisesDomainError:
    async def execute(
        self, definition: AgentDefinition, agent_input: AgentInput, context: ExecutionContext
    ) -> AgentResult:
        raise AgentExecutionError("runtime-specific safe message")


async def test_domain_errors_from_runtime_pass_through_unchanged() -> None:
    context = ExecutionContext.create(correlation_id="cid-12345", timeout_seconds=5)
    definition = AgentDefinition(id="t", name="T", version="1", description="")
    with pytest.raises(RunAgenticError) as info:
        await ExecuteAgentUseCase(_RaisesDomainError()).execute(
            definition, AgentInput("x"), context
        )
    assert info.value.message == "runtime-specific safe message"
