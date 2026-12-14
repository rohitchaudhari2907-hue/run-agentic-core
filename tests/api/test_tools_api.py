"""Tool Registry over HTTP (M5 Phase 4). There is no way to invoke a tool over HTTP."""

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.tools import config_body

from run_agentic.api.container import PersistenceBundle, build_memory_persistence
from run_agentic.core.config import Settings
from run_agentic.main import create_app

BASE = "/api/v1/tools"


class Untouchable:
    calls = 0

    async def __call__(self, arguments: Any) -> object:
        Untouchable.calls += 1
        return {"sum": 0}


def make_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, environment="test", log_format="console", **overrides)


@pytest.fixture
def api() -> Iterator[TestClient]:
    Untouchable.calls = 0
    app = create_app(make_settings(), python_tools={"add-numbers": Untouchable()})
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def register(api: TestClient, key: str = "add-numbers", **config: Any) -> Any:
    return api.post(BASE, json={"key": key, "kind": "python", "config": config_body(**config)})


def publish(api: TestClient, tool_id: str, number: int = 1, revision: int = 1) -> Any:
    return api.post(
        f"{BASE}/{tool_id}/versions/{number}/publish", json={"expected_revision": revision}
    )


def code(response: Any) -> str:
    return str(response.json()["error"]["code"])


def issues(response: Any) -> set[tuple[str, str]]:
    return {
        (".".join(str(p) for p in d["loc"]), d["type"]) for d in response.json()["error"]["details"]
    }


def test_register_publish_version_and_archive(api: TestClient) -> None:
    created = register(api)
    assert created.status_code == 201, created.text
    tool_id = created.json()["tool"]["id"]
    assert created.headers["location"] == f"{BASE}/{tool_id}"
    assert (created.json()["tool"]["kind"], created.json()["version"]["status"]) == (
        "python",
        "draft",
    )
    published = publish(api, tool_id)
    assert (published.status_code, published.json()["status"]) == (200, "published")
    assert api.get(f"{BASE}/{tool_id}").json()["default_version"] == 1

    immutable = api.put(
        f"{BASE}/{tool_id}/versions/1", json={"expected_revision": 2, "config": config_body()}
    )
    assert (immutable.status_code, code(immutable)) == (409, "VERSION_IMMUTABLE")
    assert code(publish(api, tool_id, revision=2)) == "INVALID_STATE_TRANSITION"

    draft = api.post(f"{BASE}/{tool_id}/versions", json={"expected_tool_revision": 2})
    assert (draft.status_code, draft.json()["number"]) == (201, 2)
    second = api.post(f"{BASE}/{tool_id}/versions", json={"expected_tool_revision": 3})
    assert code(second) == "DRAFT_ALREADY_EXISTS"
    updated = api.put(
        f"{BASE}/{tool_id}/versions/2",
        json={"expected_revision": 1, "config": config_body(description="changed")},
    )
    assert (updated.status_code, updated.json()["revision"]) == (200, 2)
    assert code(publish(api, tool_id, 2, revision=1)) == "VERSION_CONFLICT"
    assert publish(api, tool_id, 2, revision=2).status_code == 200
    assert [v["number"] for v in api.get(f"{BASE}/{tool_id}/versions").json()["items"]] == [1, 2]

    archived = api.post(f"{BASE}/{tool_id}/versions/1/archive", json={"expected_revision": 2})
    assert archived.json()["status"] == "archived"
    revision = api.get(f"{BASE}/{tool_id}").json()["revision"]
    whole = api.post(f"{BASE}/{tool_id}/archive", json={"expected_tool_revision": revision})
    assert {v["status"] for v in whole.json()["versions"]} == {"archived"}
    assert code(api.post(f"{BASE}/{tool_id}/versions", json={"expected_tool_revision": 9})) == (
        "TOOL_ARCHIVED"
    )
    assert Untouchable.calls == 0  # management never runs a tool


def test_listing_filters_and_duplicate_keys(api: TestClient) -> None:
    register(api)
    register(api, "other-tool", display_name="Zed")
    assert (code(register(api))) == "TOOL_KEY_CONFLICT"
    assert api.get(BASE).json()["total"] == 2
    assert api.get(BASE, params={"q": "zed"}).json()["items"][0]["key"] == "other-tool"
    assert api.get(BASE, params={"kind": "rest"}).json()["total"] == 0
    assert api.get(BASE, params={"sort": "-key"}).json()["items"][0]["key"] == "other-tool"


def test_the_python_binding_is_checked_at_publication_not_at_draft_save(api: TestClient) -> None:
    created = register(api, "later", binding={"handler": "not-there-yet"})
    assert created.status_code == 201, created.text
    response = publish(api, created.json()["tool"]["id"])
    assert (response.status_code, code(response)) == (422, "INVALID_TOOL_CONFIGURATION")
    assert ("binding.handler", "not_registered") in issues(response)
    assert api.get(f"{BASE}/{created.json()['tool']['id']}").json()["status"] == "draft"


@pytest.mark.parametrize(
    ("config", "location"),
    [
        ({"binding": {"handler": "add-numbers", "url": "http://x"}}, "binding"),
        ({"binding": {"url": "http://x"}}, "binding"),
        ({"binding": {"handler": "Bad Key"}}, "binding.handler"),
        ({"input_schema": {"type": "string"}}, "input_schema.type"),
        ({"output_schema": {"type": "nonsense"}}, "output_schema"),
        ({"description": "key sk-" + "a" * 40}, "description"),
    ],
    ids=["extra-url", "url-binding", "bad-handler", "non-object", "bad-schema", "credential"],
)
def test_invalid_configurations_are_refused_at_save(
    api: TestClient, config: dict[str, Any], location: str
) -> None:
    response = register(api, **config)
    assert response.status_code == 422, response.text
    assert any(loc.startswith(location) for loc, _ in issues(response)), issues(response)
    assert api.get(BASE).json()["total"] == 0


@pytest.mark.parametrize("kind", ["rest", "mcp"])
def test_a_remote_kind_refuses_a_python_binding(api: TestClient, kind: str) -> None:
    response = api.post(BASE, json={"key": "remote", "kind": kind, "config": config_body()})
    assert (response.status_code, code(response)) == (422, "INVALID_TOOL_CONFIGURATION")
    assert ("binding", "invalid") in issues(response)


def test_kinds_reports_policy_and_registered_names_only(api: TestClient) -> None:
    assert api.get(f"{BASE}/kinds").json() == {
        "enabled_kinds": [],
        "implemented_kinds": ["python", "rest", "mcp"],
        "python_handlers": ["add-numbers"],
        "connections": [],
    }
    with TestClient(create_app(make_settings(tools_enabled_kinds="python"))) as other:
        body = other.get(f"{BASE}/kinds").json()
    assert (body["enabled_kinds"], body["python_handlers"]) == (["python"], [])


def test_an_unknown_enabled_kind_stops_startup() -> None:
    with pytest.raises(ValueError, match="TOOLS_ENABLED_KINDS"):
        make_settings(tools_enabled_kinds="shell")


def test_there_is_no_way_to_invoke_a_tool_over_http(api: TestClient) -> None:
    tool_id = register(api).json()["tool"]["id"]
    publish(api, tool_id)
    paths = api.get("/openapi.json").json()["paths"]
    assert not [p for p in paths if "invoke" in p or (p.startswith(BASE) and "execute" in p)]
    for url in (f"{BASE}/{tool_id}/invoke", f"{BASE}/{tool_id}/versions/1/invoke"):
        assert api.post(url, json={"arguments": {"a": 1, "b": 2}}).status_code == 404
    assert Untouchable.calls == 0


def test_without_tool_storage_the_registry_answers_503() -> None:
    memory = build_memory_persistence(make_settings())
    bundle = PersistenceBundle(memory.repository, memory.history, memory.readiness)
    app = create_app(
        make_settings(), persistence=bundle, python_tools={"add-numbers": Untouchable()}
    )
    assert not app.state.container.tool_invokers.available  # nothing can be invoked either
    with TestClient(app) as api:
        for response in (api.get(BASE), register(api)):
            assert (response.status_code, code(response)) == (503, "TOOL_REGISTRY_UNAVAILABLE")
        assert api.get(f"{BASE}/kinds").status_code == 200
        assert api.get("/api/v1/agents").status_code == 200


def test_registries_are_per_application(api: TestClient) -> None:
    register(api)
    with TestClient(create_app(make_settings())) as other:
        assert other.get(BASE).json()["total"] == 0


def test_configurations_are_not_logged(api: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    tool_id = register(api, description="CONFIG-SENTINEL-55aa").json()["tool"]["id"]
    publish(api, tool_id)
    assert "CONFIG-SENTINEL-55aa" not in caplog.text
