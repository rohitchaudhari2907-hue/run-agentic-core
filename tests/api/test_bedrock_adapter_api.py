"""Registered LLM agents through the REAL Bedrock adapter on the real aiobotocore client (memory).

The execution API, gateway, adapter and the AWS SDK's own validation, signing, retry loop and
parsing run; only the HTTP send is replaced (``before-send``) and ``offline_aws`` makes any contact
with AWS, a credential endpoint or instance metadata impossible and detectable. Every case asserts
how many transport requests the SDK attempted and whether the fallback route was ever contacted,
then reads the same execution back through the history API. Skipped without the ``bedrock`` extra.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.bedrock_stack import bedrock_stack
from support.bedrock_wire import (
    DUMMY_KEY,
    MISSING,
    PRIVATE,
    REQUEST_ID,
    Handler,
    answer,
    error,
    offline_network_guard,  # noqa: F401 - registers the `offline_aws` fixture
    ok,
    raises,
)
from support.openai_stack import Stack

pytest.importorskip("aiobotocore")

from botocore import exceptions as boto

from run_agentic.main import create_app

pytestmark = pytest.mark.usefixtures("offline_aws")

SENTINEL_QUESTION = "PRIVATE-QUESTION-6e2a"
FILTERED = "LLM_CONTENT_FILTERED"
INCOMPLETE = "LLM_OUTPUT_INCOMPLETE"
PARTIAL = {"text": '{"answer": "par'}
StackFor = Callable[..., Stack]


def serving(stack: Stack) -> Any:
    return TestClient(
        create_app(stack.settings, llm_gateway=stack.gateway), raise_server_exceptions=False
    )


@pytest.fixture
def stack_for() -> StackFor:
    return bedrock_stack


def attempts(record: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [(a["number"], a["provider"], a["outcome"], a["dispatched"]) for a in record["attempts"]]


# --- completed answers ------------------------------------------------------------------------


def test_success_reports_the_requested_model_usage_and_estimated_cost(stack_for: StackFor) -> None:
    stack = stack_for(ok())
    with serving(stack) as client:
        response = stack.run(client, stack.register(client), SENTINEL_QUESTION)
        record = stack.latest(client)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["output"] == {"answer": "42"}
    assert data["usage"] == {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}
    assert data["usage_status"] == "reported"
    assert data["model"] == {
        "provider": "bedrock",
        "name": "test.model-v1:0",  # requested
        "response_model": None,  # Converse cannot report which model answered
        "fallback_used": False,
    }
    assert data["cost"] == {"estimated_usd": "0.000010", "price_table": "bedrock-prices"}
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)
    assert record["status"] == "completed"
    assert attempts(record) == [(1, "bedrock", "succeeded", True)]
    assert record["attempts"][0]["provider_request_id"] == REQUEST_ID
    assert record["attempts"][0]["response_model"] is None
    assert record["usage"] == data["usage"]
    assert SENTINEL_QUESTION not in json.dumps(record) + response.text  # the input is never echoed


def test_a_known_zero_usage_is_zero_and_a_free_call_costs_zero(stack_for: StackFor) -> None:
    usage = {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}
    stack = stack_for(ok(usage=usage))
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert data["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    assert data["usage_status"] == "reported"
    assert data["cost"]["estimated_usd"] == "0.000000"
    assert record["usage"] == data["usage"]


@pytest.mark.parametrize("usage", [MISSING, None, {"inputTokens": 5}])
def test_absent_or_incomplete_usage_stays_unknown_everywhere(
    stack_for: StackFor, usage: Any
) -> None:
    stack = stack_for(ok(usage=usage))
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert data["status"] == "completed"
    assert data["usage"] is None  # unknown, not zero
    assert data["usage_status"] == "unknown"
    assert data["cost"] is None
    assert record["usage"] is None
    assert record["attempts"][0]["usage"] is None
    assert record["attempts"][0]["estimated_cost"] is None


def test_a_temperature_is_supported_and_reaches_the_request(stack_for: StackFor) -> None:
    stack = stack_for(ok())
    with serving(stack) as client:
        agent_id = stack.register(client, generation={"temperature": 0.2})
        assert stack.run(client, agent_id).status_code == 200
    assert stack.wire.requests[0].body["inferenceConfig"] == {"maxTokens": 100, "temperature": 0.2}


# --- answers that must never succeed ----------------------------------------------------------


@pytest.mark.parametrize(
    ("handler", "status", "code", "outcome"),
    [
        (answer(stop="content_filtered", content=[]), 422, FILTERED, "content_filtered"),
        (answer(stop="guardrail_intervened", content=[]), 422, FILTERED, "content_filtered"),
        (answer(stop="max_tokens", content=[PARTIAL]), 502, INCOMPLETE, "incomplete"),
        (answer(stop="model_context_window_exceeded"), 502, "LLM_OUTPUT_INCOMPLETE", "incomplete"),
        (answer(stop="malformed_model_output"), 502, "LLM_OUTPUT_INCOMPLETE", "incomplete"),
        (answer(stop="tool_use"), 502, "LLM_OUTPUT_INCOMPLETE", "incomplete"),
        (ok(PRIVATE), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # not JSON (a prose refusal)
        (ok('{"unexpected": 1}'), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # wrong shape
        (ok('{"answer": 42}'), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # wrong type
        (answer(content=[]), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # no text at all
    ],
)  # fmt: skip
def test_filtered_truncated_and_invalid_output_never_complete(
    stack_for: StackFor, handler: Handler, status: int, code: str, outcome: str
) -> None:
    stack = stack_for(handler)
    with serving(stack) as client:
        response = stack.run(client, stack.register(client))
        record = stack.latest(client)
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert PRIVATE not in response.text
    assert record["status"] == "failed"
    assert record["error_code"] == code
    assert attempts(record) == [(1, "bedrock", outcome, True)]
    assert record["attempts"][0]["usage"] == {
        "input_tokens": 12,
        "output_tokens": 3,
        "total_tokens": 15,
    }
    assert record["usage"] == record["attempts"][0]["usage"]  # tokens that were spent stay known
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)  # no retry, no fallback
    assert PRIVATE not in json.dumps(record)


# --- failures and the gateway's decisions -----------------------------------------------------


def test_a_rate_limit_without_a_fallback_asks_the_caller_to_wait(stack_for: StackFor) -> None:
    stack = stack_for(error("ThrottlingException", 429, **{"retry-after": "7"}))
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, fallback=False))
        record = stack.latest(client)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "LLM_RATE_LIMITED"
    assert response.headers["retry-after"] == "7"
    assert len(stack.wire.requests) == 1  # a 7 s wait does not fit the deadline: not retried
    assert attempts(record) == [(1, "bedrock", "rate_limited", True)]
    assert record["attempts"][0]["usage"] is None


@pytest.mark.parametrize(
    "handler",
    [
        error("ThrottlingException", 429),
        error("ServiceUnavailableException", 503),
        error("InternalServerException", 500),
        error("ModelNotReadyException", 429),
        error("ServiceQuotaExceededException", 400),
    ],
)
def test_a_provider_that_is_unusable_falls_back_once_and_both_routes_are_recorded(
    stack_for: StackFor, handler: Handler
) -> None:
    stack = stack_for(handler)
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 1)
    assert data["model"]["provider"] == "fake"
    assert data["model"]["fallback_used"] is True
    assert [a[1] for a in attempts(record)] == ["bedrock", "fake"]
    assert attempts(record)[1][2:] == ("succeeded", True)
    assert record["usage_status"] == "partial"  # the rejected first call reported nothing


@pytest.mark.parametrize(
    "handler",
    [
        raises(boto.ReadTimeoutError(endpoint_url="x")),  # the SDK gave up waiting after sending
        error("ModelTimeoutException", 408),  # the service says the model ran too long
        raises(boto.ConnectionClosedError(endpoint_url="x")),
    ],
)
def test_the_ambiguous_timeout_after_dispatch_is_one_request_and_never_a_fallback(
    stack_for: StackFor, handler: Handler
) -> None:
    stack = stack_for(handler, fallback_script=[])
    with serving(stack) as client:
        agent_id = stack.register(client)  # a fallback route IS published and enabled
        response = stack.run(client, agent_id)
        record = stack.latest(client)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "LLM_OUTCOME_UNKNOWN"
    assert len(stack.wire.requests) == 1  # exactly one SDK transport request (retries are off)
    assert stack.fallback.calls == 0  # zero fallback calls: the first call may have been billed
    assert record["status"] == "failed"
    assert attempts(record) == [(1, "bedrock", "outcome_unknown", True)]
    assert record["attempts"][0]["usage"] is None  # unknown, not zero
    assert record["usage"] is None
    assert record["usage_status"] == "unknown"
    assert record["cost"] is None


def test_a_connection_that_never_opened_falls_back_as_not_sent(stack_for: StackFor) -> None:
    stack = stack_for(raises(boto.EndpointConnectionError(endpoint_url="x")))
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert data["status"] == "completed"
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 1)
    assert attempts(record) == [
        (1, "bedrock", "unavailable", False),
        (2, "fake", "succeeded", True),
    ]


def test_missing_credentials_send_nothing_and_do_not_fall_back(stack_for: StackFor) -> None:
    stack = stack_for(ok(), credentials={}, fallback_script=[])
    with serving(stack) as client:
        response = stack.run(client, stack.register(client))  # a fallback route is published
        record = stack.latest(client)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "LLM_PROVIDER_AUTH_FAILED"
    assert (stack.wire.requests, stack.fallback.calls) == ([], 0)  # not one transport request
    assert attempts(record) == [(1, "bedrock", "auth_failed", False)]  # known not to have been sent


def test_the_deadline_expiring_during_the_call_cancels_the_sdk_work(stack_for: StackFor) -> None:
    cancelled: list[bool] = []

    async def slow(_: Any) -> Any:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        raise AssertionError  # pragma: no cover

    stack = stack_for(slow, fallback_script=[])
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, version_timeout=1.5))
        record = stack.latest(client)
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "AGENT_TIMEOUT"
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)
    assert cancelled == [True]  # the SDK's in-flight request was cancelled, not left running
    assert record["status"] == "timed_out"
    assert attempts(record) == [(1, "bedrock", "timed_out", True)]
    assert record["attempts"][0]["usage"] is None


@pytest.mark.parametrize(
    ("handler", "status", "code"),
    [
        (error("AccessDeniedException", 403), 503, "LLM_PROVIDER_AUTH_FAILED"),
        (error("ValidationException", 400), 502, "LLM_REQUEST_REJECTED"),
        (error("ResourceNotFoundException", 404), 502, "LLM_REQUEST_REJECTED"),
        (error("ModelErrorException", 424), 502, "LLM_REQUEST_REJECTED"),
    ],
)
def test_other_definitive_failures_neither_retry_nor_fall_back(
    stack_for: StackFor, handler: Handler, status: int, code: str
) -> None:
    stack = stack_for(handler, fallback_script=[])
    with serving(stack) as client:
        response = stack.run(client, stack.register(client))
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)
    assert PRIVATE not in response.text


# --- configuration, publication and secrets ---------------------------------------------------


def test_without_a_region_nothing_is_sent_and_discovery_says_not_configured(
    stack_for: StackFor,
) -> None:
    stack = stack_for(ok(), api_key=None)  # api_key=None: no region
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, fallback=False))
        record = stack.latest(client)
        providers = client.get("/api/v1/runtimes").json()["items"]
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "LLM_PROVIDER_NOT_CONFIGURED"
    assert stack.wire.requests == []
    assert attempts(record) == [(1, "bedrock", "not_dispatched", False)]
    llm = next(item for item in providers if item["type"] == "llm")
    assert {"provider": "bedrock", "configured": False} in llm["details"]["enabled_providers"]
    assert DUMMY_KEY not in json.dumps(providers)


def test_publication_refuses_strict_mode_when_the_sdk_lacks_native_structured_output(
    stack_for: StackFor,
) -> None:
    stack = stack_for(ok(), provider_kwargs={"native_structured_output": False})
    with serving(stack) as client:
        agent_id = stack.register(client, publish=False)
        revision = client.get(f"/api/v1/agents/{agent_id}/versions").json()["items"][0]["revision"]
        rejected = client.post(
            f"/api/v1/agents/{agent_id}/versions/1/publish", json={"expected_revision": revision}
        )
        assert rejected.status_code == 422
        assert {
            "loc": ["runtime_config", "structured_output"],
            "msg": "The provider cannot enforce strict structured output; use 'validated'.",
            "type": "unsupported",
        } in rejected.json()["error"]["details"]
        relaxed = stack.register(client, "relaxed", structured_output="validated")
        assert stack.run(client, relaxed).status_code == 200
    assert "outputConfig" not in stack.wire.requests[-1].body


def test_publication_reports_a_schema_node_that_cannot_be_typed(stack_for: StackFor) -> None:
    stack = stack_for(ok())
    open_schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "extra": {}},  # `extra` has no type
        "required": ["answer"],
    }
    with serving(stack) as client:
        agent_id = stack.register(client, output_schema=open_schema, publish=False)
        revision = client.get(f"/api/v1/agents/{agent_id}/versions").json()["items"][0]["revision"]
        rejected = client.post(
            f"/api/v1/agents/{agent_id}/versions/1/publish", json={"expected_revision": revision}
        )
    assert rejected.status_code == 422
    assert {
        "loc": ["runtime_config", "model", "output_schema", "properties", "extra"],
        "msg": "A type is required for provider-side enforcement.",
        "type": "untyped",
    } in rejected.json()["error"]["details"]
    assert stack.wire.requests == []


def test_the_secret_key_never_appears_in_responses_history_or_logs(
    stack_for: StackFor, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    stack = stack_for(error("AccessDeniedException", 403))
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, fallback=False), SENTINEL_QUESTION)
        record = stack.latest(client)
    blob = (
        response.text
        + json.dumps(record)
        + "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    )
    for secret in (DUMMY_KEY, PRIVATE, SENTINEL_QUESTION, "Answer the question."):
        assert secret not in blob
    assert response.json()["error"]["code"] == "LLM_PROVIDER_AUTH_FAILED"
