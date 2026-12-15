"""Supervisors over HTTP: register, publish, and refuse to execute without a delegation store
(the PostgreSQL situation until M6 Phase 4). Delegation itself: ``test_delegation_api.py``."""

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from run_agentic.api.container import build_memory_persistence
from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.core.config import Settings
from run_agentic.main import create_app

AGENTS = "/api/v1/agents"
ANY = {"type": "object"}
CALLS: list[str] = []


async def counting(request: HandlerRequest) -> HandlerResult:
    CALLS.append(request.agent_key)
    return HandlerResult(dict(request.input))


@pytest.fixture
def api() -> Iterator[TestClient]:
    yield from _client(with_delegations=True)


@pytest.fixture
def api_without_delegations() -> Iterator[TestClient]:
    yield from _client(with_delegations=False)


def _client(*, with_delegations: bool) -> Iterator[TestClient]:
    CALLS.clear()
    settings = Settings(
        _env_file=None,
        environment="test",
        log_format="console",
        llm_providers="fake",
        llm_allowed_models="fake:*",
    )
    persistence = build_memory_persistence(settings)
    if not with_delegations:
        persistence = replace(persistence, delegations=None)
    app = create_app(settings, python_handlers={"counting": counting}, persistence=persistence)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


RUNTIME_CONFIGS: dict[str, dict[str, Any]] = {
    "mock": {},
    "python": {"handler": "counting"},
    "llm": {
        "llm_config_version": 1,
        "instructions": "Echo the input.",
        "model": {"provider": "fake", "name": "echo"},
        "generation": {"max_output_tokens": 100},
    },
}


def body(
    key: str,
    role: str = "specialist",
    runtime: str = "mock",
    *,
    delegates: list[tuple[str, int]] | None = None,
    runtime_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pins = [{"key": k, "version": v} for k, v in delegates or []]
    if runtime_config is None:
        if runtime == "workflow":
            target = pins[0]["key"] if pins else "nobody"
            runtime_config = {
                "steps": [{"id": "lookup", "delegate": target, "input": {"q": "/input/q"}}],
                "output": {"answer": "/steps/lookup/output"},
            }
        else:
            runtime_config = RUNTIME_CONFIGS[runtime]
    config: dict[str, Any] = {
        "display_name": key,
        "input_schema": ANY,
        "output_schema": ANY,
        "runtime_config": runtime_config,
    }
    if delegates is not None:
        config["delegates"] = pins
    return {"key": key, "runtime_type": runtime, "role": role, "config": config}


def register(api: TestClient, payload: dict[str, Any]) -> str:
    response = api.post(AGENTS, json=payload)
    assert response.status_code == 201, response.text
    return response.json()["agent"]["id"]


def publish(api: TestClient, agent_id: str, number: int = 1, revision: int = 1) -> Any:
    return api.post(
        f"{AGENTS}/{agent_id}/versions/{number}/publish", json={"expected_revision": revision}
    )


def published(api: TestClient, payload: dict[str, Any]) -> str:
    agent_id = register(api, payload)
    response = publish(api, agent_id)
    assert response.status_code == 200, response.text
    return agent_id


def supervisor(key: str, *pins: tuple[str, int], runtime: str = "workflow") -> dict[str, Any]:
    return body(key, "supervisor", runtime, delegates=list(pins))


def issues(response: Any) -> list[tuple[list[Any], str]]:
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_AGENT_CONFIGURATION"
    return [(d["loc"], d["type"]) for d in error["details"]]


def history(api: TestClient) -> list[dict[str, Any]]:
    return api.get("/api/v1/executions").json()["items"]


# --- registration and publication ---------------------------------------------------------------


@pytest.mark.parametrize("runtime", ["workflow", "python"])
def test_a_supervisor_pins_a_published_specialist(api: TestClient, runtime: str) -> None:
    published(api, body("lookup"))
    agent_id = published(api, supervisor("boss", ("lookup", 1), runtime=runtime))
    agent = api.get(f"{AGENTS}/{agent_id}").json()
    assert (agent["role"], agent["status"], agent["runtime_type"]) == (
        "supervisor",
        "published",
        runtime,
    )
    config = api.get(f"{AGENTS}/{agent_id}/versions/1").json()["config"]
    assert config["delegates"] == [{"key": "lookup", "version": 1}]
    assert config["config_schema_version"] == 3


def test_a_draft_may_pin_what_does_not_exist_yet(api: TestClient) -> None:
    agent_id = register(api, supervisor("boss", ("later", 1)))
    assert issues(publish(api, agent_id)) == [(["delegates", 0, "key"], "not_found")]
    published(api, body("later"))
    assert publish(api, agent_id).status_code == 200


def test_publication_refuses_every_ineligible_delegate(api: TestClient) -> None:
    register(api, body("unpublished"))
    published(api, body("plain", "standalone"))
    gone = published(api, body("retired"))
    api.post(f"{AGENTS}/{gone}/versions/1/archive", json={"expected_revision": 2})
    payload = body(
        "boss",
        "supervisor",
        "python",
        delegates=[("unknown", 1), ("unpublished", 1), ("retired", 1), ("plain", 1), ("boss", 1)],
    )
    assert issues(publish(api, register(api, payload))) == [
        (["delegates", 0, "key"], "not_found"),
        (["delegates", 1, "version"], "not_published"),
        (["delegates", 2, "version"], "archived"),
        (["delegates", 3, "key"], "wrong_role"),
        (["delegates", 4, "key"], "self_reference"),
    ]


def test_publication_limits_depth(api: TestClient) -> None:
    published(api, body("leaf"))
    for key, below in (("one", "leaf"), ("two", "one"), ("three", "two")):
        published(api, supervisor(key, (below, 1), runtime="python"))
    agent_id = register(api, supervisor("boss", ("three", 1)))
    assert issues(publish(api, agent_id)) == [(["delegates", 0, "key"], "depth_exceeded")]


def test_publication_refuses_a_step_that_is_not_pinned(api: TestClient) -> None:
    published(api, body("lookup"))
    payload = supervisor("boss", ("lookup", 1))
    payload["config"]["runtime_config"]["steps"][0]["delegate"] = "other"
    agent_id = register(api, payload)  # the draft is only checked for shape
    assert issues(publish(api, agent_id)) == [
        (["runtime_config", "steps", 0, "delegate"], "not_pinned")
    ]


def test_a_draft_refuses_bad_shape_and_bad_roles(api: TestClient) -> None:
    response = api.post(AGENTS, json=body("s", "standalone", delegates=[("lookup", 1)]))
    assert response.status_code == 422
    assert issues(api.post(AGENTS, json=body("x-one", "standalone", delegates=[("aa", 1)]))) == [
        (["delegates"], "unsupported")
    ]
    assert issues(api.post(AGENTS, json=body("x-two", "supervisor", "mock"))) == [
        (["runtime_type"], "unsupported"),
        (["delegates"], "missing"),
    ]
    duplicate = supervisor("x-three", ("aa", 1), ("aa", 2))
    assert issues(api.post(AGENTS, json=duplicate)) == [(["delegates", 1, "key"], "duplicate")]
    unsupported = supervisor("x-four", ("aa", 1))
    unsupported["config"]["runtime_config"]["steps"][0]["compensate"] = {}
    assert issues(api.post(AGENTS, json=unsupported)) == [
        (["runtime_config", "steps", 0], "extra_forbidden")
    ]
    assert api.get(AGENTS).json()["total"] == 0


def test_a_draft_update_applies_the_same_rules(api: TestClient) -> None:
    agent_id = register(api, supervisor("boss", ("lookup", 1)))
    config = supervisor("boss", ("lookup", 1))["config"] | {"delegates": []}
    response = api.put(
        f"{AGENTS}/{agent_id}/versions/1", json={"expected_revision": 1, "config": config}
    )
    assert issues(response) == [(["delegates"], "missing")]


# --- execution boundary -------------------------------------------------------------------------


@pytest.mark.parametrize("runtime", ["workflow", "python"])
def test_a_supervisor_is_refused_before_anything_happens(
    api_without_delegations: TestClient, runtime: str
) -> None:
    api = api_without_delegations
    published(api, body("lookup", runtime="python"))
    agent_id = published(api, supervisor("boss", ("lookup", 1), runtime=runtime))
    for request in ({"input": {"q": 1}}, {"input": {"q": 1}, "version": 1}):
        response = api.post(f"{AGENTS}/{agent_id}/execute", json=request)
        assert response.status_code == 503, response.text
        assert response.json()["error"] == {
            "code": "ORCHESTRATION_UNAVAILABLE",
            "message": "Supervisor execution is not available yet.",
            "correlation_id": response.headers["X-Correlation-ID"],
        }
    assert CALLS == []
    assert history(api) == []


@pytest.mark.parametrize("runtime", ["mock", "python", "llm"])
@pytest.mark.parametrize("role", ["standalone", "specialist"])
def test_other_agents_execute_and_are_recorded(api: TestClient, role: str, runtime: str) -> None:
    agent_id = published(api, body("worker", role, runtime))
    response = api.post(f"{AGENTS}/{agent_id}/execute", json={"input": {"q": 1}})
    assert response.status_code == 200, response.text
    (record,) = history(api)
    assert (record["agent_key"], record["status"]) == ("worker", "completed")
    expected = ["worker"] if runtime == "python" else []
    assert expected == CALLS
