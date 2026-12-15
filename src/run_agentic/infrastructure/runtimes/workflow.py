"""Runtime provider for declarative supervisor workflows (``workflow``).

A workflow is a list of delegation steps: sequential steps, conditional steps (``when``),
parallel groups and one terminal handoff. Every delegation goes through ``ExecutionContext.agents``,
which enforces every limit and records the result; this module only maps values (the workflow
input and earlier step outputs into a step's input and into the supervisor's output), decides which
steps run, and schedules the branches of a group. The execution use case validates the result.

Parallel groups (specification 006, section 4.1): at most the run's parallel limit of branches run
at once; once one has failed no new branch is started; branches already started are not cancelled
but are bounded by the execution deadline; the group then fails with the first failure in
declaration order. Outputs are merged in declaration order, whatever the finishing order.
"""

import asyncio
from collections import deque
from collections.abc import Mapping

from run_agentic.application.ports import AgentRuntime, RuntimeDescriptor
from run_agentic.domain.agent_registry import Agent, AgentConfig, AgentVersion
from run_agentic.domain.agents import (
    AgentCaller,
    AgentDefinition,
    AgentInput,
    AgentResult,
    ExecutionContext,
)
from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentOutputInvalidError,
    DelegateInputInvalidError,
    ErrorIssue,
    InvalidAgentConfigurationError,
    OrchestrationUnavailableError,
)
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.orchestration import (
    MAX_PARALLEL_BRANCHES,
    MAX_WORKFLOW_STEPS,
    WORKFLOW_RUNTIME_TYPE,
    Condition,
    ConditionOp,
    OutputSource,
    ParallelGroup,
    Workflow,
    WorkflowStep,
    parse_workflow,
    resolve_pointer,
    workflow_reference_issues,
)

_MAPPING = {"type": "object", "additionalProperties": {"type": "string"}}
_FIRST_OF = {
    "type": "object",
    "properties": {"first_of": {"type": "array", "items": {"type": "string"}}},
    "required": ["first_of"],
    "additionalProperties": False,
}


def holds(condition: Condition, state: object) -> bool:
    """Evaluate a condition. No expression language: one comparison with a literal, or a test."""
    found, value = resolve_pointer(state, condition.pointer.text)
    match condition.op:
        case ConditionOp.EXISTS:
            return found
        case ConditionOp.EQUALS:
            return found and _same(value, condition.literal)
        case _:
            return not (found and _same(value, condition.literal))


def _same(value: object, literal: object) -> bool:
    # True == 1 in Python; a workflow comparing a boolean with a number must not match.
    return type(value) is type(literal) and value == literal


class WorkflowRuntime:
    """Runs one published workflow. Holds no per-execution state."""

    def __init__(self, workflow: Workflow) -> None:
        self._workflow = workflow

    async def execute(
        self, definition: AgentDefinition, agent_input: AgentInput, context: ExecutionContext
    ) -> AgentResult:
        agents = context.agents
        if agents is None or context.tree is None:  # nothing to delegate with
            raise OrchestrationUnavailableError
        steps: dict[str, object] = {}
        state: dict[str, object] = {"input": agent_input.data, "steps": steps}
        for item in self._workflow.items:
            if isinstance(item, ParallelGroup):
                await self._group(item, state, steps, agents, context.tree.max_parallel)
                continue
            if item.handoff:  # terminal: the delegate's output is the supervisor's output
                output = await self._dispatch(
                    agents, item, await self._prepare(agents, item, state)
                )
                return AgentResult(data=output)
            if item.when is not None and not holds(item.when, state):
                continue  # skipped: no delegation, no output
            mapped = await self._prepare(agents, item, state)
            steps[item.step_id] = {"output": await self._dispatch(agents, item, mapped)}
        return AgentResult(data=await self._output(state))

    async def _prepare(
        self, agents: AgentCaller, step: WorkflowStep, state: Mapping[str, object]
    ) -> dict[str, object]:
        mapped: dict[str, object] = {}
        for name, pointer in step.input.items():
            found, value = resolve_pointer(state, pointer.text)
            if not found:  # never dispatch an input other than the declared one
                issue = ErrorIssue((name,), "The mapped value is missing.", "missing")
                await agents.refuse(
                    step.delegate, DelegateInputInvalidError(details=[issue]), step=step.step_id
                )
            mapped[name] = value
        return mapped

    @staticmethod
    async def _dispatch(
        agents: AgentCaller, step: WorkflowStep, mapped: Mapping[str, object]
    ) -> JsonObject:
        return await agents.invoke(step.delegate, mapped, step=step.step_id)

    async def _group(
        self,
        group: ParallelGroup,
        state: dict[str, object],
        steps: dict[str, object],
        agents: AgentCaller,
        limit: int,
    ) -> None:
        # Branches read the state as it was before the group: never a sibling's output.
        before = {"input": state["input"], "steps": dict(steps)}
        queue: deque[tuple[int, WorkflowStep, dict[str, object]]] = deque()
        for number, branch in enumerate(group.branches):
            if branch.when is not None and not holds(branch.when, before):
                continue
            queue.append((number, branch, await self._prepare(agents, branch, before)))
        outcomes: dict[int, JsonObject | BaseException] = {}
        running: dict[asyncio.Task[JsonObject], int] = {}
        failed = False
        try:
            while queue or running:
                while queue and not failed and len(running) < limit:
                    number, branch, mapped = queue.popleft()
                    task = asyncio.get_running_loop().create_task(
                        self._dispatch(agents, branch, mapped)
                    )
                    running[task] = number
                if not running:
                    break
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    number = running.pop(task)
                    if task.cancelled():
                        outcomes[number] = AgentExecutionError()
                    elif (error := task.exception()) is not None:
                        outcomes[number] = error
                    else:
                        outcomes[number] = task.result()
                    failed = failed or isinstance(outcomes[number], BaseException)
        finally:  # the run was cancelled or timed out: nothing may outlive its parent
            for task in running:
                task.cancel()
            if running:
                await asyncio.wait(running)
        for number in sorted(outcomes):
            outcome = outcomes[number]
            if isinstance(outcome, BaseException):
                raise outcome  # the first failure in declaration order
        for number, branch in enumerate(group.branches):  # declaration order, not finishing order
            if number in outcomes:
                steps[branch.step_id] = {"output": outcomes[number]}

    async def _output(self, state: Mapping[str, object]) -> dict[str, object]:
        result: dict[str, object] = {}
        for name, source in self._workflow.output.items():
            found, value = self._source(source, state)
            if not found:
                raise AgentOutputInvalidError
            result[name] = value
        return result

    @staticmethod
    def _source(source: OutputSource, state: Mapping[str, object]) -> tuple[bool, object]:
        for pointer in source.pointers:
            found, value = resolve_pointer(state, pointer.text)
            if found:
                return True, value
        return False, None


class WorkflowRuntimeProvider:
    runtime_type = WORKFLOW_RUNTIME_TYPE

    def describe(self) -> RuntimeDescriptor:
        base = {"id": {"type": "string"}, "input": _MAPPING}
        condition = {
            "type": "object",
            "description": (
                "One of {'equals': [pointer, literal]}, {'not_equals': [pointer, literal]} "
                "or {'exists': pointer}."
            ),
        }
        delegate = {
            "type": "object",
            "properties": {**base, "delegate": {"type": "string"}, "when": condition},
            "required": ["id", "delegate", "input"],
            "additionalProperties": False,
        }
        handoff = {
            "type": "object",
            "properties": {**base, "handoff": {"type": "string"}},
            "required": ["id", "handoff", "input"],
            "additionalProperties": False,
        }
        group = {
            "type": "object",
            "properties": {
                "parallel": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": MAX_PARALLEL_BRANCHES,
                    "items": delegate,
                }
            },
            "required": ["parallel"],
            "additionalProperties": False,
        }
        return RuntimeDescriptor(
            runtime_type=self.runtime_type,
            description=(
                "Declarative supervisor workflow: sequential, conditional and parallel "
                "delegation to pinned agents, with an optional terminal handoff. "
                "Execution needs the memory backend for now."
            ),
            runtime_config_schema={
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_WORKFLOW_STEPS,
                        "items": {"oneOf": [delegate, handoff, group]},
                    },
                    "output": {
                        "type": "object",
                        "additionalProperties": {"oneOf": [{"type": "string"}, _FIRST_OF]},
                    },
                    "limits": {"type": "object"},
                },
                "required": ["steps"],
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
