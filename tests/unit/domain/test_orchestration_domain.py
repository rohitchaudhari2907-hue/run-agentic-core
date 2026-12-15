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
from run_agentic.infrastructure.runtimes.workflow import holds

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
    assert parsed.output["answer"].pointers[0].step_id == "b"
    assert parsed.handoff is None


@pytest.mark.parametrize(
    ("document", "loc", "kind"),
    [
        ({"output": {}}, ("steps",), "missing"),
        ({"steps": [step()]}, ("output",), "missing"),
        ({"steps": [], "output": {}}, ("steps",), "limit"),
        ({"steps": "x", "output": {}}, ("steps",), "limit"),
        ({"steps": [step(f"s{i}") for i in range(17)], "output": {}}, ("steps",), "limit"),
        (workflow() | {"state": {}}, (), "extra_forbidden"),
        (workflow(step() | {"when": {}}), ("steps", 0, "when"), "condition"),
        (workflow({"parallel": []}), ("steps", 0, "parallel"), "limit"),
        (workflow(step() | {"retries": 3}), ("steps", 0), "extra_forbidden"),
        (workflow({"id": "a", "handoff": "writer", "input": {}}), ("output",), "handoff"),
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


# --- Phase 3: conditions, groups, handoff, first_of and limits -----------------------------------


def parsed_condition(when: dict[str, Any]) -> Any:
    return parse_workflow(workflow(step() | {"when": when})).steps[0].when


@pytest.mark.parametrize(
    ("when", "state", "expected"),
    [
        ({"equals": ["/input/a", "x"]}, {"input": {"a": "x"}}, True),
        ({"equals": ["/input/a", "x"]}, {"input": {"a": "y"}}, False),
        ({"equals": ["/input/a", "x"]}, {"input": {}}, False),  # missing: never equal
        ({"not_equals": ["/input/a", "x"]}, {"input": {"a": "y"}}, True),
        ({"not_equals": ["/input/a", "x"]}, {"input": {"a": "x"}}, False),
        ({"not_equals": ["/input/a", "x"]}, {"input": {}}, True),  # missing: not equal
        ({"exists": "/input/a"}, {"input": {"a": None}}, True),
        ({"exists": "/input/a"}, {"input": {}}, False),
        ({"equals": ["/input/a", 1]}, {"input": {"a": True}}, False),  # True is not 1
        ({"equals": ["/input/a", True]}, {"input": {"a": 1}}, False),
        ({"equals": ["/input/a", 1]}, {"input": {"a": 1}}, True),
        ({"equals": ["/input/a", None]}, {"input": {"a": None}}, True),
    ],
)
def test_conditions_compare_exactly(
    when: dict[str, Any], state: dict[str, Any], expected: bool
) -> None:
    assert holds(parsed_condition(when), state) is expected


@pytest.mark.parametrize(
    ("when", "loc"),
    [
        ({}, ("steps", 0, "when")),
        ({"equals": ["/input/a", "x"], "exists": "/input/a"}, ("steps", 0, "when")),
        ({"matches": ["/input/a", "x"]}, ("steps", 0, "when")),
        ({"equals": "/input/a"}, ("steps", 0, "when", "equals")),
        ({"equals": ["/input/a"]}, ("steps", 0, "when", "equals")),
        ({"equals": ["/input/a", {"x": 1}]}, ("steps", 0, "when", "equals", 1)),
        ({"equals": ["/input/a", "x" * 129]}, ("steps", 0, "when", "equals", 1)),
        ({"equals": ["input/a", "x"]}, ("steps", 0, "when", "equals", 0)),
        ({"exists": 5}, ("steps", 0, "when", "exists")),
    ],
)
def test_a_malformed_condition_is_refused(when: dict[str, Any], loc: tuple[Any, ...]) -> None:
    assert refused(workflow(step() | {"when": when}))[0] == loc


def test_groups_handoff_first_of_and_limits_are_parsed() -> None:
    parsed = parse_workflow(
        {
            "steps": [
                {"parallel": [step("a"), step("b", "other", x="/input/x")]},
                {"id": "end", "handoff": "writer", "input": {"facts": "/steps/a/output"}},
            ],
            "limits": {"max_parallel": 2, "max_cost_usd": 0.5},
        }
    )
    group, last = parsed.items
    assert [branch.step_id for branch in group.branches] == ["a", "b"]  # type: ignore[union-attr]
    assert parsed.handoff is last
    assert [s.step_id for s in parsed.steps] == ["a", "b", "end"]
    assert (parsed.limits.max_parallel, parsed.limits.max_cost_usd) == (2, 0.5)
    assert parsed.output == {}

    first = parse_workflow(workflow(step(), x={"first_of": ["/input/a", "/steps/a/output"]}))
    assert first.output["x"].first_of
    assert [p.text for p in first.output["x"].pointers] == ["/input/a", "/steps/a/output"]


@pytest.mark.parametrize(
    ("document", "loc", "kind"),
    [
        ({"steps": [{"parallel": [step("a")]}], "output": {}}, ("steps", 0, "parallel"), "limit"),
        (
            {"steps": [{"parallel": [step("a"), step("a")]}], "output": {}},
            ("steps", 0, "parallel", 1, "id"),
            "duplicate",
        ),
        (
            {"steps": [{"parallel": [step("a"), "x"]}], "output": {}},
            ("steps", 0, "parallel", 1),
            "type_error",
        ),
        (
            {"steps": [{"parallel": [step("a"), step("b")], "x": 1}], "output": {}},
            ("steps", 0),
            "extra_forbidden",
        ),
        (
            {"steps": [{"id": "e", "handoff": "writer", "delegate": "writer", "input": {}}]},
            ("steps", 0),
            "extra_forbidden",
        ),
        (
            {"steps": [{"id": "e", "handoff": "writer", "input": {}}, step("a")]},
            ("steps", 0),
            "handoff",
        ),
        (
            {
                "steps": [
                    {"id": "e", "handoff": "writer", "input": {}, "when": {"exists": "/input"}}
                ]
            },
            ("steps", 0, "when"),
            "handoff",
        ),
        (
            {"steps": [{"parallel": [step("a"), {"id": "e", "handoff": "writer", "input": {}}]}]},
            ("steps", 0, "parallel", 1, "handoff"),
            "handoff",
        ),
        (
            {"steps": [step()], "output": {"x": {"first_of": []}}},
            ("output", "x", "first_of"),
            "limit",
        ),
        (
            {"steps": [step()], "output": {"x": {"first_of": ["/input"], "y": 1}}},
            ("output", "x"),
            "extra_forbidden",
        ),
        (
            {
                "steps": [step(f"s{i}") for i in range(10)]
                + [{"parallel": [step(f"p{i}") for i in range(8)]}],
                "output": {},
            },
            ("steps",),
            "limit",
        ),
        ({"steps": [step()], "output": {}, "limits": 5}, ("limits",), "type_error"),
        ({"steps": [step()], "output": {}, "limits": {"x": 1}}, ("limits",), "extra_forbidden"),
        (
            {"steps": [step()], "output": {}, "limits": {"max_depth": 0}},
            ("limits", "max_depth"),
            "limit",
        ),
        (
            {"steps": [step()], "output": {}, "limits": {"max_depth": True}},
            ("limits", "max_depth"),
            "limit",
        ),
        (
            {"steps": [step()], "output": {}, "limits": {"max_cost_usd": 0}},
            ("limits", "max_cost_usd"),
            "limit",
        ),
    ],
)
def test_malformed_phase_3_shapes_are_refused(
    document: Any, loc: tuple[str | int, ...], kind: str
) -> None:
    assert refused(document) == (loc, kind)


def test_references_inside_groups_conditions_and_handoff() -> None:
    parsed = parse_workflow(
        {
            "steps": [
                {"parallel": [step("a", x="/steps/b/output"), step("b")]},  # a sibling
                step("c", y="/steps/a/output") | {"when": {"exists": "/steps/zzz/output"}},
                {"id": "end", "handoff": "stranger", "input": {"z": "/steps/end/output"}},
            ],
        }
    )
    found = workflow_reference_issues(parsed, frozenset({"lookup"}))
    assert [(issue.loc, issue.type) for issue in found] == [
        (("steps", 0, "parallel", 0, "input", "x"), "unknown_step"),
        (("steps", 1, "when"), "unknown_step"),
        (("steps", 2, "handoff"), "not_pinned"),
        (("steps", 2, "input", "z"), "unknown_step"),
    ]


# --- retries and compensation (Phase 5) -----------------------------------------------------------


def undo_step(**extra: Any) -> dict[str, Any]:
    return step() | {"compensate": {"delegate": "undo", "input": {"n": "/steps/a/output"}}} | extra


def test_attempts_and_compensation_are_parsed() -> None:
    parsed = parse_workflow(
        {
            "steps": [step("a") | {"max_attempts": 3}, undo_step(id="b")],
            "output": {"x": "/input"},
            "on_error": "compensate",
        }
    )
    first, second = parsed.steps
    assert (first.max_attempts, first.compensate) == (3, None)
    assert (second.max_attempts, second.compensate.delegate) == (1, "undo")  # type: ignore[union-attr]
    assert parsed.on_error.value == "compensate"
    assert parse_workflow(workflow()).on_error.value == "fail"  # the default


@pytest.mark.parametrize("attempts", [0, 4, "2", True, 1.5, None])
def test_the_attempts_of_a_step_are_one_to_three(attempts: Any) -> None:
    assert refused(workflow(step() | {"max_attempts": attempts})) == (
        ("steps", 0, "max_attempts"),
        "limit",
    )


@pytest.mark.parametrize(
    ("document", "loc", "kind"),
    [
        (
            {"steps": [undo_step()], "output": {"x": "/input"}},
            ("on_error",),
            "compensation",
        ),  # declared, but the policy is the default
        (
            {"steps": [step()], "output": {"x": "/input"}, "on_error": "compensate"},
            ("on_error",),
            "compensation",
        ),  # a policy with nothing to run
        (
            {"steps": [step()], "output": {"x": "/input"}, "on_error": "retry"},
            ("on_error",),
            "enum",
        ),
        (
            {
                "steps": [step() | {"compensate": {"delegate": "undo"}}],
                "output": {"x": "/input"},
                "on_error": "compensate",
            },
            ("steps", 0, "compensate", "input"),
            "missing",
        ),
        (
            {
                "steps": [step() | {"compensate": {"delegate": "No", "input": {}}}],
                "output": {"x": "/input"},
                "on_error": "compensate",
            },
            ("steps", 0, "compensate", "delegate"),
            "pattern",
        ),
        (
            {
                "steps": [{"id": "a", "handoff": "writer", "input": {}, "compensate": {}}],
                "on_error": "compensate",
            },
            ("steps", 0, "compensate"),
            "handoff",
        ),
    ],
)
def test_a_malformed_compensation_declaration_is_refused(
    document: Any, loc: tuple[str | int, ...], kind: str
) -> None:
    assert refused(document) == (loc, kind)


def test_a_compensation_reads_its_own_step_and_earlier_ones_only() -> None:
    def issues(first: dict[str, Any], second: dict[str, Any]) -> list[tuple[Any, str]]:
        parsed = parse_workflow(
            {"steps": [first, second], "output": {"x": "/input"}, "on_error": "compensate"}
        )
        return [
            (i.loc, i.type)
            for i in workflow_reference_issues(parsed, frozenset({"lookup", "undo"}))
        ]

    own = undo_step(id="a")
    assert issues(own, step("b")) == []  # its own output, and the input, are readable
    later = step("a") | {"compensate": {"delegate": "undo", "input": {"n": "/steps/b/output"}}}
    assert issues(later, step("b")) == [(("steps", 0, "compensate", "input", "n"), "unknown_step")]
    stranger = step("a") | {"compensate": {"delegate": "other", "input": {}}}
    assert issues(stranger, step("b")) == [(("steps", 0, "compensate", "delegate"), "not_pinned")]
