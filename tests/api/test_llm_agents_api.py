"""LLM agents over HTTP with the offline fake provider (model name selects the behaviour)."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.llm import SENTINEL

from run_agentic.core.config import Settings
from run_agentic.main import create_app

BASE = "/api/v1"
ECHO_OUTPUT: dict[str, Any] = {
    "type": "object",
    "properties": {"echo": {"type": "object"}},
    "required": ["echo"],
}
INPUT: dict[str, Any] = {
    "type": "object",
    "properties": {"question": {"type": "string"}},
    "required": ["question"],
    "additionalProperties": False,
}


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "llm_providers": "fake",
        "llm_allowed_models": "fake:*",
        "llm_min_attempt_seconds": 0.1,
        "llm_validation_reserve_seconds": 0.1,
        "llm_retry_base_delay_seconds": 0,
        "llm_retry_max_delay_seconds": 0,
        "execution_timeout_seconds": 3,
    }
    values.update(overrides)
    return Settings(_env_file=None, environment="test", log_format="console", **values)


@pytest.fixture
def api() -> Iterator[TestClient]:
    with TestClient(create_app(make_settings()), raise_server_exceptions=False) as client:
        yield client


def body(model: str = "echo", *, key: str = "llm-agent", **config: Any) -> dict[str, Any]:
    runtime_config = {
        "llm_config_version": 1,
        "model": {"provider": "fake", "name": model},
        "instructions": f"Answer. {SENTINEL}",
        "generation": {"max_output_tokens": 100},
    }
    runtime_config.update(config.pop("runtime_config", {}))
    return {
        "key": key,
        "runtime_type": "llm",
        "config": {
            "display_name": "LLM agent",
            "description": "d",
            "input_schema": INPUT,
            "output_schema": config.pop("output_schema", ECHO_OUTPUT),
            "runtime_config": runtime_config,
            **config,
        },
    }


def publish(client: TestClient, created: dict[str, Any]) -> Any:
    return client.post(
        f"{BASE}/agents/{created['agent']['id']}/versions/1/publish",
        json={"expected_revision": created["version"]["revision"]},
    )


def agent(client: TestClient, model: str = "echo", **config: Any) -> str:
    response = client.post(f"{BASE}/agents", json=body(model, **config))
    assert response.status_code == 201, response.text
    assert publish(client, response.json()).status_code == 200
    return str(response.json()["agent"]["id"])


def run(client: TestClient, agent_id: str) -> Any:
    return client.post(f"{BASE}/agents/{agent_id}/execute", json={"input": {"question": "hi"}})


def history(client: TestClient, execution_id: str) -> dict[str, Any]:
    response = client.get(f"{BASE}/executions/{execution_id}")
    assert response.status_code == 200
    return dict(response.json())


def test_llm_execution_reports_model_usage_and_attempts(api: TestClient) -> None:
    response = run(api, agent(api))
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["output"] == {"echo": {"question": "hi"}}
    assert data["status"] == "completed"
    assert data["model"] == {
        "provider": "fake",
        "name": "echo",
        "response_model": "echo-0001",
        "fallback_used": False,
    }
    assert data["attempt_count"] == 1
    assert data["usage_status"] == "reported"
    assert (
        data["usage"]["total_tokens"]
        == data["usage"]["input_tokens"] + data["usage"]["output_tokens"]
    )
    assert data["cost"] is None  # no price table is configured: unknown, not zero
    recorded = history(api, data["execution_id"])
    assert recorded["status"] == "completed"
    assert recorded["version"] == data["version"]
    assert recorded["usage"]["input_tokens"] == data["usage"]["input_tokens"]
    assert SENTINEL not in str(recorded) + response.text


def test_unreported_usage_is_null_over_http_and_in_history(api: TestClient) -> None:
    data = run(api, agent(api, "no-usage")).json()
    assert data["status"] == "completed"
    assert data["usage"] is None
    assert data["usage_status"] == "unknown"
    assert history(api, data["execution_id"])["usage"] is None


def test_non_llm_responses_are_unchanged() -> None:
    from support.handlers import ALL
    from support.wiring import OUTPUT_SCHEMA, TEXT_SCHEMA

    app = create_app(make_settings(), python_handlers=ALL)
    with TestClient(app, raise_server_exceptions=False) as client:
        created = client.post(
            f"{BASE}/agents",
            json={
                "key": "echo-agent",
                "runtime_type": "python",
                "config": {
                    "display_name": "Echo",
                    "input_schema": TEXT_SCHEMA,
                    "output_schema": OUTPUT_SCHEMA,
                    "runtime_config": {"handler": "echo"},
                },
            },
        ).json()
        assert publish(client, created).status_code == 200
        data = client.post(
            f"{BASE}/agents/{created['agent']['id']}/execute", json={"input": {"text": "x"}}
        ).json()
    assert data["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    assert data["model"] is None
    assert data["usage_status"] is None
    assert data["attempt_count"] is None
    assert data["cost"] is None


@pytest.mark.parametrize(
    ("model", "status", "code"),
    [
        ("refuse", 422, "LLM_REFUSED"),
        ("filter", 422, "LLM_CONTENT_FILTERED"),
        ("truncate", 502, "LLM_OUTPUT_INCOMPLETE"),
        ("invalid", 500, "AGENT_OUTPUT_INVALID"),
        ("auth", 503, "LLM_PROVIDER_AUTH_FAILED"),
        ("rate-limit", 503, "LLM_RATE_LIMITED"),
        ("quota", 503, "LLM_QUOTA_EXHAUSTED"),
        ("down", 503, "LLM_PROVIDER_UNAVAILABLE"),
        ("bad", 502, "LLM_REQUEST_REJECTED"),
        ("too-large", 422, "LLM_INPUT_TOO_LARGE"),
        ("drop", 502, "LLM_OUTCOME_UNKNOWN"),
    ],
)
def test_failures_map_to_http_and_never_to_a_completed_execution(
    api: TestClient, model: str, status: int, code: str
) -> None:
    response = run(api, agent(api, model))
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert SENTINEL not in response.text
    listed = api.get(f"{BASE}/executions").json()["items"]
    assert [item["status"] for item in listed] == ["failed"]
    assert listed[0]["error_code"] == code


def test_rate_limit_responses_carry_retry_after(api: TestClient) -> None:
    response = run(api, agent(api, "rate-limit"))
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"


def test_a_hung_provider_is_a_gateway_timeout(api: TestClient) -> None:
    response = run(api, agent(api, "hang", execution={"timeout_seconds": 1}))
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "AGENT_TIMEOUT"
    assert [i["status"] for i in api.get(f"{BASE}/executions").json()["items"]] == ["timed_out"]


def test_output_that_fails_the_schema_is_not_a_success(api: TestClient) -> None:
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
    }
    response = run(api, agent(api, "echo", output_schema=schema))  # echo returns {"echo": ...}
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "AGENT_OUTPUT_INVALID"
    assert [i["status"] for i in api.get(f"{BASE}/executions").json()["items"]] == ["failed"]


# --- draft save versus publish ---------------------------------------------------------------


def test_drafts_can_be_saved_for_a_route_that_is_not_yet_allowed() -> None:
    settings = make_settings(llm_allowed_models="fake:something-else")
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        created = client.post(f"{BASE}/agents", json=body("echo"))
        assert created.status_code == 201  # draft save does not need the allowlist
        rejected = publish(client, created.json())
        assert rejected.status_code == 422
        details = rejected.json()["error"]["details"]
        assert {
            "loc": ["runtime_config", "model", "name"],
            "msg": "Model is not in the allowlist.",
            "type": "not_allowed",
        } in details


def test_publish_requires_an_enabled_provider() -> None:
    with TestClient(
        create_app(make_settings(llm_providers="")), raise_server_exceptions=False
    ) as c:
        created = c.post(f"{BASE}/agents", json=body("echo")).json()
        rejected = publish(c, created)
    assert rejected.status_code == 422
    assert rejected.json()["error"]["details"][0]["type"] == "not_enabled"


@pytest.mark.parametrize(
    ("override", "location"),
    [
        ({"runtime_config": {"api_key": "x"}}, ["runtime_config"]),
        (
            {"runtime_config": {"instructions": "use sk-ABCDEFGHIJKLMNOPQRSTUVWX"}},
            ["runtime_config", "instructions"],
        ),
        (
            {"runtime_config": {"generation": {"max_output_tokens": 999_999}}},
            ["runtime_config", "generation", "max_output_tokens"],
        ),
        (
            {"runtime_config": {"model": {"provider": "nope", "name": "m"}}},
            ["runtime_config", "model", "provider"],
        ),
    ],
)
def test_invalid_draft_configs_are_rejected_without_echoing_values(
    api: TestClient, override: dict[str, Any], location: list[str]
) -> None:
    response = api.post(f"{BASE}/agents", json=body("echo", **override))
    assert response.status_code == 422
    assert location in [d["loc"] for d in response.json()["error"]["details"]]
    assert "sk-ABCDEF" not in response.text


def test_runtime_discovery_lists_the_llm_runtime_without_credentials(api: TestClient) -> None:
    items = {i["type"]: i for i in api.get(f"{BASE}/runtimes").json()["items"]}
    details = items["llm"]["details"]
    assert details["enabled_providers"] == [{"provider": "fake", "configured": True}]
    assert details["fallback_enabled"] is False
    assert items["llm"]["runtime_config_schema"]["required"][:2] == ["llm_config_version", "model"]
