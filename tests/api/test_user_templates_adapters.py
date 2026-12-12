"""M5 Phase 3 at the provider request boundary: the three real SDKs over mocked transports.

Each test inspects the HTTP body the SDK actually produced. Nothing reaches a network and no
provider is called; these tests say nothing about how a live provider would answer.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.openai_stack import Stack, settings

from run_agentic.main import create_app

pytest.importorskip("openai")
pytest.importorskip("anthropic")
pytest.importorskip("aiobotocore")

from support.anthropic_stack import anthropic_stack
from support.anthropic_wire import ok as anthropic_ok
from support.bedrock_stack import bedrock_stack
from support.bedrock_wire import offline_network_guard  # noqa: F401 - registers "offline_aws"
from support.bedrock_wire import ok as bedrock_ok
from support.openai_wire import Wire
from support.openai_wire import ok as openai_ok

pytestmark = pytest.mark.usefixtures("offline_aws")

BASE = "/api/v1"
SYSTEM_SENTINEL = "SYSTEM-SENTINEL-41aa"
USER_SENTINEL = "USER-SENTINEL-77bc"
CONSTANT_SENTINEL = "CONSTANT-SENTINEL-19de"
INPUT_SENTINEL = "INPUT-SENTINEL-08fe"
SYSTEM = f"{SYSTEM_SENTINEL} You are {{{{tone}}}}."
USER = f"{USER_SENTINEL} Question: {{{{question}}}} (tone {{{{tone}}}}) again: {{{{question}}}}"


@dataclass
class Provider:
    name: str
    build: Callable[..., Stack]
    system: Callable[[dict[str, Any]], str]
    user: Callable[[dict[str, Any]], str]


def _openai_stack(**kwargs: Any) -> Stack:
    return Stack(Wire(openai_ok()), settings(**kwargs))


PROVIDERS = [
    Provider(
        "openai",
        _openai_stack,
        lambda body: body["instructions"],
        lambda body: body["input"][0]["content"],
    ),
    Provider(
        "anthropic",
        lambda: anthropic_stack(anthropic_ok()),
        lambda body: body["system"],
        lambda body: body["messages"][0]["content"],
    ),
    Provider(
        "bedrock",
        lambda: bedrock_stack(bedrock_ok()),
        lambda body: body["system"][0]["text"],
        lambda body: body["messages"][0]["content"][0]["text"],
    ),
]


def serving(stack: Stack) -> TestClient:
    return TestClient(
        create_app(stack.settings, llm_gateway=stack.gateway), raise_server_exceptions=False
    )


def publish_prompt(client: TestClient, system: str, user: str | None) -> None:
    names = [n for n in ("tone", "question") if f"{{{{{n}}}}}" in system + (user or "")]
    created = client.post(
        f"{BASE}/prompts",
        json={
            "key": "boundary",
            "config": {
                "display_name": "Boundary",
                "description": "d",
                "system": system,
                "user_template": user,
                "variables": [{"name": n, "type": "string", "required": True} for n in names],
            },
        },
    )
    assert created.status_code == 201, created.text
    published = client.post(
        f"{BASE}/prompts/{created.json()['prompt']['id']}/versions/1/publish",
        json={"expected_revision": 1},
    )
    assert published.status_code == 200, published.text


def pinned_agent(
    client: TestClient,
    stack: Stack,
    constants: dict[str, Any],
    *,
    limits: dict[str, Any] | None = None,
) -> str:
    created = client.post(
        f"{BASE}/agents",
        json={
            "key": "templated",
            "runtime_type": "llm",
            "config": {
                "display_name": "Templated",
                "description": "d",
                "input_schema": {
                    "type": "object",
                    "properties": {"question": {"type": "string"}, "tone": {"type": "string"}},
                    "required": ["question"],
                    "additionalProperties": False,
                },
                "output_schema": {
                    "type": "object",
                    "properties": {"answer": {"type": "string"}},
                    "required": ["answer"],
                    "additionalProperties": False,
                },
                "runtime_config": {
                    "llm_config_version": 1,
                    "model": {"provider": stack.provider_name, "name": stack.model},
                    "prompt": {"key": "boundary", "version": 1, "variables": constants},
                    "generation": {"max_output_tokens": 100},
                    "limits": limits or {},
                },
            },
        },
    )
    assert created.status_code == 201, created.text
    agent_id = str(created.json()["agent"]["id"])
    published = client.post(
        f"{BASE}/agents/{agent_id}/versions/1/publish", json={"expected_revision": 1}
    )
    assert published.status_code == 200, published.text
    return agent_id


def execute(client: TestClient, agent_id: str, **data: Any) -> Any:
    return client.post(f"{BASE}/agents/{agent_id}/execute", json={"input": data})


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda p: p.name)
def test_the_sdk_sends_the_exact_rendered_system_and_user_text(provider: Provider) -> None:
    stack = provider.build()
    with serving(stack) as client:
        publish_prompt(client, SYSTEM, USER)
        agent_id = pinned_agent(client, stack, {"tone": "formal"})
        # input tries to override the system constant "tone", and carries a placeholder
        response = execute(client, agent_id, question="why {{tone}}?", tone="rude")
    assert response.status_code == 200, response.text
    assert len(stack.wire.requests) == 1
    body = stack.wire.requests[0].body
    assert provider.system(body) == f"{SYSTEM_SENTINEL} You are formal."
    assert provider.user(body) == (
        f"{USER_SENTINEL} Question: why {{{{tone}}}}? (tone formal) again: why {{{{tone}}}}?"
    )
    assert "rude" not in json.dumps(body)  # unreferenced input is not sent at all


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda p: p.name)
def test_without_a_user_template_the_input_is_sent_as_the_same_json_as_before(
    provider: Provider,
) -> None:
    stack = provider.build()
    with serving(stack) as client:
        publish_prompt(client, "You are {{tone}}.", None)
        agent_id = pinned_agent(client, stack, {"tone": "formal"})
        response = execute(client, agent_id, question="héllo", tone="rude")
    assert response.status_code == 200, response.text
    body = stack.wire.requests[0].body
    assert provider.user(body) == json.dumps(
        {"question": "héllo", "tone": "rude"}, ensure_ascii=False
    )
    assert provider.system(body) == "You are formal."


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda p: p.name)
def test_an_empty_rendered_message_is_not_replaced_by_the_input(provider: Provider) -> None:
    stack = provider.build()
    with serving(stack) as client:
        publish_prompt(client, "Sys.", "{{question}}")
        agent_id = pinned_agent(client, stack, {})
        execute(client, agent_id, question="")
    # The mocked transport answers anything; a live provider may reject an empty message.
    assert [provider.user(r.body) for r in stack.wire.requests] == [""]


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda p: p.name)
def test_an_expanded_message_over_budget_reaches_no_transport(provider: Provider) -> None:
    stack = provider.build()
    with serving(stack) as client:
        publish_prompt(client, "Sys.", "{{question}}" * 60)
        agent_id = pinned_agent(client, stack, {}, limits={"max_cost_usd": "0.000400"})
        small = execute(client, agent_id, question="ab")
        assert small.status_code == 200, small.text  # the budget admits a short expansion
        sent = len(stack.wire.requests)
        big = execute(client, agent_id, question="x" * 100)  # raw input is small; 6000 expanded
    assert big.json()["error"]["code"] == "LLM_BUDGET_EXCEEDED", big.text
    assert len(stack.wire.requests) == sent


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda p: p.name)
def test_no_prompt_or_input_text_leaks_into_logs_history_or_errors(
    provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    stack = provider.build()
    with serving(stack) as client:
        publish_prompt(client, SYSTEM, USER)
        agent_id = pinned_agent(client, stack, {"tone": CONSTANT_SENTINEL})
        ok_run = execute(client, agent_id, question=INPUT_SENTINEL)
        too_large = execute(client, agent_id, question=INPUT_SENTINEL * 500)
        history = client.get(f"{BASE}/executions?limit=10")
        records = "".join(
            client.get(f"{BASE}/executions/{item['execution_id']}").text
            for item in history.json()["items"]
        )
    assert ok_run.status_code == 200, ok_run.text
    assert too_large.status_code == 422, too_large.text
    assert too_large.json()["error"]["code"] == "PROMPT_RENDER_TOO_LARGE"
    haystack = caplog.text + history.text + records + too_large.text
    for sentinel in (SYSTEM_SENTINEL, USER_SENTINEL, CONSTANT_SENTINEL, INPUT_SENTINEL):
        assert sentinel not in haystack
