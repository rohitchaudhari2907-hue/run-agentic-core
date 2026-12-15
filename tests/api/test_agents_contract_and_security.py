import asyncio
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.handlers import ALL, SECRET
from support.wiring import ANY_OBJECT, OUTPUT_SCHEMA, TEXT_SCHEMA

from run_agentic.core.config import Settings
from run_agentic.domain.errors import AgentExecutionError
from run_agentic.main import create_app

BASE = "/api/v1"

APPROVED_OPERATIONS = {
    # M1 (unchanged)
    ("GET", "/api/v1/health"),
    ("POST", "/api/v1/agents/mock/execute"),
    # M2 approved plan: 12 operations
    ("POST", "/api/v1/agents"),  # registration
    ("GET", "/api/v1/agents"),  # listing and search
    ("GET", "/api/v1/agents/{agent_id}"),  # retrieval
    ("POST", "/api/v1/agents/{agent_id}/archive"),  # agent archival
    ("GET", "/api/v1/agents/{agent_id}/versions"),  # version listing
    ("GET", "/api/v1/agents/{agent_id}/versions/{number}"),  # version retrieval
    ("POST", "/api/v1/agents/{agent_id}/versions"),  # draft creation
    ("PUT", "/api/v1/agents/{agent_id}/versions/{number}"),  # draft update
    ("POST", "/api/v1/agents/{agent_id}/versions/{number}/publish"),  # publication
    ("POST", "/api/v1/agents/{agent_id}/versions/{number}/archive"),  # version archival
    ("POST", "/api/v1/agents/{agent_id}/execute"),  # dynamic execution
    ("GET", "/api/v1/runtimes"),  # runtime discovery
}
# M3 (specification 003): read-only execution history and readiness. The M1/M2 set above is
# untouched; these are the only operations M3 adds.
M3_APPROVED_OPERATIONS = {
    ("GET", "/api/v1/health/ready"),
    ("GET", "/api/v1/executions"),
    ("GET", "/api/v1/executions/{execution_id}"),
}

# M5 Phase 1 (specification 005): the Prompt Registry. Everything above is untouched; the baseline
# comparison in ``test_openapi_compatibility.py`` proves it against the released v0.4.0 contract.
# M6 Phase 6 (specification 006, section 8): resume a suspended workflow run.
M6_APPROVED_OPERATIONS = {("POST", "/api/v1/executions/{execution_id}/resume")}
M5_APPROVED_OPERATIONS = {
    ("POST", "/api/v1/prompts"),
    ("GET", "/api/v1/prompts"),
    ("GET", "/api/v1/prompts/{prompt_id}"),
    ("POST", "/api/v1/prompts/{prompt_id}/archive"),
    ("GET", "/api/v1/prompts/{prompt_id}/versions"),
    ("POST", "/api/v1/prompts/{prompt_id}/versions"),
    ("GET", "/api/v1/prompts/{prompt_id}/versions/{number}"),
    ("PUT", "/api/v1/prompts/{prompt_id}/versions/{number}"),
    ("POST", "/api/v1/prompts/{prompt_id}/versions/{number}/publish"),
    ("POST", "/api/v1/prompts/{prompt_id}/versions/{number}/archive"),
    ("POST", "/api/v1/prompts/{prompt_id}/versions/{number}/render"),
    # M5 Phase 4: the Tool Registry (management only; there is no invoke operation)
    ("POST", "/api/v1/tools"),
    ("GET", "/api/v1/tools"),
    ("GET", "/api/v1/tools/kinds"),
    ("GET", "/api/v1/tools/{tool_id}"),
    ("POST", "/api/v1/tools/{tool_id}/archive"),
    ("GET", "/api/v1/tools/{tool_id}/versions"),
    ("POST", "/api/v1/tools/{tool_id}/versions"),
    ("GET", "/api/v1/tools/{tool_id}/versions/{number}"),
    ("PUT", "/api/v1/tools/{tool_id}/versions/{number}"),
    ("POST", "/api/v1/tools/{tool_id}/versions/{number}/publish"),
    ("POST", "/api/v1/tools/{tool_id}/versions/{number}/archive"),
}


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, environment="test", log_format="console", **overrides)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(
        create_app(settings(), python_handlers=ALL), raise_server_exceptions=False
    ) as c:
        yield c


def test_openapi_operations_match_the_approved_plan_exactly(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    operations = {
        (method.upper(), path)
        for path, item in spec["paths"].items()
        for method in item
        if method in {"get", "post", "put", "patch", "delete"}
    }
    assert operations == (
        APPROVED_OPERATIONS
        | M3_APPROVED_OPERATIONS
        | M5_APPROVED_OPERATIONS
        | M6_APPROVED_OPERATIONS
    )
    # 12 M2 + 2 preserved M1 operations, plus 3 M3, 11 prompt and 11 tool operations
    assert len(operations) == 14 + 3 + 11 + 11 + 1
    assert len(spec["paths"]) == 11 + 3 + 8 + 8 + 1  # distinct URL paths


def test_error_details_are_bounded(client: TestClient) -> None:
    payload = {
        "key": "bounded-agent",
        "runtime_type": "mock",
        "config": {"display_name": "x", "input_schema": {}, "output_schema": {}},
        **{f"unknown_{i}": 1 for i in range(500)},
    }
    response = client.post(f"{BASE}/agents", json=payload)
    assert response.status_code == 422
    assert len(response.json()["error"]["details"]) == 50
    long_key = client.post(f"{BASE}/agents", json={"k" * 5000: 1})
    assert all(len(str(p)) <= 100 for d in long_key.json()["error"]["details"] for p in d["loc"])


def test_nothing_sensitive_reaches_the_logs(caplog: pytest.LogCaptureFixture) -> None:
    config = {
        "display_name": "Logging check",
        "description": f"desc {SECRET}",
        "input_schema": {**TEXT_SCHEMA, "title": SECRET},
        "output_schema": {**OUTPUT_SCHEMA, "title": SECRET},
        "runtime_config": {"handler": "echo"},
    }
    bad_schema = {**ANY_OBJECT, "properties": {SECRET: {"pattern": SECRET}}}
    with (
        caplog.at_level(logging.DEBUG),
        TestClient(
            create_app(settings(), python_handlers=ALL), raise_server_exceptions=False
        ) as api,
    ):
        created = api.post(
            f"{BASE}/agents", json={"key": "log-agent", "runtime_type": "python", "config": config}
        ).json()
        api.post(
            f"{BASE}/agents",
            json={
                "key": "log-bad",
                "runtime_type": "python",
                "config": {**config, "input_schema": bad_schema},
            },
        )
        agent_id = created["agent"]["id"]
        api.post(
            f"{BASE}/agents/{agent_id}/versions/1/publish",
            json={"expected_revision": created["version"]["revision"]},
        )
        api.post(f"{BASE}/agents/{agent_id}/execute", json={"input": {"text": SECRET}})
        api.post(f"{BASE}/agents/{agent_id}/execute", json={"input": {"text": 1, SECRET: SECRET}})
        boom = {**config, "runtime_config": {"handler": "boom"}}
        failing = api.post(
            f"{BASE}/agents", json={"key": "log-boom", "runtime_type": "python", "config": boom}
        ).json()
        api.post(
            f"{BASE}/agents/{failing['agent']['id']}/versions/1/publish",
            json={"expected_revision": 1},
        )
        api.post(f"{BASE}/agents/{failing['agent']['id']}/execute", json={"input": {"text": "x"}})
    assert "request completed" in caplog.text  # logging was active
    assert SECRET not in caplog.text
    assert "SECRET" not in " ".join(str(r.__dict__) for r in caplog.records)


def test_registries_are_frozen_after_startup_and_shutdown_releases_workers() -> None:
    app = create_app(settings(), python_handlers=ALL)
    container = app.state.container
    assert container.handler_registry.is_frozen
    assert container.handler_registry.keys() == tuple(sorted(ALL))
    with TestClient(app):
        assert container.validation_executor.in_flight == 0
    assert asyncio.run(_run_after_shutdown(container)) is True


async def _run_after_shutdown(container: Any) -> bool:
    with pytest.raises(AgentExecutionError):
        await container.validation_executor.run(lambda: None)
    return True


def test_runtime_and_handler_registration_has_no_http_surface(client: TestClient) -> None:
    for method, path in [
        ("POST", f"{BASE}/runtimes"),
        ("PUT", f"{BASE}/runtimes"),
        ("POST", f"{BASE}/handlers"),
        ("POST", f"{BASE}/runtimes/python/handlers"),
    ]:
        assert client.request(method, path, json={"key": "x"}).status_code in {404, 405}


def test_pagination_envelope_and_location_headers(client: TestClient) -> None:
    body = {
        "key": "paged-agent",
        "runtime_type": "mock",
        "config": {"display_name": "P", "input_schema": ANY_OBJECT, "output_schema": ANY_OBJECT},
    }
    created = client.post(f"{BASE}/agents", json=body)
    assert created.status_code == 201
    assert created.headers["location"].endswith(created.json()["agent"]["id"])
    page = client.get(f"{BASE}/agents", params={"limit": 1, "offset": 0}).json()
    assert set(page) == {"items", "total", "limit", "offset"}
