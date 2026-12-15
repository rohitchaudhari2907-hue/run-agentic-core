"""Retries and compensation as an API client sees them (M6 Phase 5, memory mode)."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.delegation import AGENTS, EXECUTIONS, Handlers, body, make_flaky, published, settings

from run_agentic.main import create_app

ECHO = "/steps/{}/output/echo"


@pytest.fixture
def handlers() -> Handlers:
    return Handlers()


@pytest.fixture
def api(handlers: Handlers) -> Iterator[TestClient]:
    app = create_app(settings(), python_handlers=handlers.registry())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def supervisor(*items: dict[str, Any], pins: tuple[str, ...], **workflow: Any) -> dict[str, Any]:
    config = {"steps": list(items), "output": {"answer": ECHO.format("lookup")}, **workflow}
    return body(
        "retry-boss",
        "supervisor",
        "workflow",
        pins=tuple((pin, 1) for pin in pins),
        runtime_config=config,
    )


def lookup(**extra: Any) -> dict[str, Any]:
    return {"id": "lookup", "delegate": "datapoint-lookup", "input": {"n": "/input/n"}} | extra


def rows(api: TestClient, agent_id: str) -> list[dict[str, Any]]:
    (item,) = api.get(EXECUTIONS, params={"agent_id": agent_id}).json()["items"]
    return list(api.get(f"{EXECUTIONS}/{item['execution_id']}").json()["delegations"])


def test_a_retried_delegation_shows_both_attempts_and_the_link(
    api: TestClient, handlers: Handlers
) -> None:
    published(api, body("datapoint-lookup", "specialist", "python", handler="echo"))
    boss = published(api, supervisor(lookup(max_attempts=2), pins=("datapoint-lookup",)))
    make_flaky(api.app.state.container).fail_create = 1  # a transient storage failure, once

    response = api.post(f"{AGENTS}/{boss}/execute", json={"input": {"n": "7"}})

    assert response.status_code == 200, response.text
    first, second = response.json()["delegations"]
    assert (first["attempt"], first["retry_of"], first["mode"]) == (1, None, "forward")
    assert (first["outcome"], first["dispatched"], first["child_execution_id"]) == (
        "not_dispatched",
        False,
        None,
    )
    assert first["error_code"] == "PERSISTENCE_UNAVAILABLE"
    assert (second["attempt"], second["retry_of"], second["outcome"]) == (2, 1, "succeeded")
    assert second["child_execution_id"] is not None
    assert handlers.calls == [("datapoint-lookup", 1)]  # the specialist ran once
    assert rows(api, boss) == response.json()["delegations"]  # the saved history says the same


def test_a_compensation_is_labelled_and_names_the_step_it_undoes(
    api: TestClient, handlers: Handlers
) -> None:
    published(api, body("datapoint-lookup", "specialist", "python", handler="echo"))
    published(api, body("undo-lookup", "specialist", "python", handler="echo"))
    published(api, body("explode", "specialist", "python", handler="boom"))
    undo = {"delegate": "undo-lookup", "input": {"undo": ECHO.format("lookup")}}
    boss = published(
        api,
        supervisor(
            lookup(compensate=undo),
            {"id": "after", "delegate": "explode", "input": {"n": "/input/n"}},
            pins=("datapoint-lookup", "undo-lookup", "explode"),
            on_error="compensate",
        ),
    )

    response = api.post(f"{AGENTS}/{boss}/execute", json={"input": {"n": "7"}})

    assert response.status_code == 500  # the original failure, not anything about the undo
    assert response.json()["error"]["code"] == "AGENT_EXECUTION_FAILED"
    forward, failed, undone = rows(api, boss)
    assert [
        (r["step"], r["mode"], r["compensates"], r["outcome"]) for r in (forward, failed, undone)
    ] == [
        ("lookup", "forward", None, "succeeded"),
        ("after", "forward", None, "failed"),
        ("lookup", "compensation", 1, "succeeded"),
    ]
    assert undone["agent_key"] == "undo-lookup"
    assert [call[0] for call in handlers.calls] == ["datapoint-lookup", "explode", "undo-lookup"]


def test_a_compensation_needs_its_policy_and_a_retry_needs_a_valid_count(api: TestClient) -> None:
    published(api, body("datapoint-lookup", "specialist", "python", handler="echo"))
    undo = {"delegate": "datapoint-lookup", "input": {}}
    without_policy = api.post(
        AGENTS, json=supervisor(lookup(compensate=undo), pins=("datapoint-lookup",))
    )
    assert without_policy.status_code == 422
    assert without_policy.json()["error"]["details"][0]["loc"][-1] == "on_error"
    too_many = api.post(AGENTS, json=supervisor(lookup(max_attempts=4), pins=("datapoint-lookup",)))
    assert too_many.status_code == 422
    assert too_many.json()["error"]["details"][0]["loc"][-1] == "max_attempts"
