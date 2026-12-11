"""Registered LLM agents through the REAL Anthropic adapter, over a mocked transport (memory).

The execution API, gateway, adapter and the real ``anthropic`` client run; only the network is
replaced (dummy key, synthetic Messages API answers). Every case asserts how many HTTP requests the
adapter really made and whether the fallback route was ever contacted, then reads the same
execution back through the history API. Skipped when the optional ``anthropic`` extra is absent.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.anthropic_stack import anthropic_stack
from support.anthropic_wire import (
    DUMMY_KEY,
    MISSING,
    PRIVATE,
    ZERO_USAGE,
    Handler,
    answer,
    http_status,
    ok,
    raises,
    text_block,
)
from support.openai_stack import Stack

pytest.importorskip("anthropic")

import httpx2 as httpx

from run_agentic.main import create_app

SENTINEL_QUESTION = "PRIVATE-QUESTION-6e2a"
StackFor = Callable[..., Stack]


def serving(stack: Stack) -> Any:
    return TestClient(
        create_app(stack.settings, llm_gateway=stack.gateway), raise_server_exceptions=False
    )


@pytest.fixture
def stack_for() -> StackFor:
    return anthropic_stack


def attempts(record: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [(a["number"], a["provider"], a["outcome"], a["dispatched"]) for a in record["attempts"]]


# --- completed answers ------------------------------------------------------------------------


def test_success_reports_requested_and_reported_model_usage_and_estimated_cost(
    stack_for: StackFor,
) -> None:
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
        "provider": "anthropic",
        "name": "claude-test",  # requested
        "response_model": "claude-test-2026",  # reported by the provider
        "fallback_used": False,
    }
    # 12 x 0.40 + 3 x 1.60 = 9.6 micro-USD, rounded up to 10: an estimate, labelled with its table
    assert data["cost"] == {"estimated_usd": "0.000010", "price_table": "anthropic-prices"}
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)
    assert record["status"] == "completed"
    assert attempts(record) == [(1, "anthropic", "succeeded", True)]
    assert record["attempts"][0]["provider_request_id"] == "req_hdr"
    assert record["attempts"][0]["response_model"] == "claude-test-2026"
    assert record["usage"] == data["usage"]
    assert SENTINEL_QUESTION not in json.dumps(record) + response.text  # the input is never echoed


def test_a_known_zero_usage_is_zero_and_a_free_call_costs_zero(stack_for: StackFor) -> None:
    stack = stack_for(ok(usage=ZERO_USAGE))
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert data["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    assert data["usage_status"] == "reported"
    assert data["cost"]["estimated_usd"] == "0.000000"  # known zero tokens: a known zero cost
    assert record["usage"] == data["usage"]


@pytest.mark.parametrize("usage", [MISSING, None])
def test_absent_or_null_usage_stays_unknown_everywhere(stack_for: StackFor, usage: Any) -> None:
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


# --- answers that must never succeed ----------------------------------------------------------


@pytest.mark.parametrize(
    ("handler", "status", "code", "outcome"),
    [
        (
            answer(
                stop_reason="refusal",
                content=[],
                stop_details={"type": "refusal", "category": "cyber", "explanation": PRIVATE},
            ),
            422,
            "LLM_REFUSED",
            "refused",
        ),
        (
            answer(stop_reason="max_tokens", content=[text_block('{"answer": "par')]),
            502,
            "LLM_OUTPUT_INCOMPLETE",
            "incomplete",
        ),
        (answer(stop_reason="pause_turn"), 502, "LLM_OUTPUT_INCOMPLETE", "incomplete"),
        (answer(stop_reason="tool_use"), 502, "LLM_OUTPUT_INCOMPLETE", "incomplete"),
        (ok(PRIVATE), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # not JSON
        (ok('{"unexpected": 1}'), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # wrong shape
        (ok('{"answer": 42}'), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # wrong type
        (answer(content=[]), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # no text at all
    ],
)
def test_refusal_truncation_and_invalid_output_never_complete(
    stack_for: StackFor, handler: Handler, status: int, code: str, outcome: str
) -> None:
    stack = stack_for(handler)
    with serving(stack) as client:
        response = stack.run(client, stack.register(client))
        record = stack.latest(client)
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert (
        PRIVATE not in response.text
    )  # no refusal explanation, partial output or provider message
    assert record["status"] == "failed"
    assert record["error_code"] == code
    assert attempts(record) == [(1, "anthropic", outcome, True)]
    assert record["attempts"][0]["usage"] == {
        "input_tokens": 12,
        "output_tokens": 3,
        "total_tokens": 15,
    }
    assert record["usage"] == record["attempts"][0]["usage"]  # tokens that were spent stay known
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)  # no retry, no fallback
    assert PRIVATE not in json.dumps(record)


# --- transport failures -----------------------------------------------------------------------


def test_a_rate_limit_without_a_fallback_asks_the_caller_to_wait(stack_for: StackFor) -> None:
    stack = stack_for(http_status(429, error_type="rate_limit_error", **{"retry-after": "7"}))
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, fallback=False))
        record = stack.latest(client)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "LLM_RATE_LIMITED"
    assert response.headers["retry-after"] == "7"
    assert len(stack.wire.requests) == 1  # a 7 s wait does not fit the deadline: not retried
    assert attempts(record) == [(1, "anthropic", "rate_limited", True)]
    assert record["attempts"][0]["usage"] is None  # a rejection reports no usage: unknown


@pytest.mark.parametrize(
    "handler",
    [
        http_status(429, error_type="rate_limit_error"),
        http_status(529, error_type="overloaded_error"),
        http_status(500),
        http_status(402, error_type="billing_error"),
    ],
)
def test_a_provider_that_is_unusable_falls_back_once_and_the_history_shows_both_routes(
    stack_for: StackFor, handler: Handler
) -> None:
    stack = stack_for(handler)
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 1)
    assert data["model"]["provider"] == "fake"
    assert data["model"]["fallback_used"] is True
    assert [a[1] for a in attempts(record)] == ["anthropic", "fake"]
    assert attempts(record)[1][2:] == ("succeeded", True)
    assert record["usage_status"] == "partial"  # the rejected first call reported nothing


def test_the_ambiguous_timeout_after_dispatch_is_one_request_and_never_a_fallback(
    stack_for: StackFor,
) -> None:
    stack = stack_for(raises(httpx.ReadTimeout("no answer")), fallback_script=[])
    with serving(stack) as client:
        agent_id = stack.register(client)  # a fallback route IS published and enabled
        response = stack.run(client, agent_id)
        record = stack.latest(client)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "LLM_OUTCOME_UNKNOWN"
    assert len(stack.wire.requests) == 1  # exactly one transport request
    assert stack.fallback.calls == 0  # zero fallback calls: the first call may have been billed
    assert record["status"] == "failed"
    assert attempts(record) == [(1, "anthropic", "outcome_unknown", True)]  # one persisted attempt
    assert record["attempts"][0]["usage"] is None  # unknown, not zero
    assert record["usage"] is None
    assert record["usage_status"] == "unknown"
    assert record["cost"] is None


def test_a_connection_that_never_opened_is_retried_on_the_fallback_as_not_sent(
    stack_for: StackFor,
) -> None:
    stack = stack_for(raises(httpx.ConnectError("refused")))
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert data["status"] == "completed"
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 1)
    assert attempts(record) == [
        (1, "anthropic", "unavailable", False),
        (2, "fake", "succeeded", True),
    ]


def test_the_deadline_expiring_during_the_call_is_one_unknown_timed_out_attempt(
    stack_for: StackFor,
) -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError  # pragma: no cover

    stack = stack_for(slow, fallback_script=[])
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, version_timeout=1.5))
        record = stack.latest(client)
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "AGENT_TIMEOUT"
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)
    assert record["status"] == "timed_out"
    assert attempts(record) == [(1, "anthropic", "timed_out", True)]
    assert record["attempts"][0]["usage"] is None


@pytest.mark.parametrize(
    ("handler", "status", "code"),
    [
        (http_status(401, error_type="authentication_error"), 503, "LLM_PROVIDER_AUTH_FAILED"),
        (http_status(413, error_type="request_too_large"), 422, "LLM_INPUT_TOO_LARGE"),
        (http_status(400, error_type="invalid_request_error"), 502, "LLM_REQUEST_REJECTED"),
        (http_status(404, error_type="not_found_error"), 502, "LLM_REQUEST_REJECTED"),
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


# --- configuration and publication ------------------------------------------------------------


def test_without_a_key_nothing_is_sent_and_the_attempt_is_not_dispatched(
    stack_for: StackFor,
) -> None:
    stack = stack_for(ok(), api_key=None)
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, fallback=False))
        record = stack.latest(client)
        providers = client.get("/api/v1/runtimes").json()["items"]
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "LLM_PROVIDER_NOT_CONFIGURED"
    assert stack.wire.requests == []
    assert attempts(record) == [(1, "anthropic", "not_dispatched", False)]
    llm = next(item for item in providers if item["type"] == "llm")
    assert {"provider": "anthropic", "configured": False} in llm["details"]["enabled_providers"]
    assert DUMMY_KEY not in json.dumps(providers)  # discovery shows "configured", never the key


def test_publication_refuses_a_temperature_because_the_api_has_no_sampling_parameters(
    stack_for: StackFor,
) -> None:
    stack = stack_for(ok())
    with serving(stack) as client:
        agent_id = stack.register(client, publish=False, generation={"temperature": 0.2})
        revision = client.get(f"/api/v1/agents/{agent_id}/versions").json()["items"][0]["revision"]
        rejected = client.post(
            f"/api/v1/agents/{agent_id}/versions/1/publish", json={"expected_revision": revision}
        )
    assert rejected.status_code == 422
    assert {
        "loc": ["runtime_config", "generation", "temperature"],
        "msg": "The provider does not support temperature.",
        "type": "unsupported",
    } in rejected.json()["error"]["details"]
    assert stack.wire.requests == []


def test_publication_reports_a_schema_node_that_cannot_be_typed_but_validated_mode_runs_it(
    stack_for: StackFor,
) -> None:
    stack = stack_for(ok('{"answer": "42", "extra": 1}'))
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
        # without provider-side enforcement RUN's own validation decides, and it accepts this
        relaxed = stack.register(
            client, "relaxed", output_schema=open_schema, structured_output="validated"
        )
        assert stack.run(client, relaxed).status_code == 200
    assert "output_config" not in stack.wire.requests[-1].body


def test_optional_properties_are_fine_for_this_provider(stack_for: StackFor) -> None:
    stack = stack_for(ok())
    optional = {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "note": {"type": "string"}},
        "required": ["answer"],
    }
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, output_schema=optional))
    assert response.status_code == 200, response.text  # unlike OpenAI strict mode
    schema = stack.wire.requests[0].body["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["answer"]


def test_the_key_never_appears_in_responses_history_or_logs(
    stack_for: StackFor, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    stack = stack_for(http_status(401, error_type="authentication_error"))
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
