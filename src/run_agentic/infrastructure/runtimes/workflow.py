"""Runtime provider for declarative supervisor workflows (``workflow``).

M6 Phase 1 declares the runtime: configurations are validated, saved and published. Execution
arrives in Phase 2; until then the execution use case refuses every supervisor before anything is
recorded, and this provider refuses to create a runtime as well.
"""

from run_agentic.application.ports import AgentRuntime, RuntimeDescriptor
from run_agentic.domain.agent_registry import Agent, AgentConfig, AgentVersion
from run_agentic.domain.errors import (
    InvalidAgentConfigurationError,
    OrchestrationUnavailableError,
)
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.orchestration import (
    MAX_WORKFLOW_STEPS,
    WORKFLOW_RUNTIME_TYPE,
    parse_workflow,
    workflow_reference_issues,
)

_MAPPING = {"type": "object", "additionalProperties": {"type": "string"}}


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
                "Declarative supervisor workflow over pinned delegates. It can be registered and "
                "published; execution is not available yet."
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
        raise OrchestrationUnavailableError
