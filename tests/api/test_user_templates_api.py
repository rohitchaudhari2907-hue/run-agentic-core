"""M5 Phase 3: user-template binding at publication and execution (offline fake provider)."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.prompts import VALUE_SENTINEL
from test_prompt_pinning_api import (
    AGENTS,
    add_prompt_version,
    code,
    issue_types,
    make_gateway,
    make_settings,
    publish_agent,
    publish_prompt,
    ref,
    run,
    runtime_config,
)

from run_agentic.infrastructure.llm.fake import FakeLlmProvider
from run_agentic.main import create_app

INPUT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "question": {"type": "string"},
        "count": {"type": "integer"},
        "ratio": {"type": "number"},
        "urgent": {"type": "boolean"},
        "tone": {"type": "string"},
        "maybe": {"type": ["string", "null"]},
    },
    "required": ["question"],
    "additionalProperties": False,
}


@pytest.fixture
def stack() -> Iterator[tuple[TestClient, FakeLlmProvider]]:
    gateway, provider = make_gateway()
    app = create_app(make_settings(), llm_gateway=gateway)
    with TestClient(app, raise_server_exceptions=False) as api:
        yield api, provider


def variable(name: str, type_: str = "string", **extra: Any) -> dict[str, Any]:
    return {"name": name, "type": type_, "required": True, **extra}


def templated(
    api: TestClient, system: str, user: str, *variables: dict[str, Any], key: str = "support"
) -> dict[str, Any]:
    return publish_prompt(api, system, key, user_template=user, variables=list(variables))


def register(api: TestClient, key: str, reference: dict[str, Any]) -> Any:
    body = {
        "key": key,
        "runtime_type": "llm",
        "config": {
            "display_name": "Templated",
            "description": "d",
            "input_schema": INPUT,
            "output_schema": {"type": "object"},
            "runtime_config": runtime_config(reference),
        },
    }
    created = api.post(AGENTS, json=body)
    assert created.status_code == 201, created.text
    return created.json()


def agent(api: TestClient, reference: dict[str, Any], key: str = "templated") -> str:
    created = register(api, key, reference)
    published = publish_agent(api, created)
    assert published.status_code == 200, published.text
    return str(created["agent"]["id"])


def test_input_fills_the_user_template_and_the_response_shows_what_was_sent(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, provider = stack
    templated(
        api,
        "Be {{tone}}.",
        "Q={{question}} n={{count}} r={{ratio}} u={{urgent}}",
        variable("tone"),
        variable("question"),
        variable("count", "integer", required=False, default=1),
        variable("ratio", "number", required=False, default=0.5),
        variable("urgent", "boolean", required=False, default=False),
    )
    agent_id = agent(api, ref("support", 1, tone="calm"))
    given = run(api, agent_id, count=3, ratio=2, urgent=True)
    assert given.status_code == 200, given.text
    assert given.json()["output"] == {
        "instructions": "Be calm.",
        "user_text": "Q=hi n=3 r=2 u=true",
    }
    defaulted = run(api, agent_id)
    assert defaulted.json()["output"]["user_text"] == "Q=hi n=1 r=0.5 u=false"
    assert provider.requests[-1].user_text == "Q=hi n=1 r=0.5 u=false"


def test_a_name_used_by_the_system_template_is_a_constant_in_both_messages(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, _ = stack
    templated(
        api,
        "Be {{tone}}.",
        "{{question}} ({{tone}})",
        variable("tone"),
        variable("question"),
    )
    response = run(api, agent(api, ref("support", 1, tone="calm")), tone="rude")
    assert response.json()["output"] == {"instructions": "Be calm.", "user_text": "hi (calm)"}


def test_a_newer_template_never_changes_a_pinned_agent(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, _ = stack
    prompt = templated(api, "Sys.", "ONE {{question}}", variable("question"))
    agent_id = agent(api, ref("support", 1))
    assert add_prompt_version(api, prompt, "Be {{tone}}.") == 2
    assert run(api, agent_id).json()["output"]["user_text"] == "ONE hi"


@pytest.mark.parametrize(
    ("variables", "constants", "expected"),
    [
        ([variable("absent")], {}, "input_field_missing"),
        ([variable("maybe")], {}, "input_type_mismatch"),
        ([variable("question", "integer")], {}, "input_type_mismatch"),
        ([variable("count", "integer")], {}, "input_field_optional"),
        ([variable("question")], {"question": "fixed"}, "invalid"),
    ],
    ids=["no-field", "union-type", "wrong-type", "optional-field", "constant-for-input"],
)
def test_publication_validates_input_bindings(
    stack: tuple[TestClient, FakeLlmProvider],
    variables: list[dict[str, Any]],
    constants: dict[str, Any],
    expected: str,
) -> None:
    api, provider = stack
    name = variables[0]["name"]
    templated(api, "Sys.", f"{{{{{name}}}}}", *variables)
    response = publish_agent(api, register(api, "bad", ref("support", 1, **constants)))
    assert (response.status_code, code(response)) == (422, "INVALID_AGENT_CONFIGURATION")
    assert (f"runtime_config.prompt.variables.{name}", expected) in issue_types(response)
    assert provider.calls == 0


@pytest.mark.parametrize(
    ("constants", "expected"),
    [({}, "missing"), ({"tone": "x", "other": "y"}, "extra_forbidden")],
)
def test_publication_still_validates_the_system_constants(
    stack: tuple[TestClient, FakeLlmProvider], constants: dict[str, Any], expected: str
) -> None:
    api, _ = stack
    templated(api, "Be {{tone}}.", "{{question}}", variable("tone"), variable("question"))
    response = publish_agent(api, register(api, "bad", ref("support", 1, **constants)))
    assert expected in {kind for _, kind in issue_types(response)}


def test_publication_refuses_a_template_whose_fixed_text_already_exceeds_the_cap() -> None:
    gateway, _ = make_gateway()
    app = create_app(make_settings(prompts_max_rendered_chars=20), llm_gateway=gateway)
    with TestClient(app, raise_server_exceptions=False) as api:
        templated(api, "Sys.", "a very long fixed text {{question}}", variable("question"))
        response = publish_agent(api, register(api, "big", ref("support", 1)))
        assert ("runtime_config.prompt", "limit") in issue_types(response)


@pytest.mark.parametrize(
    ("data", "error"),
    [
        ({"question": VALUE_SENTINEL}, "PROMPT_VARIABLE_INVALID"),
        ({"question": "a\x00b"}, "PROMPT_VARIABLE_INVALID"),
    ],
    ids=["over-max-length", "nul"],
)
def test_bad_values_are_refused_before_any_provider_call(
    stack: tuple[TestClient, FakeLlmProvider], data: dict[str, Any], error: str
) -> None:
    api, provider = stack
    templated(api, "Sys.", "{{question}}", variable("question", max_length=5))
    agent_id = agent(api, ref("support", 1))
    response = api.post(f"{AGENTS}/{agent_id}/execute", json={"input": data})
    assert response.status_code == 422, response.text
    assert code(response) == error
    assert VALUE_SENTINEL not in response.text
    assert provider.calls == 0


def test_an_expanded_user_message_over_the_cap_is_refused_before_any_call(
    stack: tuple[TestClient, FakeLlmProvider],
) -> None:
    api, provider = stack
    templated(api, "Sys.", "{{question}}" * 100, variable("question"))
    agent_id = agent(api, ref("support", 1))
    response = api.post(f"{AGENTS}/{agent_id}/execute", json={"input": {"question": "x" * 100}})
    assert (response.status_code, code(response)) == (422, "PROMPT_RENDER_TOO_LARGE")
    assert provider.calls == 0
