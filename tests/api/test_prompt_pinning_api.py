"""M5 Phase 2: LLM agents pin an exact published prompt version (offline, fake provider)."""

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.prompts import TEMPLATE_SENTINEL, VALUE_SENTINEL

from run_agentic.api.container import PersistenceBundle, build_memory_persistence
from run_agentic.application.llm_config import LlmPolicy
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.core.config import Settings
from run_agentic.domain.llm import ModelPrice, ModelRef, PriceTable
from run_agentic.infrastructure.llm.fake import FakeLlmProvider
from run_agentic.main import create_app

PROMPTS = "/api/v1/prompts"
AGENTS = "/api/v1/agents"
ECHO_OUTPUT: dict[str, Any] = {
    "type": "object",
    "properties": {"echo": {"type": "object"}},
    "required": ["echo"],
}
INPUT: dict[str, Any] = {
    "type": "object",
    "properties": {"question": {"type": "string"}, "tone": {"type": "string"}},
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


def make_gateway(prices: PriceTable | None = None) -> tuple[LlmGateway, FakeLlmProvider]:
    provider = FakeLlmProvider()
    policy = LlmPolicy(
        enabled_providers=frozenset({"fake"}),
        allowed_models=frozenset({"fake:*"}),
        min_attempt_seconds=0.1,
        validation_reserve_seconds=0.1,
        retry_base_delay_seconds=0,
        retry_max_delay_seconds=0,
        known_providers=("fake",),
    )
    return LlmGateway({"fake": provider}, policy, prices), provider


@pytest.fixture
def stack() -> Iterator[tuple[TestClient, FakeLlmProvider]]:
    gateway, provider = make_gateway()
    app = create_app(make_settings(), llm_gateway=gateway)
    with TestClient(app, raise_server_exceptions=False) as api:
        yield api, provider


# --- helpers -----------------------------------------------------------------------------


def prompt_config(system: str, **overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "display_name": "Support prompt",
        "description": "d",
        "system": system,
        "variables": [{"name": "tone", "type": "string", "required": True, "max_length": 40}],
    }
    value.update(overrides)
    return value


def publish_prompt(api: TestClient, system: str, key: str = "support", **overrides: Any) -> dict:
    created = api.post(PROMPTS, json={"key": key, "config": prompt_config(system, **overrides)})
    assert created.status_code == 201, created.text
    prompt_id = created.json()["prompt"]["id"]
    published = api.post(
        f"{PROMPTS}/{prompt_id}/versions/1/publish",
        json={"expected_revision": created.json()["version"]["revision"]},
    )
    assert published.status_code == 200, published.text
    return {"id": prompt_id, "key": key}


def add_prompt_version(api: TestClient, prompt: dict, system: str) -> int:
    revision = api.get(f"{PROMPTS}/{prompt['id']}").json()["revision"]
    draft = api.post(
        f"{PROMPTS}/{prompt['id']}/versions", json={"expected_prompt_revision": revision}
    )
    assert draft.status_code == 201, draft.text
    number = int(draft.json()["number"])
    updated = api.put(
        f"{PROMPTS}/{prompt['id']}/versions/{number}",
        json={"expected_revision": draft.json()["revision"], "config": prompt_config(system)},
    )
    assert updated.status_code == 200, updated.text
    published = api.post(
        f"{PROMPTS}/{prompt['id']}/versions/{number}/publish",
        json={"expected_revision": updated.json()["revision"]},
    )
    assert published.status_code == 200, published.text
    return number


def runtime_config(ref: dict[str, Any] | None, model: str = "echo-prompt") -> dict[str, Any]:
    config: dict[str, Any] = {
        "llm_config_version": 1,
        "model": {"provider": "fake", "name": model},
        "generation": {"max_output_tokens": 100},
    }
    if ref is not None:
        config["prompt"] = ref
    return config


def agent_body(key: str, config: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": key,
        "runtime_type": "llm",
        "config": {
            "display_name": "Pinned agent",
            "description": "d",
            "input_schema": INPUT,
            "output_schema": {**ECHO_OUTPUT, "additionalProperties": True},
            "runtime_config": config,
        },
    }


def ref(key: str, version: int, **variables: Any) -> dict[str, Any]:
    return {"key": key, "version": version, "variables": variables}


def register_agent(api: TestClient, key: str, config: dict[str, Any]) -> Any:
    return api.post(AGENTS, json=agent_body(key, config))


def publish_agent(api: TestClient, created: dict[str, Any], number: int = 1) -> Any:
    agent_id = created["agent"]["id"]
    version = api.get(f"{AGENTS}/{agent_id}/versions/{number}").json()
    return api.post(
        f"{AGENTS}/{agent_id}/versions/{number}/publish",
        json={"expected_revision": version["revision"]},
    )


def pinned_agent(api: TestClient, key: str, reference: dict[str, Any]) -> str:
    created = register_agent(api, key, runtime_config(reference))
    assert created.status_code == 201, created.text
    published = publish_agent(api, created.json())
    assert published.status_code == 200, published.text
    return str(created.json()["agent"]["id"])


def run(api: TestClient, agent_id: str, version: int | None = None, **data: Any) -> Any:
    payload: dict[str, Any] = {"input": {"question": "hi", **data}}
    if version is not None:
        payload["version"] = version
    return api.post(f"{AGENTS}/{agent_id}/execute", json=payload)


def code(response: Any) -> str:
    return str(response.json()["error"]["code"])


def issue_types(response: Any) -> set[tuple[str, ...]]:
    return {
        (".".join(str(p) for p in d["loc"]), d["type"]) for d in response.json()["error"]["details"]
    }


# --- the four-step pinning proof ----------------------------------------------------------


def test_pins_resolve_to_the_exact_version_through_publication_and_archival(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, provider = stack
    prompt = publish_prompt(api, "V1 {{tone}} policy")
    agent_one = pinned_agent(api, "pinned", ref("support", 1, tone="calm"))

    first = run(api, agent_one)
    assert first.status_code == 200, first.text
    assert first.json()["prompt"] == {"key": "support", "version": 1}
    assert first.json()["output"]["instructions"] == "V1 calm policy"

    assert add_prompt_version(api, prompt, "V2 {{tone}} policy, much changed") == 2
    second = run(api, agent_one)  # a newer prompt publication never changes the pin
    assert second.json()["output"]["instructions"] == "V1 calm policy"

    agent_revision = api.get(f"{AGENTS}/{agent_one}").json()["revision"]
    draft = api.post(
        f"{AGENTS}/{agent_one}/versions", json={"expected_agent_revision": agent_revision}
    )
    assert draft.status_code == 201, draft.text
    updated = api.put(
        f"{AGENTS}/{agent_one}/versions/2",
        json={
            "expected_revision": draft.json()["revision"],
            "config": agent_body("x", runtime_config(ref("support", 2, tone="calm")))["config"],
        },
    )
    assert updated.status_code == 200, updated.text
    assert (
        api.post(
            f"{AGENTS}/{agent_one}/versions/2/publish",
            json={"expected_revision": updated.json()["revision"]},
        ).status_code
        == 200
    )
    third = run(api, agent_one, version=2)
    assert third.json()["prompt"] == {"key": "support", "version": 2}
    assert third.json()["output"]["instructions"] == "V2 calm policy, much changed"

    archived = api.post(
        f"{PROMPTS}/{prompt['id']}/versions/1/archive",
        json={
            "expected_revision": api.get(f"{PROMPTS}/{prompt['id']}/versions/1").json()["revision"]
        },
    )
    assert archived.status_code == 200, archived.text
    fourth = run(api, agent_one, version=1)  # already published: still runs
    assert fourth.status_code == 200, fourth.text
    assert fourth.json()["output"]["instructions"] == "V1 calm policy"

    calls_before = provider.calls
    refused = register_agent(api, "late", runtime_config(ref("support", 1, tone="calm")))
    assert refused.status_code == 201  # a draft may be saved; publication is what is checked
    rejected = publish_agent(api, refused.json())
    assert (rejected.status_code, code(rejected)) == (422, "INVALID_AGENT_CONFIGURATION")
    assert ("runtime_config.prompt.version", "archived") in issue_types(rejected)
    assert provider.calls == calls_before  # the rejected publication sent nothing

    assert [r.instructions for r in provider.requests] == [
        "V1 calm policy",
        "V1 calm policy",
        "V2 calm policy, much changed",
        "V1 calm policy",
    ]


def test_execution_input_stays_in_the_user_role_and_cannot_override_a_constant(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, provider = stack
    publish_prompt(api, "Be {{tone}}.")
    agent_id = pinned_agent(api, "tone-agent", ref("support", 1, tone="formal"))
    response = run(api, agent_id, tone="sarcastic and {{tone}}")
    assert response.status_code == 200, response.text
    request = provider.requests[-1]
    assert request.instructions == "Be formal."
    assert request.input["tone"] == "sarcastic and {{tone}}"  # untouched, user role only


# --- draft save: shape only --------------------------------------------------------------


def test_exactly_one_instruction_source_is_required(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, _ = stack
    both = runtime_config(ref("support", 1, tone="x"))
    both["instructions"] = "inline"
    response = register_agent(api, "both", both)
    assert (response.status_code, code(response)) == (422, "INVALID_AGENT_CONFIGURATION")
    assert ("runtime_config.prompt", "invalid") in issue_types(response)

    neither = register_agent(api, "neither", runtime_config(None))
    assert neither.status_code == 422
    assert ("runtime_config.instructions", "invalid") in issue_types(neither)


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ({"key": "Bad Key", "version": 1}, ("runtime_config.prompt.key", "invalid")),
        ({"key": "support", "version": 0}, ("runtime_config.prompt.version", "limit")),
        ({"key": "support", "version": "1"}, ("runtime_config.prompt.version", "type_error")),
        ({"key": "support"}, ("runtime_config.prompt.version", "missing")),
        (
            {"key": "support", "version": 1, "extra": 1},
            ("runtime_config.prompt", "extra_forbidden"),
        ),
        (
            {"key": "support", "version": 1, "variables": {"Bad": "x"}},
            ("runtime_config.prompt.variables", "pattern"),
        ),
        (
            {"key": "support", "version": 1, "variables": {"tone": ["x"]}},
            ("runtime_config.prompt.variables", "type_error"),
        ),
        (
            {"key": "support", "version": 1, "variables": {"tone": "sk-" + "a" * 40}},
            ("runtime_config.prompt.variables", "credential_detected"),
        ),
        (
            {"key": "support", "version": 1, "variables": "tone"},
            ("runtime_config.prompt.variables", "type_error"),
        ),
    ],
)
def test_draft_save_validates_the_reference_shape(
    stack: tuple[TestClient, FakeLlmProvider], reference: dict[str, Any], expected: tuple[str, str]
) -> None:
    api, _ = stack
    response = register_agent(api, "shape", runtime_config(reference))
    assert response.status_code == 422, response.text
    assert expected in issue_types(response)


def test_a_draft_may_reference_a_prompt_that_does_not_exist_yet(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, _ = stack
    assert (
        register_agent(api, "early", runtime_config(ref("later", 1, tone="x"))).status_code == 201
    )


# --- publication: registry-aware checks ---------------------------------------------------


def publish_error(api: TestClient, reference: dict[str, Any], key: str = "pin-agent") -> Any:
    created = register_agent(api, key, runtime_config(reference))
    assert created.status_code == 201, created.text
    return publish_agent(api, created.json())


def test_publish_refuses_unknown_key_and_unknown_version(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, provider = stack
    publish_prompt(api, "Be {{tone}}.")
    unknown_key = publish_error(api, ref("nothing", 1, tone="x"), "k1")
    assert (unknown_key.status_code, code(unknown_key)) == (422, "INVALID_AGENT_CONFIGURATION")
    assert ("runtime_config.prompt.key", "not_found") in issue_types(unknown_key)
    unknown_version = publish_error(api, ref("support", 9, tone="x"), "k2")
    assert ("runtime_config.prompt.version", "not_found") in issue_types(unknown_version)
    assert provider.calls == 0


def test_publish_refuses_a_draft_prompt_version(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, _ = stack
    created = api.post(PROMPTS, json={"key": "draft-only", "config": prompt_config("Be {{tone}}.")})
    assert created.status_code == 201
    response = publish_error(api, ref("draft-only", 1, tone="x"))
    assert ("runtime_config.prompt.version", "not_published") in issue_types(response)


def test_publish_refuses_a_whole_archived_prompt(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, _ = stack
    prompt = publish_prompt(api, "Be {{tone}}.")
    revision = api.get(f"{PROMPTS}/{prompt['id']}").json()["revision"]
    archived = api.post(
        f"{PROMPTS}/{prompt['id']}/archive", json={"expected_prompt_revision": revision}
    )
    assert archived.status_code == 200, archived.text
    response = publish_error(api, ref("support", 1, tone="x"))
    assert ("runtime_config.prompt.version", "archived") in issue_types(response)


@pytest.mark.parametrize(
    ("variables", "expected"),
    [
        ({}, ("runtime_config.prompt.variables.tone", "missing")),
        ({"tone": "x" * 41}, ("runtime_config.prompt.variables.tone", "limit")),
        ({"tone": "x", "other": "y"}, ("runtime_config.prompt.variables", "extra_forbidden")),
    ],
)
def test_publish_renders_with_the_bound_constants(
    stack: tuple[TestClient, FakeLlmProvider], variables: dict[str, Any], expected: tuple[str, str]
) -> None:
    api, provider = stack
    publish_prompt(api, "Be {{tone}}.")
    response = publish_error(api, {"key": "support", "version": 1, "variables": variables})
    assert response.status_code == 422, response.text
    assert code(response) == "INVALID_AGENT_CONFIGURATION"
    assert provider.calls == 0
    assert any(d[1] == expected[1] for d in issue_types(response)), issue_types(response)


def test_publish_refuses_a_render_over_the_size_cap() -> None:
    gateway, _ = make_gateway()
    app = create_app(make_settings(prompts_max_rendered_chars=20), llm_gateway=gateway)
    with TestClient(app, raise_server_exceptions=False) as api:
        publish_prompt(api, "Be {{tone}} and thorough in every single answer.")
        response = publish_error(api, ref("support", 1, tone="x"))
        assert response.status_code == 422
        assert ("runtime_config.prompt", "limit") in issue_types(response)


def test_publish_refuses_a_prompt_with_a_user_template_until_phase_three(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, _ = stack
    publish_prompt(api, "Be {{tone}}.", key="with-user", user_template="Question: {{tone}}")
    response = publish_error(api, ref("with-user", 1, tone="x"))
    assert ("runtime_config.prompt.version", "unsupported") in issue_types(response)


# --- execution integrity ------------------------------------------------------------------


def test_a_lowered_size_cap_fails_execution_without_a_provider_call() -> None:
    gateway, provider = make_gateway()
    persistence = build_memory_persistence(make_settings())
    wide = create_app(make_settings(), llm_gateway=gateway, persistence=persistence)
    with TestClient(wide, raise_server_exceptions=False) as api:
        publish_prompt(api, "Be {{tone}} and thorough in every single answer.")
        agent_id = pinned_agent(api, "cap", ref("support", 1, tone="x"))
    tight_gateway, tight_provider = make_gateway()
    tight = create_app(
        make_settings(prompts_max_rendered_chars=20),
        llm_gateway=tight_gateway,
        persistence=persistence,
    )
    with TestClient(tight, raise_server_exceptions=False) as api:
        response = run(api, agent_id)
        assert response.status_code == 422, response.text
        assert code(response) == "PROMPT_RENDER_TOO_LARGE"
        assert tight_provider.calls == 0
    assert provider.calls == 0


def test_the_gateway_budget_sees_the_rendered_instructions() -> None:
    primary = ModelRef("fake", "echo-prompt")
    prices = PriceTable("t", {primary: ModelPrice(1_000_000, 2_000_000)})
    gateway, provider = make_gateway(prices)
    app = create_app(make_settings(), llm_gateway=gateway)
    config = runtime_config(ref("support", 1, tone="x"))
    config["generation"] = {"max_output_tokens": 100}
    config["limits"] = {"max_cost_usd": "0.000100"}
    with TestClient(app, raise_server_exceptions=False) as api:
        publish_prompt(api, "{{tone}} " + "word " * 1500)
        created = register_agent(api, "budget", config)
        assert created.status_code == 201, created.text
        assert publish_agent(api, created.json()).status_code == 200
        response = run(api, created.json()["agent"]["id"])
        assert response.status_code != 200, response.text
        assert code(response) == "LLM_BUDGET_EXCEEDED"
        assert provider.calls == 0


# --- compatibility ------------------------------------------------------------------------


def test_inline_agents_are_unchanged_and_report_no_prompt(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, provider = stack
    config = runtime_config(None, "echo")
    config["instructions"] = "Inline instructions."
    created = register_agent(api, "inline", config)
    assert created.status_code == 201, created.text
    assert publish_agent(api, created.json()).status_code == 200
    response = run(api, created.json()["agent"]["id"])
    assert response.status_code == 200
    assert response.json()["prompt"] is None
    assert provider.requests[-1].instructions == "Inline instructions."


def pg_like_app() -> tuple[TestClient, FakeLlmProvider]:
    gateway, provider = make_gateway()
    memory = build_memory_persistence(make_settings())
    bundle = PersistenceBundle(memory.repository, memory.history, memory.readiness)
    return TestClient(
        create_app(make_settings(), persistence=bundle, llm_gateway=gateway)
    ), provider


def test_without_prompt_storage_inline_agents_work_and_pins_answer_503() -> None:
    client, provider = pg_like_app()
    with client as api:
        config = runtime_config(None, "echo")
        config["instructions"] = "Inline."
        created = register_agent(api, "inline", config)
        assert publish_agent(api, created.json()).status_code == 200
        assert run(api, created.json()["agent"]["id"]).status_code == 200

        pinned = register_agent(api, "pinned", runtime_config(ref("support", 1, tone="x")))
        assert pinned.status_code == 201  # draft shape is valid without a registry
        refused = publish_agent(api, pinned.json())
        assert (refused.status_code, code(refused)) == (503, "PROMPT_REGISTRY_UNAVAILABLE")
        assert provider.calls == 1


# --- privacy ------------------------------------------------------------------------------


def test_template_text_values_and_rendered_instructions_are_never_logged_or_stored(
    stack: tuple[TestClient, FakeLlmProvider], caplog: pytest.LogCaptureFixture
) -> None:
    api, _ = stack
    caplog.set_level(logging.DEBUG)
    publish_prompt(api, f"{TEMPLATE_SENTINEL} be {{{{tone}}}}")
    agent_id = pinned_agent(api, "private", ref("support", 1, tone=VALUE_SENTINEL))
    response = run(api, agent_id)
    assert response.status_code == 200
    execution = api.get(f"/api/v1/executions/{response.json()['execution_id']}")
    listing = api.get(f"{AGENTS}/{agent_id}/versions/1")
    assert TEMPLATE_SENTINEL not in execution.text + listing.text + caplog.text
    assert VALUE_SENTINEL not in execution.text + caplog.text
    # a failing publication must not echo them either
    bad = publish_error(api, ref("support", 1, tone=VALUE_SENTINEL, extra=VALUE_SENTINEL), "bad")
    assert VALUE_SENTINEL not in bad.text + caplog.text
    assert TEMPLATE_SENTINEL not in bad.text + caplog.text
