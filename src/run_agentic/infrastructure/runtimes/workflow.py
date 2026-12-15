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

Retries and compensation (specification 006, sections 4.2 and 7): a step may ask for
``max_attempts``; the delegator retries only a delegation whose handler provably never started.
With ``on_error: compensate`` a definitive failure runs the declared compensations of the steps
known to have succeeded, one at a time in reverse declaration order (a parallel group counts in
declaration order, whatever its finishing order). Every compensation is a delegation of its own.
The failure that started it is always the one raised, whatever the compensations do.
"""

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Mapping, Sequence
from uuid import UUID

from run_agentic.application.ports import AgentRuntime, RuntimeDescriptor
from run_agentic.domain.agent_registry import Agent, AgentConfig, AgentVersion
from run_agentic.domain.agents import (
    AgentCaller,
    AgentDefinition,
    AgentInput,
    AgentResult,
    DelegationView,
    ExecutionContext,
)
from run_agentic.domain.delegation import DelegationMode, DelegationOutcome
from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentOutputInvalidError,
    AgentTimeoutError,
    DelegateInputInvalidError,
    ErrorIssue,
    InvalidAgentConfigurationError,
    OrchestrationUnavailableError,
    RunAgenticError,
)
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.orchestration import (
    MAX_PARALLEL_BRANCHES,
    MAX_WORKFLOW_STEPS,
    WORKFLOW_RUNTIME_TYPE,
    Condition,
    ConditionOp,
    OnError,
    OutputSource,
    ParallelGroup,
    Workflow,
    WorkflowStep,
    parse_workflow,
    resolve_pointer,
    workflow_reference_issues,
)

logger = logging.getLogger(__name__)

# What a forward delegation may have ended as for compensation to be safe: each of these says
# what happened. Anything else (timed out, cancelled, unknown, still open) may be unfinished.
_DEFINITIVE = frozenset(
    {DelegationOutcome.SUCCEEDED, DelegationOutcome.FAILED, DelegationOutcome.NOT_DISPATCHED}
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
        try:
            return await self._run(state, steps, agents, context)
        except AgentTimeoutError:
            raise  # a timeout is never definitive: nothing is compensated
        except RunAgenticError:
            if self._workflow.on_error is OnError.COMPENSATE:
                scope = context.tree.run
                await self._compensate(
                    agents,
                    state,
                    UUID(context.execution_id),
                    # earlier owners are the run's roots: a nested workflow has its own step names
                    () if scope is None or context.parent is not None else scope.earlier,
                )
            raise

    async def _run(
        self,
        state: dict[str, object],
        steps: dict[str, object],
        agents: AgentCaller,
        context: ExecutionContext,
    ) -> AgentResult:
        assert context.tree is not None  # noqa: S101 - checked by the caller
        # Steps that succeeded under an earlier owner of a resumed run: never executed again.
        reused = {} if context.tree.run is None else context.tree.run.reused
        for item in self._workflow.items:
            if isinstance(item, ParallelGroup):
                await self._group(item, state, steps, agents, context.tree.max_parallel, reused)
                continue
            if item.step_id in reused:
                if item.handoff:
                    return AgentResult(data=reused[item.step_id])
                steps[item.step_id] = {"output": reused[item.step_id]}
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
        return await agents.invoke(
            step.delegate, mapped, step=step.step_id, max_attempts=step.max_attempts
        )

    async def _compensate(
        self,
        agents: AgentCaller,
        state: Mapping[str, object],
        own: UUID,
        earlier: Sequence[DelegationView],
    ) -> None:
        """Undo the steps known to have succeeded. Never raises: the original failure stands.

        ``earlier`` holds the records of the run's earlier owners: a step that one of them
        completed and this execution reused is undone from that original forward record. A
        forward delegation that already has a compensation record, whatever its outcome, is never
        compensated again."""
        try:
            records = await agents.delegations()
        except Exception:  # without the stored outcomes nothing is known: undo nothing
            logger.warning("compensation skipped: the delegation records could not be read")
            return
        final = {**_final_attempts(earlier), **_final_attempts(records)}
        undone = {
            (c.compensates_execution_id or c.parent_execution_id, c.compensates)
            for c in (*earlier, *records)
            if c.mode is DelegationMode.COMPENSATION
        }
        if any(record.outcome not in _DEFINITIVE for record in final.values()):
            # A forward step that timed out, was cancelled, has an unknown outcome or is still
            # open may or may not have done its work: compensating around it could be wrong.
            logger.warning("compensation skipped: a forward step has no definitive outcome")
            return
        for step in reversed(self._workflow.steps):
            forward = final.get(step.step_id)
            undo = step.compensate
            if (
                undo is None
                or forward is None
                or forward.outcome is not DelegationOutcome.SUCCEEDED
                or (forward.parent_execution_id, forward.sequence) in undone
            ):
                continue
            elsewhere = None if forward.parent_execution_id == own else forward.parent_execution_id
            try:
                mapped = self._compensation_input(step, state)
            except KeyError:
                issue = ErrorIssue(("input",), "The mapped value is missing.", "missing")
                with contextlib.suppress(RunAgenticError):
                    await agents.refuse(
                        undo.delegate,
                        DelegateInputInvalidError(details=[issue]),
                        step=step.step_id,
                        compensates=forward.sequence,
                        compensates_execution_id=elsewhere,
                    )
                continue
            try:
                await agents.compensate(
                    undo.delegate,
                    mapped,
                    step=step.step_id,
                    compensates=forward.sequence,
                    compensates_execution_id=elsewhere,
                )
            except RunAgenticError as error:  # recorded on the delegation; the next one still runs
                logger.warning(
                    "compensation failed",
                    extra={"delegate": undo.delegate, "error_code": error.code},
                )

    @staticmethod
    def _compensation_input(step: WorkflowStep, state: Mapping[str, object]) -> dict[str, object]:
        assert step.compensate is not None  # noqa: S101
        mapped: dict[str, object] = {}
        for name, pointer in step.compensate.input.items():
            found, value = resolve_pointer(state, pointer.text)
            if not found:
                raise KeyError(name)
            mapped[name] = value
        return mapped

    async def _group(
        self,
        group: ParallelGroup,
        state: dict[str, object],
        steps: dict[str, object],
        agents: AgentCaller,
        limit: int,
        reused: Mapping[str, JsonObject],
    ) -> None:
        # Branches read the state as it was before the group: never a sibling's output.
        before = {"input": state["input"], "steps": dict(steps)}
        queue: deque[tuple[int, WorkflowStep, dict[str, object]]] = deque()
        outcomes: dict[int, JsonObject | BaseException] = {}
        for number, branch in enumerate(group.branches):
            if branch.step_id in reused:
                outcomes[number] = reused[branch.step_id]  # succeeded before: not run again
                continue
            if branch.when is not None and not holds(branch.when, before):
                continue
            queue.append((number, branch, await self._prepare(agents, branch, before)))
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
        for number, branch in enumerate(group.branches):  # declaration order, not finishing order
            done = outcomes.get(number)
            if done is not None and not isinstance(done, BaseException):
                steps[branch.step_id] = {"output": done}  # also on failure: undoing may read it
        for number in sorted(outcomes):
            outcome = outcomes[number]
            if isinstance(outcome, BaseException):
                raise outcome  # the first failure in declaration order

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


def _final_attempts(records: Sequence[DelegationView]) -> dict[str, DelegationView]:
    """The last attempt of each forward step (a retry supersedes the attempt it follows)."""
    final: dict[str, DelegationView] = {}
    for record in records:
        if record.mode is DelegationMode.FORWARD and record.step is not None:
            held = final.get(record.step)
            if held is None or record.attempt > held.attempt:
                final[record.step] = record
    return final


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
            "properties": {
                **base,
                "delegate": {"type": "string"},
                "when": condition,
                "max_attempts": {"type": "integer", "minimum": 1, "maximum": 3},
                "compensate": {
                    "type": "object",
                    "properties": {"delegate": {"type": "string"}, "input": _MAPPING},
                    "required": ["delegate", "input"],
                    "additionalProperties": False,
                },
            },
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
                "delegation to pinned agents, with an optional terminal handoff, opt-in "
                "retries of delegations that provably never started, and declared "
                "compensation (on_error: compensate)."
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
                    "on_error": {"enum": ["fail", "compensate"]},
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
