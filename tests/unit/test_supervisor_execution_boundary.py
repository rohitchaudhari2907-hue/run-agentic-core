"""Without a delegation store no runtime is created for a supervisor and nothing is recorded."""

from dataclasses import replace
from uuid import uuid4

import pytest
from support.builders import NOW, make_agent, make_config, make_version

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.execute_registered_agent import ExecuteRegisteredAgentUseCase
from run_agentic.application.ports import AgentRuntime, RuntimeDescriptor
from run_agentic.domain.agent_registry import (
    Agent,
    AgentLifecycleStatus,
    AgentRef,
    AgentRole,
    AgentVersion,
)
from run_agentic.domain.agents import AgentInput, ExecutionContext
from run_agentic.domain.errors import OrchestrationUnavailableError
from run_agentic.domain.executions import ExecutionQuery
from run_agentic.domain.json_types import JsonObject
from run_agentic.infrastructure.in_memory_agent_repository import InMemoryAgentRepository
from run_agentic.infrastructure.in_memory_execution_history import (
    InMemoryExecutionHistory,
)
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter
from run_agentic.infrastructure.runtimes.workflow import WorkflowRuntimeProvider


class CountingProvider:
    def __init__(self, runtime_type: str) -> None:
        self.runtime_type = runtime_type
        self.created = 0

    def describe(self) -> RuntimeDescriptor:
        return RuntimeDescriptor(self.runtime_type, "counts", {})

    def validate_config(self, runtime_config: JsonObject) -> None:
        return None

    def create_runtime(self, agent: Agent, version: AgentVersion) -> AgentRuntime:
        self.created += 1
        raise AssertionError("a runtime was created for a supervisor")


@pytest.mark.parametrize("runtime_type", ["workflow", "python"])
async def test_no_runtime_and_no_record(runtime_type: str) -> None:
    repository = InMemoryAgentRepository()
    history = InMemoryExecutionHistory()
    provider = CountingProvider(runtime_type)
    agent = make_agent(
        "boss", runtime_type=runtime_type, role=AgentRole.SUPERVISOR, last_version_number=1
    )
    version = AgentVersion(
        version_id=uuid4(),
        agent_id=agent.agent_id,
        number=1,
        status=AgentLifecycleStatus.DRAFT,
        config=make_config(delegates=(AgentRef("lookup", 1),)),
        created_at=NOW,
        updated_at=NOW,
    )
    await repository.add_agent(agent, version)
    await repository.publish_version(agent.agent_id, 1, expected_revision=1, now=NOW)
    use_case = ExecuteRegisteredAgentUseCase(
        repository,
        AgentFactory([provider]),
        JsonSchemaValidatorAdapter(),
        default_timeout_seconds=5.0,
        history=history,
    )
    with pytest.raises(OrchestrationUnavailableError):
        await use_case.execute(agent.agent_id, None, {}, correlation_id="boundary-0001")
    assert provider.created == 0
    assert (await history.list(ExecutionQuery())).total == 0


async def test_a_workflow_without_a_delegator_runs_nothing() -> None:
    agent = make_agent("boss", runtime_type="workflow", role=AgentRole.SUPERVISOR)
    config = make_config(
        runtime_config={
            "steps": [{"id": "one", "delegate": "lookup", "input": {}}],
            "output": {},
        }
    )
    version = make_version(agent, 1)
    runtime = WorkflowRuntimeProvider().create_runtime(agent, replace(version, config=config))
    context = ExecutionContext.create(correlation_id="boundary-0002", timeout_seconds=1)
    with pytest.raises(OrchestrationUnavailableError):
        await runtime.execute(
            replace(version, config=config).definition(), AgentInput(data={}), context
        )
