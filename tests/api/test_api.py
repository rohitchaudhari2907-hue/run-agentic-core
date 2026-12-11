import asyncio
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from support.production import production_settings

from run_agentic import __version__
from run_agentic.api.container import build_memory_persistence
from run_agentic.api.dependencies import get_agent_runtime
from run_agentic.core.config import Settings
from run_agentic.domain.agents import AgentResult
from run_agentic.main import create_app

HEALTH = "/api/v1/health"
EXECUTE = "/api/v1/agents/mock/execute"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class _Boom:
    async def execute(self, *_: object) -> AgentResult:
        raise RuntimeError("SECRET-PROMPT in exception text")


class _Slow:
    async def execute(self, *_: object) -> AgentResult:
        await asyncio.sleep(10)
        return AgentResult(output="never")


class _Buggy:
    """Raises something that is not an Exception subclass the use case handles specially."""

    async def execute(self, *_: object) -> AgentResult:
        raise ZeroDivisionError("SECRET-PROMPT")


# --- health -----------------------------------------------------------------------------


def test_health_returns_200(client: TestClient) -> None:
    response = client.get(HEALTH)
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "run-agentic-core",
        "version": __version__,
        "environment": "test",
    }


# --- mock execute: success ----------------------------------------------------------------


def test_execute_returns_structured_response(client: TestClient) -> None:
    response = client.post(EXECUTE, json={"message": "  hello  "})
    assert response.status_code == 200
    body = response.json()
    assert body["output"] == "Mock response: hello"
    assert body["agent_id"] == "mock"
    assert body["status"] == "completed"
    assert body["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    assert UUID.match(body["execution_id"])
    assert body["duration_ms"] >= 0
    assert body["correlation_id"] == response.headers["X-Correlation-ID"]
    assert body["execution_id"] != body["correlation_id"]


def test_execution_ids_are_unique_across_requests(client: TestClient) -> None:
    ids = {client.post(EXECUTE, json={"message": "x"}).json()["execution_id"] for _ in range(10)}
    assert len(ids) == 10


# --- mock execute: validation -------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"message": ""},
        {"message": "   "},
        {"message": 123},
        {"message": None},
        {"message": "ok", "unexpected": True},
        [],
    ],
)
def test_invalid_input_returns_standard_422(client: TestClient, payload: object) -> None:
    response = client.post(EXECUTE, json=payload)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["correlation_id"] == response.headers["X-Correlation-ID"]
    assert error["details"]
    assert set(error["details"][0]) == {"loc", "msg", "type"}


def test_malformed_json_returns_standard_error(client: TestClient) -> None:
    response = client.post(
        EXECUTE, content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_validation_errors_do_not_echo_submitted_values(client: TestClient) -> None:
    response = client.post(
        EXECUTE, json={"message": {"nested": "TOP-SECRET-VALUE"}, "x": "LEAK-ME"}
    )
    assert response.status_code == 422
    assert "TOP-SECRET-VALUE" not in response.text
    assert "LEAK-ME" not in response.text


def test_maximum_input_length_is_configurable() -> None:
    app = create_app(Settings(_env_file=None, environment="test", max_input_chars=5))
    with TestClient(app) as small:
        assert small.post(EXECUTE, json={"message": "12345"}).status_code == 200
        response = small.post(EXECUTE, json={"message": "123456"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["details"][0]["loc"] == ["body", "message"]
    assert "5 characters" in error["details"][0]["msg"]
    assert "123456" not in response.text


# --- generic errors -----------------------------------------------------------------------


def test_unknown_route_returns_404_envelope(client: TestClient) -> None:
    response = client.get("/api/v1/nope")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
    assert "X-Correlation-ID" in response.headers


def test_wrong_method_returns_405_envelope_and_keeps_allow_header(client: TestClient) -> None:
    response = client.post(HEALTH)
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert "GET" in response.headers["Allow"]


def test_agent_failure_returns_sanitized_500(app: FastAPI, client: TestClient) -> None:
    app.dependency_overrides[get_agent_runtime] = _Boom
    response = client.post(EXECUTE, json={"message": "hi"})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "AGENT_EXECUTION_FAILED"
    assert "SECRET-PROMPT" not in response.text
    assert "Traceback" not in response.text
    assert response.json()["error"]["correlation_id"] == response.headers["X-Correlation-ID"]


def test_agent_timeout_returns_504(settings: Settings) -> None:
    app = create_app(settings.model_copy(update={"execution_timeout_seconds": 0.05}))
    app.dependency_overrides[get_agent_runtime] = _Slow
    with TestClient(app) as slow:
        response = slow.post(EXECUTE, json={"message": "hi"})
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "AGENT_TIMEOUT"


def test_unhandled_exception_returns_500_with_correlation_id(settings: Settings) -> None:
    app = create_app(settings)

    @app.get("/boom")
    async def boom() -> None:
        raise ZeroDivisionError("SECRET-PROMPT")

    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.get("/boom", headers={"X-Correlation-ID": "client-supplied-id"})
    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "INTERNAL_ERROR"
    assert error["correlation_id"] == "client-supplied-id"
    assert response.headers["X-Correlation-ID"] == "client-supplied-id"
    assert "SECRET-PROMPT" not in response.text
    assert "Traceback" not in response.text


# --- correlation IDs ----------------------------------------------------------------------


def test_generated_correlation_id_is_a_uuid(client: TestClient) -> None:
    assert UUID.match(client.get(HEALTH).headers["X-Correlation-ID"])


def test_valid_inbound_correlation_id_is_echoed(client: TestClient) -> None:
    response = client.get(HEALTH, headers={"X-Correlation-ID": "my-request-0001"})
    assert response.headers["X-Correlation-ID"] == "my-request-0001"


@pytest.mark.parametrize("value", ["short", "x" * 65, "has spaces in it", "semi;colon-id-1234"])
def test_invalid_inbound_correlation_id_is_replaced(client: TestClient, value: str) -> None:
    response = client.get(HEALTH, headers={"X-Correlation-ID": value})
    assert response.headers["X-Correlation-ID"] != value
    assert UUID.match(response.headers["X-Correlation-ID"])


def test_correlation_ids_are_isolated_between_concurrent_requests(client: TestClient) -> None:
    def call(index: int) -> tuple[str, str, str]:
        cid = f"concurrent-req-{index:04d}"
        response = client.post(EXECUTE, json={"message": "x"}, headers={"X-Correlation-ID": cid})
        return cid, response.headers["X-Correlation-ID"], response.json()["correlation_id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(call, range(40)))
    assert all(sent == header == body for sent, header, body in results)


def test_access_log_carries_correlation_id_but_not_the_body(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        client.post(
            EXECUTE,
            json={"message": "PRIVATE-PROMPT"},
            headers={"X-Correlation-ID": "log-test-0001"},
        )
    access = [r for r in caplog.records if r.name == "run_agentic.access"]
    assert access
    assert access[0].correlation_id == "log-test-0001"  # type: ignore[attr-defined]
    assert access[0].status_code == 200  # type: ignore[attr-defined]
    assert "PRIVATE-PROMPT" not in caplog.text


# --- settings isolation / docs ------------------------------------------------------------


def test_apps_do_not_share_settings() -> None:
    # D12: production requires PostgreSQL settings. That backend cannot start before its adapter
    # exists, so storage is supplied through the composition root; no database is touched.
    production = production_settings()
    first = create_app(Settings(_env_file=None, environment="local"))
    second = create_app(production, persistence=build_memory_persistence(production))
    with TestClient(first) as a, TestClient(second) as b:
        assert a.get(HEALTH).json()["environment"] == "local"
        assert b.get(HEALTH).json()["environment"] == "production"


def test_swagger_ui_is_served(client: TestClient) -> None:
    response = client.get("/docs")
    assert response.status_code == 200
    assert "swagger" in response.text.lower()


def test_docs_can_be_disabled() -> None:
    app = create_app(Settings(_env_file=None, docs_enabled=False))
    with TestClient(app) as disabled:
        assert disabled.get("/docs").status_code == 404
        assert disabled.get("/openapi.json").status_code == 404


def test_openapi_documents_actual_contracts(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    assert {HEALTH, EXECUTE} <= set(spec["paths"])
    post = spec["paths"][EXECUTE]["post"]
    assert post["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "MockExecuteRequest"
    )
    assert set(post["responses"]) == {"200", "422", "500", "504"}
    for status in ("422", "500", "504"):
        ref = post["responses"][status]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("ErrorResponse")
    schemas = spec["components"]["schemas"]
    assert schemas["MockExecuteRequest"]["additionalProperties"] is False
    assert {"MockExecuteResponse", "ErrorResponse", "HealthResponse"} <= set(schemas)


def test_lifespan_configures_logging_and_cleans_up(settings: Settings) -> None:
    root = logging.getLogger()
    original = list(root.handlers), root.level
    try:
        with TestClient(create_app(settings)):
            assert any(h.get_name() == "run_agentic" for h in root.handlers)
    finally:
        root.handlers[:] = original[0]
        root.setLevel(original[1])
