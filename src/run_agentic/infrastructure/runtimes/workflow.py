"""Runtime provider for declarative supervisor workflows (``workflow``).

Steps run one after another (conditions, parallel groups and handoff come later). Each step
delegates through ``ExecutionContext.agents``, which enforces every limit and records the result;
this module only maps values: the workflow input and earlier step outputs into a step's input,
and step outputs into the supervisor's output, which the execution use case validates.
"""

from run_agentic.application.ports import AgentRuntime, RuntimeDescriptor
from run_agentic.domain.agent_registry import Agent, AgentConfig, AgentVersion
from run_agentic.domain.agents import (
    AgentDefinition,
    AgentInput,
    AgentResult,
    ExecutionContext,
)
from run_agentic.domain.errors import (
    AgentOutputInvalidError,
    DelegateInputInvalidError,
    ErrorIssue,
    InvalidAgentConfigurationError,
    OrchestrationUnavailableError,
)
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.orchestration import (
    MAX_WORKFLOW_STEPS,
    WORKFLOW_RUNTIME_TYPE,
    Workflow,
    parse_workflow,
    resolve_pointer,
    workflow_reference_issues,
)

_MAPPING = {"type": "object", "additionalProperties": {"type": "string"}}


class WorkflowRuntime:
    """Runs one published workflow. Holds no per-execution state."""

    def __init__(self, workflow: Workflow) -> None:
        self._workflow = workflow

    async def execute(
        self, definition: AgentDefinition, agent_input: AgentInput, context: ExecutionContext
    ) -> AgentResult:
        agents = context.agents
        if agents is None:  # nothing to delegate with: never pretend to have run
            raise OrchestrationUnavailableError
        steps: dict[str, object] = {}
        state: dict[str, object] = {"input": agent_input.data, "steps": steps}
        for step in self._workflow.steps:
            mapped: dict[str, object] = {}
            for name, pointer in step.input.items():
                found, value = resolve_pointer(state, pointer.text)
                if not found:  # never dispatch an input other than the declared one
                    issue = ErrorIssue((name,), "The mapped value is missing.", "missing")
                    await agents.refuse(
                        step.delegate,
                        DelegateInputInvalidError(details=[issue]),
                        step=step.step_id,
                    )
                mapped[name] = value
            output = await agents.invoke(step.delegate, mapped, step=step.step_id)
            steps[step.step_id] = {"output": output}
        result: dict[str, object] = {}
        for name, pointer in self._workflow.output.items():
            found, value = resolve_pointer(state, pointer.text)
            if not found:
                raise AgentOutputInvalidError
            result[name] = value
        return AgentResult(data=result)


class WorkflowRuntimeProvider:
    runtime_type = WORKFLOW_RUNTIME_TYPE

    def describe(self) -> RuntimeDescriptor:
        step = {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "delegate": {"type": "string"},
                "input": _MAPPING,
            },
            "required": ["id", "delegate", "input"],
            "additionalProperties": False,
        }
        return RuntimeDescriptor(
            runtime_type=self.runtime_type,
            description=(
                "Declarative supervisor workflow: sequential delegation to pinned agents. "
                "Execution needs the memory backend for now."
            ),
            runtime_config_schema={
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_WORKFLOW_STEPS,
                        "items": step,
                    },
                    "output": _MAPPING,
                },
                "required": ["steps", "output"],
                "additionalProperties": False,
            },
        )

    def validate_config(self, runtime_config: JsonObject) -> None:
        parse_workflow(runtime_config)

    def validate_for_publish(self, config: AgentConfig) -> None:
        issues = workflow_reference_issues(
            parse_workflow(config.runtime_config),
            frozenset(pin.key for pin in config.delegates),
        )
        if issues:
            raise InvalidAgentConfigurationError(details=issues)

    def create_runtime(self, agent: Agent, version: AgentVersion) -> AgentRuntime:
        return WorkflowRuntime(parse_workflow(version.config.runtime_config))
