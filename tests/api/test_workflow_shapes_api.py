"""Conditional routing, parallel groups and handoff over HTTP (M6 Phase 3, memory mode)."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.delegation import AGENTS, EXECUTIONS, Handlers, body, published, settings

from run_agentic.main import create_app

ROUTE_OUTPUT = {
    "type": "object",
    "properties": {
        "echo": {
            "type": "object",
            "properties": {"route": {"enum": ["alpha", "beta"]}},
            "required": ["route"],
        }
    },
    "required": ["echo"],
}
CHOSEN = "/steps/route/output/echo/route"
ROUTER_WORKFLOW = {
    "steps": [
        {"id": "route", "delegate": "intent-router", "input": {"route": "/input/route"}},
        {
            "id": "alpha",
            "delegate": "alpha-lookup",
            "input": {"metric": "/input/metric"},
            "when": {"equals": [CHOSEN, "alpha"]},
        },
        {
            "id": "beta",
            "delegate": "beta-lookup",
            "input": {"metric": "/input/metric"},
            "when": {"equals": [CHOSEN, "beta"]},
        },
    ],
    "output": {
        "answer": {
            "first_of": ["/steps/alpha/output/echo", "/steps/beta/output/echo"],
        }
    },
}


@pytest.fixture
def handlers() -> Handlers:
    return Handlers()


@pytest.fixture
def api(handlers: Handlers) -> Iterator[TestClient]:
    app = create_app(settings(), python_handlers=handlers.registry())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def issues(response: Any) -> list[tuple[list[Any], str]]:
    return [(item["loc"], item["type"]) for item in response.json()["error"]["details"]]


def routed(api: TestClient) -> str:
    published(
        api, body("intent-router", input_schema={"type": "object"}, output_schema=ROUTE_OUTPUT)
    )
    published(api, body("alpha-lookup", "specialist", "python", handler="echo"))
    published(api, body("beta-lookup", "specialist", "python", handler="echo"))
    return published(
        api,
        body(
            "router-supervisor",
            "supervisor",
            "workflow",
            pins=(("intent-router", 1), ("alpha-lookup", 1), ("beta-lookup", 1)),
            runtime_config=ROUTER_WORKFLOW,
        ),
    )


def children(api: TestClient, parent_id: str) -> list[dict[str, Any]]:
    found = api.get(EXECUTIONS, params={"parent_execution_id": parent_id}).json()
    return [item["agent_key"] for item in found["items"]]  # type: ignore[misc]


@pytest.mark.parametrize(("choice", "branch"), [("alpha", "alpha-lookup"), ("beta", "beta-lookup")])
def test_each_choice_runs_its_own_branch(
    api: TestClient, handlers: Handlers, choice: str, branch: str
) -> None:
    supervisor = routed(api)

    response = api.post(
        f"{AGENTS}/{supervisor}/execute", json={"input": {"route": choice, "metric": "m"}}
    )

    assert response.status_code == 200, response.text
    run = response.json()
    assert run["output"] == {"answer": {"metric": "m"}}
    assert [(d["step"], d["agent_key"]) for d in run["delegations"]] == [
        ("route", "intent-router"),
        (choice, branch),
    ]
    assert sorted(children(api, run["execution_id"])) == sorted(["intent-router", branch])
    assert handlers.calls == [(branch, 1)]


def test_an_invalid_route_dispatches_nothing_after_the_router(
    api: TestClient, handlers: Handlers
) -> None:
    supervisor = routed(api)

    response = api.post(
        f"{AGENTS}/{supervisor}/execute", json={"input": {"route": "gamma", "metric": "m"}}
    )

    assert response.status_code == 500  # an invalid agent output is a server-side failure
    assert response.json()["error"]["code"] == "AGENT_OUTPUT_INVALID"
    (failed,) = api.get(EXECUTIONS, params={"agent_id": supervisor, "status": "failed"}).json()[
        "items"
    ]
    parent = api.get(f"{EXECUTIONS}/{failed['execution_id']}").json()
    (made,) = parent["delegations"]
    assert (made["agent_key"], made["outcome"], made["dispatched"]) == (
        "intent-router",
        "failed",
        True,
    )  # the router ran
    assert children(api, failed["execution_id"]) == ["intent-router"]
    assert handlers.calls == []  # no downstream specialist handler ran


# --- publication ---------------------------------------------------------------------------------


def workflow_body(
    key: str, steps: list[dict[str, Any]], output: Any, *pins: str, **more: Any
) -> Any:
    return body(
        key,
        "supervisor",
        "workflow",
        pins=tuple((pin, 1) for pin in pins),
        runtime_config={"steps": steps, **({} if output is None else {"output": output})},
        **more,
    )


def branch(step_id: str, delegate: str = "worker", **inputs: str) -> dict[str, Any]:
    return {"id": step_id, "delegate": delegate, "input": inputs}


def publish_attempt(api: TestClient, payload: dict[str, Any]) -> Any:
    created = api.post(AGENTS, json=payload)
    assert created.status_code == 201, created.text
    agent_id = created.json()["agent"]["id"]
    return api.post(f"{AGENTS}/{agent_id}/versions/1/publish", json={"expected_revision": 1})


def test_a_branch_cannot_read_a_sibling(api: TestClient) -> None:
    published(api, body("worker", "specialist", "python"))
    payload = workflow_body(
        "reader",
        [{"parallel": [branch("one"), branch("two", x="/steps/one/output")]}],
        {},
        "worker",
    )
    response = publish_attempt(api, payload)
    assert response.status_code == 422
    assert issues(response) == [
        (["runtime_config", "steps", 0, "parallel", 1, "input", "x"], "unknown_step")
    ]


def test_a_later_step_may_read_every_branch_of_an_earlier_group(api: TestClient) -> None:
    published(api, body("worker", "specialist", "python"))
    payload = workflow_body(
        "joiner",
        [
            {"parallel": [branch("one"), branch("two")]},
            branch("three", x="/steps/one/output", y="/steps/two/output"),
        ],
        {"all": {"first_of": ["/steps/three/output", "/input"]}},
        "worker",
    )
    assert publish_attempt(api, payload).status_code == 200


@pytest.mark.parametrize(
    ("steps", "output", "loc", "kind"),
    [
        (  # a condition may only read what runs before the step
            [branch("one") | {"when": {"exists": "/steps/two/output"}}, branch("two")],
            {},
            ["runtime_config", "steps", 0, "when"],
            "unknown_step",
        ),
        (  # a handoff is last
            [{"id": "end", "handoff": "worker", "input": {}}, branch("two")],
            None,
            ["runtime_config", "steps", 0],
            "handoff",
        ),
        (  # ... and has no output mapping
            [{"id": "end", "handoff": "worker", "input": {}}],
            {},
            ["runtime_config", "output"],
            "handoff",
        ),
        (  # ... and is not conditional, nor inside a group
            [{"id": "end", "handoff": "worker", "input": {}, "when": {"exists": "/input"}}],
            None,
            ["runtime_config", "steps", 0, "when"],
            "handoff",
        ),
        (
            [{"parallel": [branch("one"), {"id": "end", "handoff": "worker", "input": {}}]}],
            {},
            ["runtime_config", "steps", 0, "parallel", 1, "handoff"],
            "handoff",
        ),
        (  # the same step ID twice, also across a group, would make the merge ambiguous
            [{"parallel": [branch("one"), branch("one")]}],
            {},
            ["runtime_config", "steps", 0, "parallel", 1, "id"],
            "duplicate",
        ),
        (  # a handoff to an agent that is not pinned
            [{"id": "end", "handoff": "stranger", "input": {}}],
            None,
            ["runtime_config", "steps", 0, "handoff"],
            "not_pinned",
        ),
        (  # an output may only read what ran
            [branch("one")],
            {"x": {"first_of": ["/steps/two/output"]}},
            ["runtime_config", "output", "x", "first_of", 0],
            "unknown_step",
        ),
    ],
)
def test_the_new_shapes_are_checked_before_they_can_run(
    api: TestClient, steps: list[dict[str, Any]], output: Any, loc: list[Any], kind: str
) -> None:
    published(api, body("worker", "specialist", "python"))
    response = api.post(AGENTS, json=workflow_body("subject", steps, output, "worker"))
    if response.status_code == 201:  # the rule belongs to publication, not to the draft
        agent_id = response.json()["agent"]["id"]
        response = api.post(
            f"{AGENTS}/{agent_id}/versions/1/publish", json={"expected_revision": 1}
        )
    assert response.status_code == 422, response.text
    assert issues(response) == [(loc, kind)]


def test_a_handoff_needs_the_same_output_schema(api: TestClient) -> None:
    published(api, body("worker", "specialist", "python", output_schema={"type": "object"}))
    payload = workflow_body(
        "closer",
        [{"id": "end", "handoff": "worker", "input": {}}],
        None,
        "worker",
        output_schema={"type": "object", "required": ["x"]},
    )
    response = publish_attempt(api, payload)
    assert response.status_code == 422
    assert issues(response) == [(["runtime_config", "steps", 0, "handoff"], "handoff_schema")]

    same = workflow_body(
        "closer-two", [{"id": "end", "handoff": "worker", "input": {}}], None, "worker"
    )
    assert publish_attempt(api, same).status_code == 200


def test_a_workflow_limit_must_be_a_positive_whole_number(api: TestClient) -> None:
    published(api, body("worker", "specialist", "python"))
    payload = workflow_body("limited", [branch("one")], {}, "worker")
    payload["config"]["runtime_config"]["limits"] = {"max_parallel": 0}
    response = api.post(AGENTS, json=payload)
    assert response.status_code == 422
    assert issues(response) == [(["runtime_config", "limits", "max_parallel"], "limit")]
