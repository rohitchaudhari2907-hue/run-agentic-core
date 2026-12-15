"""Supervisor rules and the declarative workflow definition (specification 006, pure domain).

Only what is implemented is accepted: delegation steps with optional conditions, parallel
groups, one terminal handoff, an output mapping and lower limits. Compensation is refused as an
unknown field until the phase that executes it. Problems are reported by location; submitted
values are never echoed.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from run_agentic.domain.agent_registry import AGENT_KEY_PATTERN, AgentConfig, AgentRole
from run_agentic.domain.errors import ErrorIssue, InvalidAgentConfigurationError
from run_agentic.domain.json_types import JsonObject

WORKFLOW_RUNTIME_TYPE: Final = "workflow"
SUPERVISOR_RUNTIME_TYPES: Final = frozenset({WORKFLOW_RUNTIME_TYPE, "python"})
MAX_WORKFLOW_STEPS: Final = 16
MAX_MAPPING_FIELDS: Final = 32
MAX_FIELD_NAME_LENGTH: Final = 64
MAX_POINTER_LENGTH: Final = 256
MAX_PARALLEL_BRANCHES: Final = 16
MAX_LITERAL_LENGTH: Final = 128
MAX_FIRST_OF: Final = 8

_INDEX = re.compile(r"^(0|[1-9][0-9]{0,8})$")
_STEP_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# "/input[/...]" or "/steps/<id>/output[/...]"; "~" only as the escapes "~0" and "~1".
_SEGMENT = r"(?:/(?:[^/~]|~[01])+)*"
_INPUT_POINTER = re.compile(rf"^/input{_SEGMENT}$")
_STEP_POINTER = re.compile(rf"^/steps/(?P<step>[a-z][a-z0-9_-]{{0,31}})/output{_SEGMENT}$")

type Location = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class Pointer:
    """A read of the workflow input (``step_id`` is ``None``) or of a step's output."""

    text: str
    step_id: str | None


class ConditionOp(StrEnum):
    EQUALS = "equals"
    NOT_EQUALS = "not_equals"
    EXISTS = "exists"


@dataclass(frozen=True, slots=True)
class Condition:
    """``equals``/``not_equals`` compare a pointed-to value with a literal; ``exists`` tests it.

    A pointer that leads nowhere makes ``equals`` and ``exists`` false and ``not_equals`` true.
    """

    op: ConditionOp
    pointer: Pointer
    literal: str | int | bool | None = None


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    step_id: str
    delegate: str
    input: Mapping[str, Pointer]
    when: Condition | None = None
    handoff: bool = False
    """The terminal step: its output is the supervisor's output."""


@dataclass(frozen=True, slots=True)
class ParallelGroup:
    """Branches that run at the same time. They read only what completed before the group."""

    branches: tuple[WorkflowStep, ...]


type WorkflowItem = WorkflowStep | ParallelGroup


@dataclass(frozen=True, slots=True)
class OutputSource:
    """One output field: the first pointer that resolves (a single pointer unless ``first_of``)."""

    pointers: tuple[Pointer, ...]
    first_of: bool = False


@dataclass(frozen=True, slots=True)
class WorkflowLimits:
    """Lower limits a workflow supervisor sets for its run. They can only lower the operator's."""

    max_depth: int | None = None
    max_delegations: int | None = None
    max_parallel: int | None = None
    max_cost_usd: float | None = None


@dataclass(frozen=True, slots=True)
class Workflow:
    items: tuple[WorkflowItem, ...]
    output: Mapping[str, OutputSource]
    limits: WorkflowLimits = WorkflowLimits()

    @property
    def steps(self) -> tuple[WorkflowStep, ...]:
        """Every step in declaration order, branches included."""
        found: list[WorkflowStep] = []
        for item in self.items:
            found.extend(item.branches if isinstance(item, ParallelGroup) else (item,))
        return tuple(found)

    @property
    def handoff(self) -> WorkflowStep | None:
        last = self.items[-1]
        return last if isinstance(last, WorkflowStep) and last.handoff else None


def _invalid(loc: Location, msg: str, kind: str) -> InvalidAgentConfigurationError:
    return InvalidAgentConfigurationError(details=[ErrorIssue(loc, msg, kind)])


def _fields(value: object, loc: Location, names: tuple[str, ...]) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _invalid(loc, "Must be an object.", "type_error")
    if set(value) - set(names):
        raise _invalid(loc, "Unknown or not yet supported field.", "extra_forbidden")
    for name in names:
        if name not in value:
            raise _invalid((*loc, name), "Field required.", "missing")
    return value


def _mapping(value: object, loc: Location) -> Mapping[str, Pointer]:
    if not isinstance(value, Mapping):
        raise _invalid(loc, "Must be an object of pointers.", "type_error")
    if len(value) > MAX_MAPPING_FIELDS:
        raise _invalid(loc, f"At most {MAX_MAPPING_FIELDS} fields.", "limit")
    result: dict[str, Pointer] = {}
    for name, text in value.items():
        if not 1 <= len(name) <= MAX_FIELD_NAME_LENGTH:
            raise _invalid(loc, "Invalid field name.", "string_length")
        result[name] = _pointer(text, (*loc, name))
    return MappingProxyType(result)


def _pointer(text: object, loc: Location) -> Pointer:
    if not isinstance(text, str) or len(text) > MAX_POINTER_LENGTH:
        raise _invalid(loc, "Must be a pointer string.", "pointer")
    if _INPUT_POINTER.fullmatch(text):
        return Pointer(text, None)
    match = _STEP_POINTER.fullmatch(text)
    if match is None:
        msg = "Must be '/input/...' or '/steps/<step>/output/...'."
        raise _invalid(loc, msg, "pointer")
    return Pointer(text, match["step"])


def _output_mapping(value: object, loc: Location) -> Mapping[str, OutputSource]:
    if not isinstance(value, Mapping):
        raise _invalid(loc, "Must be an object of pointers.", "type_error")
    if len(value) > MAX_MAPPING_FIELDS:
        raise _invalid(loc, f"At most {MAX_MAPPING_FIELDS} fields.", "limit")
    result: dict[str, OutputSource] = {}
    for name, raw in value.items():
        if not 1 <= len(name) <= MAX_FIELD_NAME_LENGTH:
            raise _invalid(loc, "Invalid field name.", "string_length")
        field_loc = (*loc, name)
        if isinstance(raw, Mapping):
            options = _fields(raw, field_loc, ("first_of",))["first_of"]
            if not isinstance(options, list | tuple) or not 1 <= len(options) <= MAX_FIRST_OF:
                raise _invalid((*field_loc, "first_of"), "Must be a short list.", "limit")
            pointers = tuple(
                _pointer(text, (*field_loc, "first_of", index))
                for index, text in enumerate(options)
            )
            result[name] = OutputSource(pointers, first_of=True)
        else:
            result[name] = OutputSource((_pointer(raw, field_loc),))
    return MappingProxyType(result)


def _condition(raw: object, loc: Location) -> Condition:
    if not isinstance(raw, Mapping) or len(raw) != 1:
        raise _invalid(loc, "Exactly one of 'equals', 'not_equals' or 'exists'.", "condition")
    ((name, operand),) = raw.items()
    try:
        op = ConditionOp(name)
    except ValueError:
        raise _invalid(
            loc, "Exactly one of 'equals', 'not_equals' or 'exists'.", "condition"
        ) from None
    here = (*loc, name)
    if op is ConditionOp.EXISTS:
        return Condition(op, _pointer(operand, here))
    if not isinstance(operand, list | tuple) or len(operand) != 2:
        raise _invalid(here, "Must be [pointer, literal].", "condition")
    literal = operand[1]
    valid = (
        literal is None
        or isinstance(literal, bool | int)
        or (isinstance(literal, str) and len(literal) <= MAX_LITERAL_LENGTH)
    )
    if not valid:
        raise _invalid(
            (*here, 1), "Must be a short string, a number, a boolean or null.", "literal"
        )
    return Condition(op, _pointer(operand[0], (*here, 0)), literal)


def _step(raw: object, loc: Location, *, seen: set[str], in_group: bool) -> WorkflowStep:
    if not isinstance(raw, Mapping):
        raise _invalid(loc, "Must be an object.", "type_error")
    handoff = "handoff" in raw
    target_field = "handoff" if handoff else "delegate"
    if handoff and in_group:
        raise _invalid((*loc, "handoff"), "A handoff cannot be inside a parallel group.", "handoff")
    if handoff and "when" in raw:
        raise _invalid((*loc, "when"), "A handoff cannot be conditional.", "handoff")
    step = _fields(
        {name: value for name, value in raw.items() if name != "when"},
        loc,
        ("id", target_field, "input"),
    )
    step_id, delegate = step["id"], step[target_field]
    if not isinstance(step_id, str) or not _STEP_ID.fullmatch(step_id):
        raise _invalid((*loc, "id"), "Not a step ID.", "pattern")
    if step_id in seen:
        raise _invalid((*loc, "id"), "Step IDs must be unique.", "duplicate")
    seen.add(step_id)
    if not isinstance(delegate, str) or not AGENT_KEY_PATTERN.fullmatch(delegate):
        raise _invalid((*loc, target_field), "Not an agent key.", "pattern")
    when = _condition(raw["when"], (*loc, "when")) if "when" in raw else None
    mapped = _mapping(step["input"], (*loc, "input"))
    return WorkflowStep(step_id, delegate, mapped, when, handoff=handoff)


def _limits(raw: object) -> WorkflowLimits:
    fields = ("max_depth", "max_delegations", "max_parallel", "max_cost_usd")
    if not isinstance(raw, Mapping):
        raise _invalid(("limits",), "Must be an object.", "type_error")
    if set(raw) - set(fields):
        raise _invalid(("limits",), "Unknown field.", "extra_forbidden")
    values: dict[str, int | float] = {}
    for name, value in raw.items():
        loc = ("limits", name)
        if name == "max_cost_usd":
            if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
                raise _invalid(loc, "Must be a positive number.", "limit")
        elif isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 64:
            raise _invalid(loc, "Must be a whole number from 1 to 64.", "limit")
        values[name] = value
    return WorkflowLimits(**values)  # type: ignore[arg-type]


def parse_workflow(runtime_config: JsonObject) -> Workflow:
    """Parse the shape of a ``workflow`` configuration. References are checked at publication."""
    if not isinstance(runtime_config, Mapping):
        raise _invalid((), "Must be an object.", "type_error")
    if set(runtime_config) - {"steps", "output", "limits"}:
        raise _invalid((), "Unknown or not yet supported field.", "extra_forbidden")
    if "steps" not in runtime_config:
        raise _invalid(("steps",), "Field required.", "missing")
    raw_steps = runtime_config["steps"]
    if not isinstance(raw_steps, list | tuple) or not 1 <= len(raw_steps) <= MAX_WORKFLOW_STEPS:
        msg = f"Must be a list of 1 to {MAX_WORKFLOW_STEPS} steps."
        raise _invalid(("steps",), msg, "limit")
    items: list[WorkflowItem] = []
    seen: set[str] = set()
    total = 0
    for index, raw in enumerate(raw_steps):
        loc: Location = ("steps", index)
        if isinstance(raw, Mapping) and "parallel" in raw:
            group = _fields(raw, loc, ("parallel",))["parallel"]
            if not isinstance(group, list | tuple) or not 2 <= len(group) <= MAX_PARALLEL_BRANCHES:
                msg = f"Must be a list of 2 to {MAX_PARALLEL_BRANCHES} steps."
                raise _invalid((*loc, "parallel"), msg, "limit")
            branches = tuple(
                _step(branch, (*loc, "parallel", number), seen=seen, in_group=True)
                for number, branch in enumerate(group)
            )
            total += len(branches)
            items.append(ParallelGroup(branches))
        else:
            total += 1
            items.append(_step(raw, loc, seen=seen, in_group=False))
    if total > MAX_WORKFLOW_STEPS:
        raise _invalid(("steps",), f"At most {MAX_WORKFLOW_STEPS} steps in all.", "limit")
    for index, item in enumerate(items[:-1]):
        if isinstance(item, WorkflowStep) and item.handoff:
            raise _invalid(("steps", index), "A handoff must be the last step.", "handoff")
    has_handoff = isinstance(items[-1], WorkflowStep) and items[-1].handoff
    if has_handoff and "output" in runtime_config:
        raise _invalid(("output",), "A workflow with a handoff has no 'output'.", "handoff")
    if not has_handoff and "output" not in runtime_config:
        raise _invalid(("output",), "Field required.", "missing")
    output = (
        MappingProxyType({})
        if has_handoff
        else _output_mapping(runtime_config["output"], ("output",))
    )
    limits = _limits(runtime_config["limits"]) if "limits" in runtime_config else WorkflowLimits()
    return Workflow(tuple(items), output, limits)


def resolve_pointer(document: object, pointer: str) -> tuple[bool, object]:
    """``(True, value)`` for an RFC 6901 pointer into ``document``; ``(False, None)`` if it
    leads nowhere."""
    value = document
    for segment in pointer.split("/")[1:]:
        name = segment.replace("~1", "/").replace("~0", "~")
        if isinstance(value, Mapping) and name in value:
            value = value[name]
        elif isinstance(value, list | tuple) and _INDEX.fullmatch(name) and int(name) < len(value):
            value = value[int(name)]
        else:
            return False, None
    return True, value


def workflow_reference_issues(workflow: Workflow, pinned_keys: frozenset[str]) -> list[ErrorIssue]:
    """Every delegate is pinned; every pointer reads the input or a step that completes before.

    A branch of a parallel group sees only what completed before the group, never a sibling.
    """
    issues: list[ErrorIssue] = []
    earlier: set[str] = set()

    def check(pointer: Pointer, loc: Location) -> None:
        if pointer.step_id is not None and pointer.step_id not in earlier:
            msg = "Refers to a step that does not run before this one."
            issues.append(ErrorIssue(loc, msg, "unknown_step"))

    def check_step(step: WorkflowStep, loc: Location) -> None:
        if step.delegate not in pinned_keys:
            where = (*loc, "handoff" if step.handoff else "delegate")
            issues.append(
                ErrorIssue(where, "This agent is not pinned in 'delegates'.", "not_pinned")
            )
        for name, pointer in step.input.items():
            check(pointer, (*loc, "input", name))
        if step.when is not None:
            check(step.when.pointer, (*loc, "when"))

    for index, item in enumerate(workflow.items):
        loc: Location = ("steps", index)
        if isinstance(item, ParallelGroup):
            for number, branch in enumerate(item.branches):
                check_step(branch, (*loc, "parallel", number))
            earlier.update(branch.step_id for branch in item.branches)
        else:
            check_step(item, loc)
            earlier.add(item.step_id)
    for name, source in workflow.output.items():
        for number, pointer in enumerate(source.pointers):
            check(pointer, ("output", name, *(("first_of", number) if source.first_of else ())))
    return issues


def role_issues(role: AgentRole, runtime_type: str, config: AgentConfig) -> list[ErrorIssue]:
    """The role, runtime and ``delegates`` matrix (specification 006, section 3.1)."""
    if role is AgentRole.SUPERVISOR:
        issues = []
        if runtime_type not in SUPERVISOR_RUNTIME_TYPES:
            msg = "A supervisor needs the 'workflow' or 'python' runtime."
            issues.append(ErrorIssue(("runtime_type",), msg, "unsupported"))
        if not config.delegates:
            msg = "A supervisor needs at least one delegate."
            issues.append(ErrorIssue(("delegates",), msg, "missing"))
        return issues
    issues = []
    if runtime_type == WORKFLOW_RUNTIME_TYPE:
        msg = "The 'workflow' runtime is only for supervisors."
        issues.append(ErrorIssue(("runtime_type",), msg, "unsupported"))
    if config.delegates:
        msg = "Only a supervisor may pin delegates."
        issues.append(ErrorIssue(("delegates",), msg, "unsupported"))
    return issues
