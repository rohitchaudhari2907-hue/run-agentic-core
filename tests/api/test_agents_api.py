import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from support.handlers import ALL, SECRET
from support.wiring import ANY_OBJECT, OUTPUT_SCHEMA, TEXT_SCHEMA

from run_agentic.core.config import Settings
from run_agentic.main import create_app

BASE = "/api/v1"
CORR = "test-correlation-1"


def make_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, environment="test", log_format="console", **overrides)


@pytest.fixture
def api() -> Iterator[TestClient]:
    app = create_app(make_settings(execution_timeout_seconds=2), python_handlers=ALL)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def body(
    key: str = "echo-agent",
    *,
    runtime: str = "python",
    handler: str = "echo",
    name: str = "Echo",
    input_schema: dict[str, Any] | None = None,
    output_schema: dict[str, Any] | None = None,
    execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    runtime_config = {} if runtime == "mock" else {"handler": handler}
    default_in = ANY_OBJECT if runtime == "mock" else TEXT_SCHEMA
    default_out = ANY_OBJECT if runtime == "mock" else OUTPUT_SCHEMA
    return {
        "key": key,
        "runtime_type": runtime,
        "role": "standalone",
        "config": {
            "display_name": name,
            "description": "d",
            "input_schema": input_schema or default_in,
            "output_schema": output_schema or default_out,
            "runtime_config": runtime_config,
            "execution": execution or {},
        },
    }


def register(client: TestClient, **kwargs: Any) -> dict[str, Any]:
    response = client.post(f"{BASE}/agents", json=body(**kwargs))
    assert response.status_code == 201, response.text
    return response.json()


def publish_v1(client: TestClient, created: dict[str, Any]) -> dict[str, Any]:
    agent_id = created["agent"]["id"]
    response = client.post(
        f"{BASE}/agents/{agent_id}/versions/1/publish",
        json={"expected_revision": created["version"]["revision"]},
    )
    assert response.status_code == 200, response.text
    return response.json()


def assert_error(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    payload = response.json()
    assert set(payload) == {"error"}
    error = payload["error"]
    assert error["code"] == code
    assert error["correlation_id"] == response.headers["X-Correlation-ID"]
    return error


# --- registration -----------------------------------------------------------------------------


def test_register_returns_agent_and_draft_with_revisions(api: TestClient) -> None:
    response = api.post(f"{BASE}/agents", json=body())
    assert response.status_code == 201
    data = response.json()
    agent, version = data["agent"], data["version"]
    assert response.headers["Location"] == f"{BASE}/agents/{agent['id']}"
    assert agent["key"] == "echo-agent"
    assert (agent["status"], agent["revision"], agent["default_version"]) == ("draft", 1, None)
    assert (version["number"], version["status"], version["revision"]) == (1, "draft", 1)
    assert version["config"]["runtime_config"] == {"handler": "echo"}
    assert version["agent_id"] == agent["id"] != version["version_id"]


def test_duplicate_key_conflict(api: TestClient) -> None:
    register(api)
    assert_error(api.post(f"{BASE}/agents", json=body()), 409, "AGENT_KEY_CONFLICT")


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda b: b.update(runtime_type="openai"), "UNSUPPORTED_RUNTIME"),
        (lambda b: b.update(role="supervisor"), "INVALID_AGENT_CONFIGURATION"),  # no delegates
        (lambda b: b.update(role="manager"), "VALIDATION_ERROR"),
        (
            lambda b: b["config"]["runtime_config"].update(handler="missing"),
            "HANDLER_NOT_REGISTERED",
        ),
        (
            lambda b: b["config"]["runtime_config"].update(handler="os.system"),
            "INVALID_AGENT_CONFIGURATION",
        ),
        (
            lambda b: b["config"]["runtime_config"].update(module="os"),
            "INVALID_AGENT_CONFIGURATION",
        ),
        (
            lambda b: b["config"].update(input_schema={"type": "object", "$ref": "#/x"}),
            "INVALID_AGENT_CONFIGURATION",
        ),
        (
            lambda b: b["config"].update(output_schema={"type": "array"}),
            "INVALID_AGENT_CONFIGURATION",
        ),
        (
            lambda b: b["config"]["execution"].update(timeout_seconds=500),
            "INVALID_AGENT_CONFIGURATION",
        ),
    ],
)
def test_invalid_registrations_use_standard_errors(api: TestClient, mutate: Any, code: str) -> None:
    payload = body()
    mutate(payload)
    assert_error(api.post(f"{BASE}/agents", json=payload), 422, code)
    assert api.get(f"{BASE}/agents").json()["total"] == 0  # nothing was stored


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.update(extra_field=1),
        lambda b: b["config"].update(model="gpt-5"),  # placeholder settings are rejected
        lambda b: b["config"]["execution"].update(max_retries=3),  # unimplemented setting
        lambda b: b.update(key="Bad Key"),
        lambda b: b["config"].pop("input_schema"),
        lambda b: b["config"].update(display_name=""),
        lambda b: b["config"]["execution"].update(timeout_seconds=0),
    ],
)
def test_request_validation_rejects_unknown_and_malformed_fields(
    api: TestClient, mutate: Any
) -> None:
    payload = body()
    mutate(payload)
    error = assert_error(api.post(f"{BASE}/agents", json=payload), 422, "VALIDATION_ERROR")
    assert error["details"]


def test_schema_errors_are_sanitized_and_located(api: TestClient) -> None:
    schema = {"type": "object", "properties": {SECRET: {"pattern": SECRET}}}
    response = api.post(f"{BASE}/agents", json=body(input_schema=schema))
    error = assert_error(response, 422, "INVALID_AGENT_CONFIGURATION")
    assert SECRET not in response.text
    assert error["details"][0]["loc"][0] == "input_schema"
    assert error["details"][0]["type"] == "unsupported_pattern"


def test_nan_in_configuration_rejected(api: TestClient) -> None:
    raw = json.dumps(body()).replace('"description": "d"', '"description": "d"')
    raw = raw.replace('"maxLength": 50', '"maxLength": NaN')
    response = api.post(f"{BASE}/agents", content=raw, headers={"Content-Type": "application/json"})
    assert response.status_code == 422


# --- reads, listing, search -------------------------------------------------------------------


def test_get_agent_and_versions(api: TestClient) -> None:
    created = register(api)
    agent_id = created["agent"]["id"]
    assert api.get(f"{BASE}/agents/{agent_id}").json() == created["agent"]
    versions = api.get(f"{BASE}/agents/{agent_id}/versions").json()["items"]
    assert [v["number"] for v in versions] == [1]
    assert api.get(f"{BASE}/agents/{agent_id}/versions/1").json() == created["version"]


def test_not_found_and_bad_identifiers(api: TestClient) -> None:
    missing = "00000000-0000-4000-8000-000000000000"
    assert_error(api.get(f"{BASE}/agents/{missing}"), 404, "AGENT_NOT_FOUND")
    assert_error(api.get(f"{BASE}/agents/{missing}/versions"), 404, "AGENT_NOT_FOUND")
    agent_id = register(api)["agent"]["id"]
    assert_error(api.get(f"{BASE}/agents/{agent_id}/versions/9"), 404, "AGENT_VERSION_NOT_FOUND")
    assert_error(api.get(f"{BASE}/agents/not-a-uuid"), 422, "VALIDATION_ERROR")
    assert_error(api.get(f"{BASE}/agents/{agent_id}/versions/0"), 422, "VALIDATION_ERROR")


def test_listing_search_pagination_and_sorting(api: TestClient) -> None:
    for index in range(5):
        register(api, key=f"agent-{index}x", name=f"Helper {index}")
    register(api, key="mock-one", runtime="mock", name="Mocky")
    page1 = api.get(f"{BASE}/agents", params={"limit": 2}).json()
    page2 = api.get(f"{BASE}/agents", params={"limit": 2, "offset": 2}).json()
    assert (page1["total"], page1["limit"], page1["offset"]) == (6, 2, 0)
    keys = [a["key"] for a in page1["items"] + page2["items"]]
    assert keys == sorted(keys)
    assert len(set(keys)) == 4
    assert api.get(f"{BASE}/agents", params={"q": "HELPER"}).json()["total"] == 5
    assert api.get(f"{BASE}/agents", params={"runtime_type": "mock"}).json()["total"] == 1
    assert api.get(f"{BASE}/agents", params={"key": "mock-one"}).json()["total"] == 1
    assert api.get(f"{BASE}/agents", params={"status": "published"}).json()["total"] == 0
    desc = api.get(f"{BASE}/agents", params={"sort": "-key"}).json()["items"]
    assert [a["key"] for a in desc] == sorted((a["key"] for a in desc), reverse=True)


@pytest.mark.parametrize(
    "params",
    [
        {"sort": "name"},
        {"limit": 0},
        {"limit": 101},
        {"offset": -1},
        {"status": "nope"},
        {"role": "x"},
    ],
)
def test_invalid_list_parameters_rejected(api: TestClient, params: dict[str, Any]) -> None:
    assert_error(api.get(f"{BASE}/agents", params=params), 422, "VALIDATION_ERROR")


# --- lifecycle --------------------------------------------------------------------------------


def test_draft_update_publish_and_immutability(api: TestClient) -> None:
    created = register(api)
    agent_id, v1 = created["agent"]["id"], created["version"]
    new_config = body(name="Renamed", handler="shout")["config"]
    updated = api.put(
        f"{BASE}/agents/{agent_id}/versions/1",
        json={"expected_revision": v1["revision"], "config": new_config},
    )
    assert updated.status_code == 200
    assert updated.json()["revision"] == v1["revision"] + 1
    assert updated.json()["config"]["display_name"] == "Renamed"

    stale = api.put(
        f"{BASE}/agents/{agent_id}/versions/1",
        json={"expected_revision": v1["revision"], "config": new_config},
    )
    assert_error(stale, 409, "VERSION_CONFLICT")

    published = api.post(
        f"{BASE}/agents/{agent_id}/versions/1/publish",
        json={"expected_revision": updated.json()["revision"]},
    ).json()
    assert published["status"] == "published"
    assert published["published_at"]
    immutable = api.put(
        f"{BASE}/agents/{agent_id}/versions/1",
        json={"expected_revision": published["revision"], "config": new_config},
    )
    assert_error(immutable, 409, "VERSION_IMMUTABLE")
    again = api.post(
        f"{BASE}/agents/{agent_id}/versions/1/publish",
        json={"expected_revision": published["revision"]},
    )
    assert_error(again, 409, "INVALID_STATE_TRANSITION")
    agent = api.get(f"{BASE}/agents/{agent_id}").json()
    assert (agent["status"], agent["default_version"], agent["revision"]) == ("published", 1, 2)


def test_create_draft_requires_current_agent_revision_and_single_draft(api: TestClient) -> None:
    created = register(api)
    agent_id = created["agent"]["id"]
    assert_error(
        api.post(f"{BASE}/agents/{agent_id}/versions", json={"expected_agent_revision": 1}),
        409,
        "DRAFT_ALREADY_EXISTS",
    )
    publish_v1(api, created)
    assert_error(
        api.post(f"{BASE}/agents/{agent_id}/versions", json={"expected_agent_revision": 1}),
        409,
        "VERSION_CONFLICT",
    )
    ok = api.post(
        f"{BASE}/agents/{agent_id}/versions",
        json={"expected_agent_revision": 2, "base_version": 1},
    )
    assert ok.status_code == 201
    assert ok.headers["Location"] == f"{BASE}/agents/{agent_id}/versions/2"
    assert ok.json()["number"] == 2
    assert ok.json()["status"] == "draft"
    assert_error(
        api.post(f"{BASE}/agents/{agent_id}/versions", json={"expected_agent_revision": 3}),
        409,
        "DRAFT_ALREADY_EXISTS",
    )


def test_archived_agent_rejects_changes_and_execution(api: TestClient) -> None:
    created = register(api)
    agent_id = created["agent"]["id"]
    publish_v1(api, created)
    archived = api.post(f"{BASE}/agents/{agent_id}/archive", json={"expected_agent_revision": 2})
    assert archived.status_code == 200
    assert archived.json()["agent"]["status"] == "archived"
    assert {v["status"] for v in archived.json()["versions"]} == {"archived"}
    revision = archived.json()["agent"]["revision"]
    assert_error(
        api.post(f"{BASE}/agents/{agent_id}/versions", json={"expected_agent_revision": revision}),
        409,
        "AGENT_ARCHIVED",
    )
    assert_error(
        api.post(f"{BASE}/agents/{agent_id}/archive", json={"expected_agent_revision": revision}),
        409,
        "AGENT_ARCHIVED",
    )
    assert_error(
        api.post(f"{BASE}/agents/{agent_id}/execute", json={"input": {"text": "x"}}),
        409,
        "AGENT_NOT_EXECUTABLE",
    )
    assert api.get(f"{BASE}/agents/{agent_id}/versions/1").status_code == 200  # still readable


def test_revision_fields_are_required_on_all_mutations(api: TestClient) -> None:
    created = register(api)
    agent_id = created["agent"]["id"]
    for url, payload in [
        (f"/agents/{agent_id}/versions/1/publish", {}),
        (f"/agents/{agent_id}/versions/1/archive", {}),
        (f"/agents/{agent_id}/versions", {}),
        (f"/agents/{agent_id}/archive", {}),
    ]:
        assert_error(api.post(BASE + url, json=payload), 422, "VALIDATION_ERROR")
    assert_error(
        api.put(f"{BASE}/agents/{agent_id}/versions/1", json={"config": body()["config"]}),
        422,
        "VALIDATION_ERROR",
    )


# --- execution --------------------------------------------------------------------------------


def execute(client: TestClient, agent_id: str, data: dict[str, Any], **extra: Any) -> Any:
    return client.post(
        f"{BASE}/agents/{agent_id}/execute",
        json={"input": data, **extra},
        headers={"X-Correlation-ID": CORR},
    )


def test_execute_returns_version_identity_and_correlation(api: TestClient) -> None:
    created = register(api)
    publish_v1(api, created)
    agent_id = created["agent"]["id"]
    response = execute(api, agent_id, {"text": "hello"})
    assert response.status_code == 200
    data = response.json()
    assert data["output"] == {"text": "hello"}
    assert (data["agent_id"], data["agent_key"], data["version"]) == (agent_id, "echo-agent", 1)
    assert data["version_id"] == created["version"]["version_id"]
    assert data["status"] == "completed"
    assert data["correlation_id"] == CORR == response.headers["X-Correlation-ID"]
    assert data["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


def test_input_and_output_validation_over_http(api: TestClient) -> None:
    created = register(api)
    publish_v1(api, created)
    agent_id = created["agent"]["id"]
    bad_input = execute(api, agent_id, {"text": 5, SECRET: SECRET})
    error = assert_error(bad_input, 422, "AGENT_INPUT_INVALID")
    assert error["details"]
    assert SECRET not in bad_input.text
    assert_error(
        api.post(f"{BASE}/agents/{agent_id}/execute", json={}), 422, "VALIDATION_ERROR"
    )  # input is required

    bad_out = register(api, key="bad-output", handler="secret-output")
    publish_v1(api, bad_out)
    response = execute(api, bad_out["agent"]["id"], {"text": "x"})
    error = assert_error(response, 500, "AGENT_OUTPUT_INVALID")
    assert "details" not in error
    assert SECRET not in response.text


def test_handler_failure_and_timeout_over_http(
    api: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    boom = register(api, key="boom-agent", handler="boom")
    publish_v1(api, boom)
    with caplog.at_level(logging.INFO):
        response = execute(api, boom["agent"]["id"], {"text": "x"})
    assert_error(response, 500, "AGENT_EXECUTION_FAILED")
    assert SECRET not in response.text
    assert SECRET not in caplog.text

    slow = register(api, key="slow-agent", handler="slow", execution={"timeout_seconds": 0.1})
    publish_v1(api, slow)
    assert_error(execute(api, slow["agent"]["id"], {"text": "x"}), 504, "AGENT_TIMEOUT")


def test_payload_limit_over_http() -> None:
    app = create_app(make_settings(max_payload_bytes=256), python_handlers=ALL)
    with TestClient(app, raise_server_exceptions=False) as client:
        created = register(client)
        publish_v1(client, created)
        response = execute(client, created["agent"]["id"], {"text": "x", "pad": "y" * 400})
        assert_error(response, 413, "PAYLOAD_TOO_LARGE")


def test_default_and_explicit_versions_over_http(api: TestClient) -> None:
    created = register(api)
    agent_id = created["agent"]["id"]
    publish_v1(api, created)
    draft = api.post(
        f"{BASE}/agents/{agent_id}/versions", json={"expected_agent_revision": 2}
    ).json()
    updated = api.put(
        f"{BASE}/agents/{agent_id}/versions/2",
        json={"expected_revision": draft["revision"], "config": body(handler="shout")["config"]},
    ).json()
    api.post(
        f"{BASE}/agents/{agent_id}/versions/2/publish",
        json={"expected_revision": updated["revision"]},
    )
    assert execute(api, agent_id, {"text": "a"}).json()["output"] == {"text": "A", "v": 2}
    assert execute(api, agent_id, {"text": "a"}, version=1).json()["output"] == {"text": "a"}
    published_v2 = api.get(f"{BASE}/agents/{agent_id}/versions/2").json()
    api.post(
        f"{BASE}/agents/{agent_id}/versions/2/archive",
        json={"expected_revision": published_v2["revision"]},
    )
    assert execute(api, agent_id, {"text": "a"}).json()["version"] == 1
    assert_error(execute(api, agent_id, {"text": "a"}, version=2), 409, "VERSION_NOT_EXECUTABLE")
    assert_error(execute(api, agent_id, {"text": "a"}, version=7), 404, "AGENT_VERSION_NOT_FOUND")
    assert api.get(f"{BASE}/agents/{agent_id}").json()["default_version"] == 1


def test_draft_only_agent_not_executable(api: TestClient) -> None:
    created = register(api)
    assert_error(execute(api, created["agent"]["id"], {"text": "x"}), 409, "AGENT_NOT_EXECUTABLE")


# --- discovery, M1 compatibility, OpenAPI -----------------------------------------------------


def test_runtime_discovery(api: TestClient) -> None:
    data = api.get(f"{BASE}/runtimes").json()
    by_type = {item["type"]: item for item in data["items"]}
    assert set(by_type) == {"mock", "python", "llm", "workflow"}
    assert by_type["workflow"]["runtime_config_schema"]["required"] == ["steps", "output"]
    assert "echo" in by_type["python"]["details"]["handlers"]
    assert by_type["python"]["runtime_config_schema"]["required"] == ["handler"]
    assert data["supported_roles"] == ["specialist", "standalone", "supervisor"]


def test_m1_endpoints_unchanged(api: TestClient) -> None:
    assert api.get(f"{BASE}/health").json()["status"] == "ok"
    mock = api.post(f"{BASE}/agents/mock/execute", json={"message": "hi"})
    assert mock.status_code == 200
    assert mock.json()["output"] == "Mock response: hi"
    assert mock.json()["agent_id"] == "mock"


def test_openapi_documents_m2_endpoints(api: TestClient) -> None:
    spec = api.get("/openapi.json").json()
    paths = spec["paths"]
    for path in (
        "/api/v1/agents",
        "/api/v1/agents/{agent_id}",
        "/api/v1/agents/{agent_id}/versions",
        "/api/v1/agents/{agent_id}/versions/{number}",
        "/api/v1/agents/{agent_id}/versions/{number}/publish",
        "/api/v1/agents/{agent_id}/versions/{number}/archive",
        "/api/v1/agents/{agent_id}/archive",
        "/api/v1/agents/{agent_id}/execute",
        "/api/v1/runtimes",
        "/api/v1/agents/mock/execute",
    ):
        assert path in paths
    assert (
        "409" in paths["/api/v1/agents/{agent_id}/versions/{number}/publish"]["post"]["responses"]
    )
    assert api.get("/docs").status_code == 200


# --- request body size ------------------------------------------------------------------------


@pytest.fixture
def small_body_client() -> Iterator[TestClient]:
    app = create_app(make_settings(max_request_body_bytes=1024), python_handlers=ALL)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def test_oversized_content_length_rejected_with_envelope(small_body_client: TestClient) -> None:
    response = small_body_client.post(
        f"{BASE}/agents/mock/execute",
        content=b'{"message": "' + b"x" * 5000 + b'"}',
        headers={"Content-Type": "application/json", "X-Correlation-ID": CORR},
    )
    error = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
    assert error["correlation_id"] == CORR


def test_chunked_body_without_content_length_is_limited(small_body_client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:
        yield b'{"message": "'
        for _ in range(10):
            yield b"x" * 500
        yield b'"}'

    response = small_body_client.post(
        f"{BASE}/agents/mock/execute",
        content=chunks(),
        headers={"Content-Type": "application/json"},
    )
    assert "content-length" not in response.request.headers
    assert_error(response, 413, "PAYLOAD_TOO_LARGE")


def test_body_within_limit_is_accepted(small_body_client: TestClient) -> None:
    response = small_body_client.post(f"{BASE}/agents/mock/execute", json={"message": "hi"})
    assert response.status_code == 200


async def test_stream_is_counted_even_when_content_length_lies() -> None:
    """Raw ASGI: a tiny declared length and a stream larger than the limit is still rejected,
    and the application never receives the whole body."""
    app: FastAPI = create_app(make_settings(max_request_body_bytes=1024), python_handlers=ALL)
    delivered = 0
    sent: list[dict[str, Any]] = []
    messages = [
        {"type": "http.request", "body": b"x" * 600, "more_body": True},
        {"type": "http.request", "body": b"x" * 600, "more_body": True},
        {"type": "http.request", "body": b"x" * 600_000, "more_body": True},
        {"type": "http.request", "body": b"", "more_body": False},
    ]

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        message = messages.pop(0)
        delivered += len(message["body"])
        return message

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"{BASE}/agents/mock/execute",
        "raw_path": f"{BASE}/agents/mock/execute".encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"content-length", b"10")],
        "server": ("testserver", 80),
        "client": ("testclient", 1),
    }
    async with app.router.lifespan_context(app):
        await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 413
    assert (b"x-correlation-id") in {k for k, _ in start["headers"]}
    assert delivered == 1200  # stopped at the first chunk that crossed the limit
    assert len(messages) == 2  # the 600 KB chunk and the terminator were never read
