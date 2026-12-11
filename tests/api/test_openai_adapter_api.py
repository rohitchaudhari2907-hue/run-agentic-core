"""Registered LLM agents through the REAL OpenAI adapter over a mocked transport (memory backend).

The execution API, gateway, adapter and the real ``openai`` client run; only the network is
replaced (dummy key, synthetic Responses API answers). Every case asserts how many HTTP requests
the adapter really made and whether the fallback route was ever contacted, then reads the same
execution back through the history API. Skipped when the optional ``openai`` extra is absent.
"""

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.openai_stack import Stack, settings
from support.openai_wire import (
    DUMMY_KEY,
    PRIVATE,
    ZERO_USAGE,
    Handler,
    Wire,
    answer,
    http_status,
    message,
    ok,
    raises,
)

pytest.importorskip("openai")

import httpx2 as httpx

from run_agentic.main import create_app

SENTINEL_QUESTION = "PRIVATE-QUESTION-6e2a"


def serving(stack: Stack) -> Any:
    app = create_app(stack.settings, llm_gateway=stack.gateway)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def stack_for() -> Any:
    def build(handler: Handler, **kwargs: Any) -> Stack:
        return Stack(Wire(handler), settings(), **kwargs)

    return build


def attempts(record: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [(a["number"], a["provider"], a["outcome"], a["dispatched"]) for a in record["attempts"]]


# --- completed answers ------------------------------------------------------------------------


def test_success_reports_requested_and_reported_model_usage_and_estimated_cost(
    stack_for: Any,
) -> None:
    stack: Stack = stack_for(ok())
    with serving(stack) as client:
        agent_id = stack.register(client)
        response = stack.run(client, agent_id, SENTINEL_QUESTION)
        record = stack.latest(client)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["output"] == {"answer": "42"}
    assert data["usage"] == {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}
    assert data["usage_status"] == "reported"
    assert data["model"] == {
        "provider": "openai",
        "name": "gpt-test",  # requested
        "response_model": "gpt-test-2026",  # reported by the provider
        "fallback_used": False,
    }
    # 12 x 0.40 + 3 x 1.60 = 9.6 micro-USD, rounded up to 10: an estimate, labelled with its table
    assert data["cost"] == {"estimated_usd": "0.000010", "price_table": "openai-prices"}
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)
    assert record["status"] == "completed"
    assert attempts(record) == [(1, "openai", "succeeded", True)]
    assert record["attempts"][0]["provider_request_id"] == "req_hdr"
    assert record["attempts"][0]["response_model"] == "gpt-test-2026"
    assert record["usage"] == data["usage"]
    assert SENTINEL_QUESTION not in json.dumps(record) + response.text  # the input is never echoed


def test_a_known_zero_usage_is_zero_and_a_free_call_costs_zero(stack_for: Any) -> None:
    stack: Stack = stack_for(ok(usage=ZERO_USAGE))
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert data["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    assert data["usage_status"] == "reported"
    assert data["cost"]["estimated_usd"] == "0.000000"  # known zero tokens: a known zero cost
    assert record["usage"] == data["usage"]


def test_absent_usage_stays_unknown_everywhere(stack_for: Any) -> None:
    stack: Stack = stack_for(ok(usage=None))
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
        (answer(output=[message(refusal=PRIVATE)]), 422, "LLM_REFUSED", "refused"),
        (
            answer(
                status="incomplete",
                output=[message('{"answer": "par')],
                incomplete={"reason": "max_output_tokens"},
            ),
            502,
            "LLM_OUTPUT_INCOMPLETE",
            "incomplete",
        ),
        (
            answer(status="incomplete", output=[], incomplete={"reason": "content_filter"}),
            422,
            "LLM_CONTENT_FILTERED",
            "content_filtered",
        ),
        (ok(PRIVATE), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # not JSON
        (ok('{"unexpected": 1}'), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # wrong shape
        (ok('{"answer": 42}'), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # wrong type
        (answer(output=[]), 500, "AGENT_OUTPUT_INVALID", "invalid_output"),  # no text at all
    ],
)
def test_refusal_truncation_filter_and_invalid_output_never_complete(
    stack_for: Any, handler: Handler, status: int, code: str, outcome: str
) -> None:
    stack: Stack = stack_for(handler)
    with serving(stack) as client:
        response = stack.run(client, stack.register(client))
        record = stack.latest(client)
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert PRIVATE not in response.text  # no refusal text, partial output or provider message
    assert record["status"] == "failed"
    assert record["error_code"] == code
    assert attempts(record) == [(1, "openai", outcome, True)]
    assert record["attempts"][0]["usage"] == {
        "input_tokens": 12,
        "output_tokens": 3,
        "total_tokens": 15,
    }
    assert record["usage"] == record["attempts"][0]["usage"]  # tokens that were spent stay known
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)  # no retry, no fallback
    assert PRIVATE not in json.dumps(record)


# --- transport failures -----------------------------------------------------------------------


def test_a_rate_limit_without_a_fallback_asks_the_caller_to_wait(stack_for: Any) -> None:
    stack: Stack = stack_for(
        http_status(429, error={"code": "rate_limit_exceeded"}, **{"retry-after": "7"})
    )
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, fallback=False))
        record = stack.latest(client)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "LLM_RATE_LIMITED"
    assert response.headers["retry-after"] == "7"
    assert len(stack.wire.requests) == 1  # a 7 s wait does not fit the deadline: not retried
    assert attempts(record) == [(1, "openai", "rate_limited", True)]
    assert record["attempts"][0]["usage"] is None  # a rejection reports no usage: unknown


def test_a_rate_limit_falls_back_once_and_the_history_shows_both_routes(stack_for: Any) -> None:
    stack: Stack = stack_for(http_status(429, error={"code": "rate_limit_exceeded"}))
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 1)
    assert data["model"]["provider"] == "fake"
    assert data["model"]["fallback_used"] is True
    assert attempts(record) == [(1, "openai", "rate_limited", True), (2, "fake", "succeeded", True)]
    assert record["usage_status"] == "partial"  # the rejected first call reported nothing


def test_the_ambiguous_timeout_after_dispatch_is_one_request_and_never_a_fallback(
    stack_for: Any,
) -> None:
    stack: Stack = stack_for(raises(httpx.ReadTimeout("no answer")), fallback_script=[])
    with serving(stack) as client:
        agent_id = stack.register(client)  # a fallback route IS published and enabled
        response = stack.run(client, agent_id)
        record = stack.latest(client)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "LLM_OUTCOME_UNKNOWN"
    assert len(stack.wire.requests) == 1  # exactly one transport request
    assert stack.fallback.calls == 0  # zero fallback calls: the first call may have been billed
    assert record["status"] == "failed"
    assert attempts(record) == [(1, "openai", "outcome_unknown", True)]  # one persisted attempt
    assert record["attempts"][0]["usage"] is None  # unknown, not zero
    assert record["usage"] is None
    assert record["usage_status"] == "unknown"
    assert record["cost"] is None


def test_a_connection_that_never_opened_is_retried_on_the_fallback_as_not_sent(
    stack_for: Any,
) -> None:
    stack: Stack = stack_for(raises(httpx.ConnectError("refused")))
    with serving(stack) as client:
        data = stack.run(client, stack.register(client)).json()
        record = stack.latest(client)
    assert data["status"] == "completed"
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 1)
    assert attempts(record) == [(1, "openai", "unavailable", False), (2, "fake", "succeeded", True)]


def test_the_deadline_expiring_during_the_call_is_one_unknown_timed_out_attempt(
    stack_for: Any,
) -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError  # pragma: no cover

    stack: Stack = stack_for(slow, fallback_script=[])
    with serving(stack) as client:
        agent_id = stack.register(client, version_timeout=1.5)
        response = stack.run(client, agent_id)
        record = stack.latest(client)
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "AGENT_TIMEOUT"
    assert len(stack.wire.requests) == 1
    assert stack.fallback.calls == 0
    assert record["status"] == "timed_out"
    assert attempts(record) == [(1, "openai", "timed_out", True)]
    assert record["attempts"][0]["usage"] is None


@pytest.mark.parametrize(
    ("handler", "status", "code"),
    [
        (http_status(401), 503, "LLM_PROVIDER_AUTH_FAILED"),
        (http_status(400, error={"code": "context_length_exceeded"}), 422, "LLM_INPUT_TOO_LARGE"),
        (http_status(404, error={"code": "model_not_found"}), 502, "LLM_REQUEST_REJECTED"),
    ],
)
def test_other_definitive_failures_neither_retry_nor_fall_back(
    stack_for: Any, handler: Handler, status: int, code: str
) -> None:
    stack: Stack = stack_for(handler, fallback_script=[])
    with serving(stack) as client:
        response = stack.run(client, stack.register(client))
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)
    assert PRIVATE not in response.text


# --- configuration and publication ------------------------------------------------------------


def test_without_a_key_nothing_is_sent_and_the_attempt_is_not_dispatched(stack_for: Any) -> None:
    stack: Stack = stack_for(ok(), api_key=None)
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, fallback=False))
        record = stack.latest(client)
        providers = client.get("/api/v1/runtimes").json()["items"]
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "LLM_PROVIDER_NOT_CONFIGURED"
    assert stack.wire.requests == []
    assert attempts(record) == [(1, "openai", "not_dispatched", False)]
    llm = next(item for item in providers if item["type"] == "llm")
    assert {"provider": "openai", "configured": False} in llm["details"]["enabled_providers"]
    assert DUMMY_KEY not in json.dumps(providers)  # discovery shows "configured", never the key


def test_publication_rejects_a_schema_that_strict_mode_cannot_enforce(stack_for: Any) -> None:
    stack: Stack = stack_for(ok())
    optional = {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "note": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    with serving(stack) as client:
        agent_id = stack.register(client, output_schema=optional, publish=False)
        listing = client.get(f"/api/v1/agents/{agent_id}/versions").json()["items"]
        rejected = client.post(
            f"/api/v1/agents/{agent_id}/versions/1/publish",
            json={"expected_revision": listing[0]["revision"]},
        )
        assert rejected.status_code == 422
        details = rejected.json()["error"]["details"]
        assert {
            "loc": ["runtime_config", "model", "output_schema"],
            "msg": "Strict mode requires every property to be required.",
            "type": "strict",
        } in details
        # the same schema is fine when RUN alone validates the output
        relaxed = stack.register(
            client, "relaxed", output_schema=optional, structured_output="validated"
        )
        assert stack.run(client, relaxed).status_code == 200
    assert "text" not in stack.wire.requests[-1].body  # no provider-side schema in that mode


def test_the_key_never_appears_in_responses_history_or_logs(
    stack_for: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    stack: Stack = stack_for(http_status(401))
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
