"""Supervisor rules and the declarative workflow definition (specification 006, pure domain).

Only what is implemented is accepted: sequential delegation steps and an output mapping.
Conditions, parallel groups, handoff and compensation are refused as unknown fields until the
phase that executes them. Problems are reported by location; submitted values are never echoed.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    step_id: str
    delegate: str
    input: Mapping[str, Pointer]


@dataclass(frozen=True, slots=True)
class Workflow:
    steps: tuple[WorkflowStep, ...]
    output: Mapping[str, Pointer]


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
        step: str | None = None
        if not isinstance(text, str) or len(text) > MAX_POINTER_LENGTH:
            raise _invalid((*loc, name), "Must be a pointer string.", "pointer")
        if not _INPUT_POINTER.fullmatch(text):
            match = _STEP_POINTER.fullmatch(text)
            if match is None:
                msg = "Must be '/input/...' or '/steps/<step>/output/...'."
                raise _invalid((*loc, name), msg, "pointer")
            step = match["step"]
        result[name] = Pointer(text, step)
    return MappingProxyType(result)


def parse_workflow(runtime_config: JsonObject) -> Workflow:
    """Parse the shape of a ``workflow`` configuration. References are checked at publication."""
    top = _fields(runtime_config, (), ("steps", "output"))
    raw_steps = top["steps"]
    if not isinstance(raw_steps, list | tuple) or not 1 <= len(raw_steps) <= MAX_WORKFLOW_STEPS:
        msg = f"Must be a list of 1 to {MAX_WORKFLOW_STEPS} steps."
        raise _invalid(("steps",), msg, "limit")
    steps: list[WorkflowStep] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_steps):
        loc: Location = ("steps", index)
        step = _fields(raw, loc, ("id", "delegate", "input"))
        step_id, delegate = step["id"], step["delegate"]
        if not isinstance(step_id, str) or not _STEP_ID.fullmatch(step_id):
            raise _invalid((*loc, "id"), "Not a step ID.", "pattern")
        if step_id in seen:
            raise _invalid((*loc, "id"), "Step IDs must be unique.", "duplicate")
        seen.add(step_id)
        if not isinstance(delegate, str) or not AGENT_KEY_PATTERN.fullmatch(delegate):
            raise _invalid((*loc, "delegate"), "Not an agent key.", "pattern")
        steps.append(WorkflowStep(step_id, delegate, _mapping(step["input"], (*loc, "input"))))
    return Workflow(tuple(steps), _mapping(top["output"], ("output",)))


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
    """Every delegate is pinned; every pointer reads the input or an earlier step."""
    issues: list[ErrorIssue] = []
    earlier: set[str] = set()

    def check(mapping: Mapping[str, Pointer], loc: Location) -> None:
        for name, pointer in mapping.items():
            if pointer.step_id is not None and pointer.step_id not in earlier:
                msg = "Refers to a step that does not run before this one."
                issues.append(ErrorIssue((*loc, name), msg, "unknown_step"))

    for index, step in enumerate(workflow.steps):
        if step.delegate not in pinned_keys:
            loc = ("steps", index, "delegate")
            issues.append(ErrorIssue(loc, "This agent is not pinned in 'delegates'.", "not_pinned"))
        check(step.input, ("steps", index, "input"))
        earlier.add(step.step_id)
    check(workflow.output, ("output",))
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
