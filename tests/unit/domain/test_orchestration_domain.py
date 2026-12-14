"""Delegate pins, the workflow definition and the role/runtime matrix (specification 006)."""

from typing import Any

import pytest
from support.builders import make_config

from run_agentic.domain.agent_registry import AgentRef, AgentRole
from run_agentic.domain.errors import InvalidAgentConfigurationError
from run_agentic.domain.orchestration import (
    parse_workflow,
    role_issues,
    workflow_reference_issues,
)
from run_agentic.domain.tools import ToolRef

PIN = AgentRef("lookup", 1)


def step(step_id: str = "a", delegate: str = "lookup", **inputs: str) -> dict[str, Any]:
    return {"id": step_id, "delegate": delegate, "input": inputs}


def workflow(*steps: dict[str, Any], **output: str) -> dict[str, Any]:
    return {"steps": list(steps) or [step()], "output": output}


def refused(document: Any) -> tuple[tuple[str | int, ...], str]:
    with pytest.raises(InvalidAgentConfigurationError) as info:
        parse_workflow(document)
    (issue,) = info.value.details
    return issue.loc, issue.type


# --- pins ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "version"),
    [
        ({}, 1),
        ({"tools": (ToolRef("add-numbers", 1),)}, 2),
        ({"delegates": (PIN,)}, 3),
        ({"tools": (ToolRef("add-numbers", 1),), "delegates": (PIN,)}, 3),
    ],
)
def test_the_schema_version_follows_what_the_configuration_uses(
    overrides: dict[str, object], version: int
) -> None:
    assert make_config(**overrides).config_schema_version == version


@pytest.mark.parametrize(
    ("pins", "loc", "kind"),
    [
        ((AgentRef("Bad Key", 1),), ("delegates", 0, "key"), "pattern"),
        ((AgentRef("lookup", 0),), ("delegates", 0, "version"), "value_error"),
        ((AgentRef("lookup", True),), ("delegates", 0, "version"), "value_error"),
        ((PIN, AgentRef("lookup", 2)), ("delegates", 1, "key"), "duplicate"),
        (tuple(AgentRef(f"a-{i}", 1) for i in range(17)), ("delegates",), "limit"),
    ],
)
def test_a_malformed_pin_list_is_refused(
    pins: tuple[AgentRef, ...], loc: tuple[str | int, ...], kind: str
) -> None:
    with pytest.raises(InvalidAgentConfigurationError) as info:
        make_config(delegates=pins)
    (issue,) = info.value.details
    assert (issue.loc, issue.type) == (loc, kind)


# --- workflow shape -----------------------------------------------------------------------------


def test_a_sequential_workflow_is_parsed() -> None:
    parsed = parse_workflow(
        workflow(
            step("a", metric="/input/metric"),
            step("b", "writer", facts="/steps/a/output/echo", all="/input"),
            answer="/steps/b/output",
            escaped="/input/a~1b~0c",
        )
    )
    assert [s.step_id for s in parsed.steps] == ["a", "b"]
    assert parsed.steps[1].input["facts"].step_id == "a"
    assert parsed.steps[1].input["all"].step_id is None
    assert parsed.output["answer"].step_id == "b"


@pytest.mark.parametrize(
    ("document", "loc", "kind"),
    [
        ({"output": {}}, ("steps",), "missing"),
        ({"steps": [step()]}, ("output",), "missing"),
        ({"steps": [], "output": {}}, ("steps",), "limit"),
        ({"steps": "x", "output": {}}, ("steps",), "limit"),
        ({"steps": [step(f"s{i}") for i in range(17)], "output": {}}, ("steps",), "limit"),
        (workflow() | {"state": {}}, (), "extra_forbidden"),
        (workflow(step() | {"when": {}}), ("steps", 0), "extra_forbidden"),
        (workflow({"parallel": []}), ("steps", 0), "extra_forbidden"),
        (workflow(step() | {"compensate": {}}), ("steps", 0), "extra_forbidden"),
        (workflow({"id": "a", "handoff": "x", "input": {}}), ("steps", 0), "extra_forbidden"),
        (workflow("x"), ("steps", 0), "type_error"),  # type: ignore[arg-type]
        (workflow(step("A")), ("steps", 0, "id"), "pattern"),
        (workflow(step("a"), step("a")), ("steps", 1, "id"), "duplicate"),
        (workflow(step(delegate="No")), ("steps", 0, "delegate"), "pattern"),
        (
            workflow({"id": "a", "delegate": "lookup", "input": []}),
            ("steps", 0, "input"),
            "type_error",
        ),
        (workflow(step(x="input/a")), ("steps", 0, "input", "x"), "pointer"),
        (workflow(step(x="/inputs")), ("steps", 0, "input", "x"), "pointer"),
        (workflow(step(x="/input/")), ("steps", 0, "input", "x"), "pointer"),
        (workflow(step(x="/input/a~2")), ("steps", 0, "input", "x"), "pointer"),
        (workflow(step(x="/steps/a")), ("steps", 0, "input", "x"), "pointer"),
        (workflow(step(x="/input/" + "a" * 256)), ("steps", 0, "input", "x"), "pointer"),
        ({"steps": [step()], "output": {"x": 1}}, ("output", "x"), "pointer"),
        ({"steps": [step()], "output": {"": "/input"}}, ("output",), "string_length"),
        (workflow(**{f"f{i}": "/input" for i in range(33)}), ("output",), "limit"),
    ],
)
def test_a_malformed_or_unsupported_workflow_is_refused(
    document: Any, loc: tuple[str | int, ...], kind: str
) -> None:
    assert refused(document) == (loc, kind)


def test_an_error_never_echoes_the_submitted_value() -> None:
    with pytest.raises(InvalidAgentConfigurationError) as info:
        parse_workflow(workflow(step(x="SECRET-value") | {"SECRET-field": 1}))
    assert "SECRET" not in repr(info.value.details)


# --- references ---------------------------------------------------------------------------------


def test_references_must_be_pinned_and_earlier() -> None:
    parsed = parse_workflow(
        workflow(
            step("a", "stranger", x="/steps/b/output"),
            step("b", x="/steps/b/output"),
            y="/steps/zzz/output",
        )
    )
    found = workflow_reference_issues(parsed, frozenset({"lookup"}))
    assert [(issue.loc, issue.type) for issue in found] == [
        (("steps", 0, "delegate"), "not_pinned"),
        (("steps", 0, "input", "x"), "unknown_step"),
        (("steps", 1, "input", "x"), "unknown_step"),
        (("output", "y"), "unknown_step"),
    ]


# --- roles --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "runtime", "delegates", "locations"),
    [
        (AgentRole.STANDALONE, "mock", (), []),
        (AgentRole.SPECIALIST, "llm", (), []),
        (AgentRole.SUPERVISOR, "workflow", (PIN,), []),
        (AgentRole.SUPERVISOR, "python", (PIN,), []),
        (AgentRole.SUPERVISOR, "mock", (PIN,), [("runtime_type",)]),
        (AgentRole.SUPERVISOR, "llm", (PIN,), [("runtime_type",)]),
        (AgentRole.SUPERVISOR, "python", (), [("delegates",)]),
        (AgentRole.STANDALONE, "python", (PIN,), [("delegates",)]),
        (AgentRole.SPECIALIST, "mock", (PIN,), [("delegates",)]),
        (AgentRole.STANDALONE, "workflow", (), [("runtime_type",)]),
        (AgentRole.SPECIALIST, "workflow", (PIN,), [("runtime_type",), ("delegates",)]),
    ],
)
def test_the_role_runtime_and_delegates_matrix(
    role: AgentRole,
    runtime: str,
    delegates: tuple[AgentRef, ...],
    locations: list[tuple[str, ...]],
) -> None:
    config = make_config(delegates=delegates)
    assert [issue.loc for issue in role_issues(role, runtime, config)] == locations
