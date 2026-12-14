"""Prompt Registry API (M5 Phase 1): lifecycle, rendering, listing, privacy and isolation."""

import asyncio
import logging
from collections.abc import Iterator
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from support.prompts import TEMPLATE_SENTINEL, VALUE_SENTINEL

from run_agentic.api.container import PersistenceBundle, build_memory_persistence
from run_agentic.application.llm_config import LlmPolicy
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.core.config import Settings
from run_agentic.infrastructure.llm.fake import FakeLlmProvider
from run_agentic.main import create_app

BASE = "/api/v1/prompts"


def make_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, environment="test", log_format="console", **overrides)


@pytest.fixture
def api() -> Iterator[TestClient]:
    with TestClient(create_app(make_settings()), raise_server_exceptions=False) as client:
        yield client


def config(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "display_name": "Refund policy",
        "description": "Tone and rules for refund answers.",
        "system": "You are a {{tone}} refund assistant.",
        "variables": [{"name": "tone", "type": "string", "required": True, "max_length": 40}],
    }
    value.update(overrides)
    return value


def register(api: TestClient, key: str = "refund-policy", **overrides: Any) -> dict[str, Any]:
    response = api.post(BASE, json={"key": key, "config": config(**overrides)})
    assert response.status_code == 201, response.text
    return response.json()


def publish(api: TestClient, created: dict[str, Any], number: int = 1) -> dict[str, Any]:
    prompt_id = created["prompt"]["id"]
    version = api.get(f"{BASE}/{prompt_id}/versions/{number}").json()
    response = api.post(
        f"{BASE}/{prompt_id}/versions/{number}/publish",
        json={"expected_revision": version["revision"]},
    )
    assert response.status_code == 200, response.text
    return response.json()


def error_code(response: Any) -> str:
    return response.json()["error"]["code"]


# --- registration ------------------------------------------------------------------------


def test_register_returns_201_location_and_draft_version_one(api: TestClient) -> None:
    response = api.post(BASE, json={"key": "refund-policy", "config": config()})
    assert response.status_code == 201
    body = response.json()
    prompt_id = body["prompt"]["id"]
    assert response.headers["location"] == f"/api/v1/prompts/{prompt_id}"
    assert body["prompt"]["key"] == "refund-policy"
    assert body["prompt"]["status"] == "draft"
    assert (body["prompt"]["default_version"], body["prompt"]["latest_version"]) == (None, 1)
    assert body["prompt"]["revision"] == 1
    version = body["version"]
    assert (version["number"], version["status"], version["revision"]) == (1, "draft", 1)
    assert version["published_at"] is None
    assert version["config"]["system"] == "You are a {{tone}} refund assistant."
    assert version["config"]["variables"][0]["name"] == "tone"
    assert version["config"]["config_schema_version"] == 1
    assert api.get(f"{BASE}/{prompt_id}").json()["key"] == "refund-policy"


def test_duplicate_key_is_409_and_creates_nothing(api: TestClient) -> None:
    register(api)
    response = api.post(BASE, json={"key": "refund-policy", "config": config()})
    assert response.status_code == 409
    assert error_code(response) == "PROMPT_KEY_CONFLICT"
    assert api.get(BASE).json()["total"] == 1


@pytest.mark.parametrize("key", ["Refund", "r", "has_underscore", "-lead", "x" * 64])
def test_invalid_key_is_422(api: TestClient, key: str) -> None:
    response = api.post(BASE, json={"key": key, "config": config()})
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_ERROR"


def test_unknown_request_fields_are_rejected(api: TestClient) -> None:
    response = api.post(BASE, json={"key": "refund-policy", "config": config(), "extra": 1})
    assert response.status_code == 422


@pytest.mark.parametrize(
    "bad",
    [
        {"system": "Hi {{undeclared}}"},
        {"system": "Hi {{tone"},
        {"system": "No placeholders", "variables": [{"name": "tone", "required": True}]},
        {"variables": [{"name": "tone"}, {"name": "tone"}]},
        {"variables": [{"name": "tone", "required": False}]},
        {"system": " "},
    ],
)
def test_invalid_template_configuration_is_422_with_locations(
    api: TestClient, bad: dict[str, Any]
) -> None:
    response = api.post(BASE, json={"key": "refund-policy", "config": config(**bad)})
    assert response.status_code == 422
    assert error_code(response) in {"INVALID_PROMPT_CONFIGURATION", "VALIDATION_ERROR"}
    assert response.json()["error"]["details"]
    assert api.get(BASE).json()["total"] == 0


def test_unknown_prompt_and_version_are_404(api: TestClient) -> None:
    unknown = "00000000-0000-4000-8000-000000000000"
    assert api.get(f"{BASE}/{unknown}").status_code == 404
    assert error_code(api.get(f"{BASE}/{unknown}")) == "PROMPT_NOT_FOUND"
    created = register(api)
    prompt_id = created["prompt"]["id"]
    response = api.get(f"{BASE}/{prompt_id}/versions/9")
    assert (response.status_code, error_code(response)) == (404, "PROMPT_VERSION_NOT_FOUND")
    assert api.get(f"{BASE}/not-a-uuid").status_code == 422


# --- lifecycle and revisions -------------------------------------------------------------


def test_publish_requires_the_current_revision(api: TestClient) -> None:
    created = register(api)
    prompt_id = created["prompt"]["id"]
    stale = api.post(f"{BASE}/{prompt_id}/versions/1/publish", json={"expected_revision": 7})
    assert (stale.status_code, error_code(stale)) == (409, "VERSION_CONFLICT")
    assert api.get(f"{BASE}/{prompt_id}/versions/1").json()["status"] == "draft"

    published = publish(api, created)
    assert published["status"] == "published"
    assert published["revision"] == 2
    assert published["published_at"] is not None
    summary = api.get(f"{BASE}/{prompt_id}").json()
    assert (summary["status"], summary["default_version"], summary["revision"]) == (
        "published",
        1,
        2,
    )


def test_published_version_cannot_be_edited_or_republished(api: TestClient) -> None:
    created = register(api)
    prompt_id = created["prompt"]["id"]
    published = publish(api, created)
    edit = api.put(
        f"{BASE}/{prompt_id}/versions/1",
        json={"expected_revision": published["revision"], "config": config(system="{{tone}}!")},
    )
    assert (edit.status_code, error_code(edit)) == (409, "VERSION_IMMUTABLE")
    again = api.post(
        f"{BASE}/{prompt_id}/versions/1/publish",
        json={"expected_revision": published["revision"]},
    )
    assert (again.status_code, error_code(again)) == (409, "INVALID_STATE_TRANSITION")
    unchanged = api.get(f"{BASE}/{prompt_id}/versions/1").json()
    assert unchanged["config"]["system"] == "You are a {{tone}} refund assistant."


def test_draft_edit_uses_optimistic_revision(api: TestClient) -> None:
    created = register(api)
    prompt_id = created["prompt"]["id"]
    ok = api.put(
        f"{BASE}/{prompt_id}/versions/1",
        json={"expected_revision": 1, "config": config(system="Hello {{tone}}")},
    )
    assert ok.status_code == 200
    assert (ok.json()["revision"], ok.json()["config"]["system"]) == (2, "Hello {{tone}}")
    stale = api.put(
        f"{BASE}/{prompt_id}/versions/1",
        json={"expected_revision": 1, "config": config()},
    )
    assert (stale.status_code, error_code(stale)) == (409, "VERSION_CONFLICT")
    invalid = api.put(
        f"{BASE}/{prompt_id}/versions/1",
        json={"expected_revision": 2, "config": config(system="{{nope}}")},
    )
    assert (invalid.status_code, error_code(invalid)) == (422, "INVALID_PROMPT_CONFIGURATION")


def test_second_draft_flow_and_one_draft_rule(api: TestClient) -> None:
    created = register(api)
    prompt_id = created["prompt"]["id"]
    blocked = api.post(f"{BASE}/{prompt_id}/versions", json={"expected_prompt_revision": 1})
    assert (blocked.status_code, error_code(blocked)) == (409, "DRAFT_ALREADY_EXISTS")
    publish(api, created)
    revision = api.get(f"{BASE}/{prompt_id}").json()["revision"]
    draft = api.post(f"{BASE}/{prompt_id}/versions", json={"expected_prompt_revision": revision})
    assert draft.status_code == 201
    assert draft.headers["location"] == f"/api/v1/prompts/{prompt_id}/versions/2"
    assert (draft.json()["number"], draft.json()["status"]) == (2, "draft")
    assert draft.json()["config"]["system"] == "You are a {{tone}} refund assistant."
    stale = api.post(f"{BASE}/{prompt_id}/versions", json={"expected_prompt_revision": revision})
    assert stale.status_code == 409
    assert len(api.get(f"{BASE}/{prompt_id}/versions").json()["items"]) == 2


def test_archived_version_and_archived_prompt_are_immutable(api: TestClient) -> None:
    created = register(api)
    prompt_id = created["prompt"]["id"]
    archived = api.post(f"{BASE}/{prompt_id}/versions/1/archive", json={"expected_revision": 1})
    assert archived.status_code == 200
    assert archived.json()["status"] == "archived"
    edit = api.put(
        f"{BASE}/{prompt_id}/versions/1",
        json={"expected_revision": archived.json()["revision"], "config": config()},
    )
    assert (edit.status_code, error_code(edit)) == (409, "VERSION_IMMUTABLE")

    other = register(api, key="second-prompt")
    other_id = other["prompt"]["id"]
    revision = api.get(f"{BASE}/{other_id}").json()["revision"]
    whole = api.post(f"{BASE}/{other_id}/archive", json={"expected_prompt_revision": revision})
    assert whole.status_code == 200
    assert whole.json()["prompt"]["status"] == "archived"
    assert {v["status"] for v in whole.json()["versions"]} == {"archived"}
    for response in (
        api.put(
            f"{BASE}/{other_id}/versions/1",
            json={"expected_revision": 2, "config": config()},
        ),
        api.post(f"{BASE}/{other_id}/versions", json={"expected_prompt_revision": 2}),
        api.post(f"{BASE}/{other_id}/archive", json={"expected_prompt_revision": 2}),
    ):
        assert (response.status_code, error_code(response)) == (409, "PROMPT_ARCHIVED")
    # a dry-run render of an archived version still works
    assert (
        api.post(
            f"{BASE}/{other_id}/versions/1/render", json={"variables": {"tone": "calm"}}
        ).status_code
        == 200
    )


async def test_concurrent_http_publication_has_exactly_one_winner() -> None:
    app = create_app(make_settings())
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
        created = (await client.post(BASE, json={"key": "race-prompt", "config": config()})).json()
        prompt_id = created["prompt"]["id"]
        responses = await asyncio.gather(
            *(
                client.post(f"{BASE}/{prompt_id}/versions/1/publish", json={"expected_revision": 1})
                for _ in range(10)
            )
        )
        assert sorted(r.status_code for r in responses) == [200] + [409] * 9
        final = (await client.get(f"{BASE}/{prompt_id}/versions/1")).json()
        assert (final["status"], final["revision"]) == ("published", 2)
    await app.state.container.aclose()


# --- rendering ---------------------------------------------------------------------------


def test_render_preview_returns_the_intended_text_for_a_draft(api: TestClient) -> None:
    created = register(api)
    prompt_id = created["prompt"]["id"]
    response = api.post(
        f"{BASE}/{prompt_id}/versions/1/render", json={"variables": {"tone": "formal"}}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["system"] == "You are a formal refund assistant."
    assert body["user_text"] is None
    assert (body["system_chars"], body["user_chars"]) == (34, None)
    assert body["variables_used"] == ["tone"]
    assert body["version"] == 1
    assert body["prompt_id"] == prompt_id
    assert body["max_rendered_chars"] == 8000


def test_render_uses_defaults_and_keeps_placeholder_values_literal(api: TestClient) -> None:
    created = register(
        api,
        system="A={{a}} B={{b}}",
        user_template="Q: {{b}}",
        variables=[
            {"name": "a", "type": "string", "required": True},
            {"name": "b", "type": "string", "required": False, "default": "dflt"},
        ],
    )
    prompt_id = created["prompt"]["id"]
    body = api.post(
        f"{BASE}/{prompt_id}/versions/1/render", json={"variables": {"a": "{{b}}"}}
    ).json()
    assert body["system"] == "A={{b}} B=dflt"
    assert body["user_text"] == "Q: dflt"


@pytest.mark.parametrize(
    "variables",
    [
        {},
        {"tone": 5},
        {"tone": None},
        {"tone": ["x"]},
        {"tone": "formal", "extra": "x"},
        {"tone": "x" * 41},
        {"tone": "a\u0000b"},
    ],
)
def test_render_rejects_invalid_variables_without_echoing_them(
    api: TestClient, variables: dict[str, Any]
) -> None:
    created = register(api)
    prompt_id = created["prompt"]["id"]
    response = api.post(f"{BASE}/{prompt_id}/versions/1/render", json={"variables": variables})
    assert response.status_code == 422
    assert error_code(response) == "PROMPT_VARIABLE_INVALID"
    assert response.json()["error"]["details"]


def test_render_cap_is_exact_over_http() -> None:
    settings = make_settings(prompts_max_rendered_chars=20)
    with TestClient(create_app(settings), raise_server_exceptions=False) as api:
        created = register(api, system="{{tone}}", variables=[{"name": "tone"}])
        prompt_id = created["prompt"]["id"]
        url = f"{BASE}/{prompt_id}/versions/1/render"
        at_cap = api.post(url, json={"variables": {"tone": "x" * 20}})
        assert at_cap.status_code == 200
        assert at_cap.json()["system_chars"] == 20
        over = api.post(url, json={"variables": {"tone": "x" * 21}})
        assert (over.status_code, error_code(over)) == (422, "PROMPT_RENDER_TOO_LARGE")
        assert "details" not in over.json()["error"]


def test_render_of_unknown_version_is_404(api: TestClient) -> None:
    created = register(api)
    response = api.post(
        f"{BASE}/{created['prompt']['id']}/versions/4/render", json={"variables": {}}
    )
    assert (response.status_code, error_code(response)) == (404, "PROMPT_VERSION_NOT_FOUND")


def test_render_makes_no_provider_call() -> None:
    provider = FakeLlmProvider()
    generate_calls: list[int] = []

    class CountingGateway(LlmGateway):
        async def generate(self, *args: Any, **kwargs: Any) -> Any:
            generate_calls.append(1)
            return await super().generate(*args, **kwargs)

    gateway = CountingGateway(
        {"fake": provider},
        LlmPolicy(enabled_providers=frozenset({"fake"}), allowed_models=frozenset({"fake:*"})),
    )
    app = create_app(make_settings(), llm_gateway=gateway)
    with TestClient(app, raise_server_exceptions=False) as api:
        created = register(api)
        prompt_id = created["prompt"]["id"]
        publish(api, created)
        for _ in range(3):
            assert (
                api.post(
                    f"{BASE}/{prompt_id}/versions/1/render", json={"variables": {"tone": "x"}}
                ).status_code
                == 200
            )
        api.post(f"{BASE}/{prompt_id}/versions/1/render", json={"variables": {}})
    assert provider.calls == 0
    assert generate_calls == []
    assert provider.requests == []


# --- listing -----------------------------------------------------------------------------


def test_listing_filters_sorting_and_pagination(api: TestClient) -> None:
    for key, name in [
        ("alpha-prompt", "Refund policy"),
        ("beta-prompt", "Shipping policy"),
        ("gamma-prompt", "Greeting"),
        ("delta-prompt", "REFUND helper"),
    ]:
        register(api, key=key, display_name=name, description="d")
    beta = api.get(BASE, params={"key": "beta-prompt"}).json()["items"][0]
    publish(api, {"prompt": beta})

    everything = api.get(BASE).json()
    assert [i["key"] for i in everything["items"]] == [
        "alpha-prompt",
        "beta-prompt",
        "delta-prompt",
        "gamma-prompt",
    ]
    assert (everything["total"], everything["limit"], everything["offset"]) == (4, 20, 0)
    assert [i["key"] for i in api.get(BASE, params={"q": "REFUND"}).json()["items"]] == [
        "alpha-prompt",
        "delta-prompt",
    ]
    published = api.get(BASE, params={"status": "published"}).json()
    assert [i["key"] for i in published["items"]] == ["beta-prompt"]
    assert published["items"][0]["default_version"] == 1
    assert api.get(BASE, params={"status": "draft"}).json()["total"] == 3
    descending = api.get(BASE, params={"sort": "-key"}).json()
    assert next(i["key"] for i in descending["items"]) == "gamma-prompt"
    page_two = api.get(BASE, params={"limit": 3, "offset": 3}).json()
    assert (len(page_two["items"]), page_two["total"]) == (1, 4)
    beyond = api.get(BASE, params={"limit": 3, "offset": 40}).json()
    assert (beyond["items"], beyond["total"]) == ([], 4)


@pytest.mark.parametrize(
    "params", [{"sort": "name"}, {"limit": 0}, {"limit": 101}, {"offset": -1}, {"status": "x"}]
)
def test_invalid_query_parameters_are_422(api: TestClient, params: dict[str, Any]) -> None:
    assert api.get(BASE, params=params).status_code == 422


# --- privacy, scoping and backend behaviour ----------------------------------------------


def test_no_template_value_or_output_reaches_logs_or_error_bodies(
    api: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    created = register(
        api,
        system=f"{TEMPLATE_SENTINEL} {{{{tone}}}}",
        variables=[{"name": "tone", "max_length": 40}],
    )
    prompt_id = created["prompt"]["id"]
    bodies = [
        api.post(
            BASE, json={"key": "refund-policy", "config": config(system=TEMPLATE_SENTINEL + "{{")}
        ),
        api.post(
            f"{BASE}/{prompt_id}/versions/1/render",
            json={"variables": {"tone": VALUE_SENTINEL * 20}},
        ),
        api.post(
            f"{BASE}/{prompt_id}/versions/1/render",
            json={"variables": {"tone": "ok", VALUE_SENTINEL: VALUE_SENTINEL}},
        ),
        api.post(
            f"{BASE}/{prompt_id}/versions/1/render", json={"variables": {"tone": VALUE_SENTINEL}}
        ),
    ]
    publish(api, created)
    api.put(
        f"{BASE}/{prompt_id}/versions/1",
        json={"expected_revision": 2, "config": config(system=TEMPLATE_SENTINEL)},
    )
    for response in bodies[:3]:
        assert response.status_code == 422
        assert VALUE_SENTINEL not in response.text
        assert TEMPLATE_SENTINEL not in response.text
    assert VALUE_SENTINEL in bodies[3].json()["system"]  # the preview itself is the product
    assert TEMPLATE_SENTINEL not in caplog.text
    assert VALUE_SENTINEL not in caplog.text
    assert any(r.getMessage() == "prompt registered" for r in caplog.records)


def test_each_application_instance_has_its_own_registry() -> None:
    first = TestClient(create_app(make_settings()))
    second = TestClient(create_app(make_settings()))
    with first, second:
        register(first)
        assert first.get(BASE).json()["total"] == 1
        assert second.get(BASE).json()["total"] == 0
        register(second)  # the same key is free in the other instance


def test_prompt_endpoints_answer_503_when_the_backend_has_no_prompt_storage() -> None:
    memory = build_memory_persistence(make_settings())
    bundle = PersistenceBundle(memory.repository, memory.history, memory.readiness)
    with TestClient(create_app(make_settings(), persistence=bundle)) as api:
        for response in (
            api.get(BASE),
            api.post(BASE, json={"key": "refund-policy", "config": config()}),
        ):
            assert response.status_code == 503
            assert error_code(response) == "PROMPT_REGISTRY_UNAVAILABLE"
        assert api.get("/api/v1/agents").status_code == 200  # agents are unaffected
