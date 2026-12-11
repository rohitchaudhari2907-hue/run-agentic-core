"""The direct OpenAI Responses API adapter, driven offline through a mocked HTTP transport.

The real ``openai`` client and the real adapter run; only the network is replaced by
``httpx2.MockTransport`` (dummy key, synthetic answers). Skipped when the optional ``openai`` extra
is not installed (the base install and the fake-provider suite never need it).
"""

import asyncio
import logging
from typing import Any

import pytest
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
    response_body,
)

pytest.importorskip("openai")

import httpx2 as httpx

from run_agentic.domain.json_types import freeze_json_object
from run_agentic.domain.llm import (
    AttemptOutcome as O,
)
from run_agentic.domain.llm import (
    FinishReason,
    LlmProviderError,
    LlmRequest,
    ModelRef,
    UsageReport,
)
from run_agentic.infrastructure.llm.openai_responses import (
    OPENAI_BASE_URL,
    OpenAiResponsesProvider,
    check_strict_schema,
)

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}
SYSTEM_TEXT = "Classify the ticket. PRIVATE-INSTRUCTIONS-5b7e"


def request(**overrides: Any) -> LlmRequest:
    values: dict[str, Any] = {
        "model": ModelRef("openai", "gpt-test"),
        "instructions": SYSTEM_TEXT,
        "input": freeze_json_object({"question": "six times seven? PRIVATE-INPUT-9c1d"}),
        "output_schema": freeze_json_object(SCHEMA),
        "strict_output": True,
        "max_output_tokens": 50,
        "temperature": None,
        "timeout_seconds": 7.5,
    }
    values.update(overrides)
    return LlmRequest(**values)


async def call(handler: Handler, **overrides: Any) -> tuple[Any, Wire]:
    wire = Wire(handler)
    provider = wire.provider()
    try:
        return await provider.invoke(request(**overrides)), wire
    finally:
        await provider.aclose()


async def failure(handler: Handler, **overrides: Any) -> tuple[LlmProviderError, Wire]:
    wire = Wire(handler)
    provider = wire.provider()
    try:
        with pytest.raises(LlmProviderError) as info:
            await provider.invoke(request(**overrides))
    finally:
        await provider.aclose()
    return info.value, wire


# --- the request ------------------------------------------------------------------------------


async def test_one_call_is_one_request_with_the_privacy_and_limit_settings() -> None:
    _, wire = await call(ok(), temperature=0.2)
    (sent,) = wire.requests
    assert sent.url == f"{OPENAI_BASE_URL}/responses"
    assert sent.headers["authorization"] == f"Bearer {DUMMY_KEY}"
    body = sent.body
    assert body["model"] == "gpt-test"
    assert body["store"] is False  # the provider keeps nothing for later retrieval
    assert body["max_output_tokens"] == 50
    assert body["temperature"] == 0.2
    assert "tools" not in body or body["tools"] in (None, [])  # M4 has no tools
    assert body["instructions"] == SYSTEM_TEXT  # kept apart from the user content
    (user,) = body["input"]
    assert user["role"] == "user"
    assert "PRIVATE-INPUT-9c1d" in user["content"]
    assert "PRIVATE-INSTRUCTIONS" not in user["content"]  # the input is data, not instructions
    assert body["text"]["format"] == {
        "type": "json_schema",
        "name": "final_output",
        "schema": SCHEMA,
        "strict": True,
    }


async def test_the_validated_mode_sends_no_schema_and_no_temperature_when_unset() -> None:
    _, wire = await call(ok(), strict_output=False)
    body = wire.requests[0].body
    assert "text" not in body  # RUN validates; the provider is not asked to enforce a schema
    assert "temperature" not in body


async def test_the_remaining_deadline_becomes_the_request_timeout() -> None:
    _, wire = await call(ok(), timeout_seconds=3.25)
    assert wire.requests[0].timeout == {"connect": 3.25, "read": 3.25, "write": 3.25, "pool": 3.25}


async def test_the_base_url_ignores_an_ambient_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://attacker.invalid/v1")  # would capture the key
    _, wire = await call(ok())
    assert wire.requests[0].url.startswith("https://api.openai.com/v1/")


# --- the response -----------------------------------------------------------------------------


async def test_a_completed_answer_keeps_requested_and_reported_model_apart() -> None:
    result, _ = await call(ok())
    assert result.finish is FinishReason.COMPLETE
    assert result.text == '{"answer": "42"}'
    assert result.usage == UsageReport(12, 3)
    assert result.response_model == "gpt-test-2026"  # what the provider reported ...
    assert request().model.model == "gpt-test"  # ... is not what was requested
    assert result.provider_request_id == "req_hdr"


async def test_a_known_zero_usage_stays_zero() -> None:
    result, _ = await call(ok(usage=ZERO_USAGE))
    assert result.usage == UsageReport(0, 0)
    assert result.usage.known


async def test_absent_usage_stays_unknown_not_zero() -> None:
    result, _ = await call(ok(usage=None))
    assert not result.usage.known
    assert result.usage == UsageReport()
    assert result.finish is FinishReason.COMPLETE


async def test_the_response_id_is_the_request_id_when_no_header_is_sent() -> None:
    result, _ = await call(ok(headers={}))
    assert result.provider_request_id == "resp_test_1"


async def test_a_refusal_is_a_refusal_without_its_text_and_keeps_usage() -> None:
    handler = answer(output=[message(refusal=PRIVATE)])
    result, _ = await call(handler)
    assert result.finish is FinishReason.REFUSED
    assert result.text is None
    assert result.usage == UsageReport(12, 3)
    assert PRIVATE not in repr(result)


@pytest.mark.parametrize(
    ("reason", "finish"),
    [
        ("max_output_tokens", FinishReason.INCOMPLETE),
        ("content_filter", FinishReason.CONTENT_FILTERED),
        ("something_new", FinishReason.INCOMPLETE),
        (None, FinishReason.INCOMPLETE),
    ],
)
async def test_incomplete_output_is_never_returned_as_text(
    reason: str | None, finish: FinishReason
) -> None:
    handler = answer(
        status="incomplete",
        output=[message(f'{{"answer": "{PRIVATE}')],
        incomplete={"reason": reason} if reason else None,
    )
    result, _ = await call(handler)
    assert result.finish is finish
    assert result.text is None  # a truncated answer is not data
    assert result.usage == UsageReport(12, 3)
    assert PRIVATE not in repr(result)


async def test_an_answer_without_any_text_is_empty_so_the_gateway_calls_it_invalid() -> None:
    for output in (
        [],
        [{"type": "function_call", "id": "f", "call_id": "c", "name": "n", "arguments": "{}"}],
    ):
        result, _ = await call(answer(output=output))
        assert result.finish is FinishReason.COMPLETE
        assert result.text == ""


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("server_error", O.UNAVAILABLE),
        ("vector_store_timeout", O.UNAVAILABLE),
        ("rate_limit_exceeded", O.RATE_LIMITED),
        ("invalid_prompt", O.REJECTED),
        (None, O.REJECTED),
    ],
)
async def test_a_failed_response_is_classified_by_its_error_code_only(
    code: str | None, kind: O
) -> None:
    error = {"code": code, "message": PRIVATE} if code else {"message": PRIVATE}
    raised, wire = await failure(answer(status="failed", error=error))
    assert raised.kind is kind
    assert raised.dispatched
    assert raised.usage == UsageReport(12, 3)  # the provider reported it: it is kept
    assert len(wire.requests) == 1
    assert PRIVATE not in str(raised) + repr(raised)


@pytest.mark.parametrize("status", ["queued", "in_progress", "cancelled"])
async def test_a_response_that_is_not_finished_is_an_unknown_outcome(status: str) -> None:
    raised, _ = await failure(answer(status=status))
    assert (raised.kind, raised.dispatched) == (O.OUTCOME_UNKNOWN, True)


# --- transport failures -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "headers", "error", "kind", "retry_after"),
    [
        (401, {}, {}, O.AUTH_FAILED, None),
        (403, {}, {}, O.AUTH_FAILED, None),
        (429, {"retry-after": "7"}, {"code": "rate_limit_exceeded"}, O.RATE_LIMITED, 7.0),
        (
            429,
            {"retry-after": "7", "retry-after-ms": "250"},
            {"code": "rate_limit_exceeded"},
            O.RATE_LIMITED,
            0.25,
        ),
        (429, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, {}, O.RATE_LIMITED, None),
        (429, {"retry-after": "-3"}, {}, O.RATE_LIMITED, None),
        (429, {"retry-after": "999999"}, {}, O.RATE_LIMITED, None),
        (429, {"retry-after": "7"}, {"code": "insufficient_quota"}, O.QUOTA_EXHAUSTED, None),
        (429, {}, {"type": "insufficient_quota"}, O.QUOTA_EXHAUSTED, None),
        (500, {}, {}, O.UNAVAILABLE, None),
        (503, {}, {}, O.UNAVAILABLE, None),
        (529, {}, {}, O.UNAVAILABLE, None),
        (400, {}, {"code": "context_length_exceeded"}, O.INPUT_TOO_LARGE, None),
        (400, {}, {"code": "invalid_json_schema"}, O.REJECTED, None),
        (404, {}, {"code": "model_not_found"}, O.REJECTED, None),
        (409, {}, {}, O.REJECTED, None),
        (422, {}, {}, O.REJECTED, None),
    ],
)
async def test_http_errors_are_classified_without_using_the_provider_message(
    code: int, headers: dict[str, str], error: dict[str, str], kind: O, retry_after: float | None
) -> None:
    raised, wire = await failure(
        http_status(code, error=error, **{"x-request-id": "req_e", **headers})
    )
    assert (raised.kind, raised.dispatched, raised.status_code) == (kind, True, code)
    assert raised.retry_after_seconds == retry_after
    assert raised.provider_request_id == "req_e"
    assert len(wire.requests) == 1  # no hidden retry: the gateway alone decides
    assert str(raised) == f"LLM provider call failed: {kind.value}."
    assert PRIVATE not in str(raised) + repr(raised) + repr(raised.args)
    assert raised.__cause__ is None
    assert raised.__suppress_context__  # the SDK exception (and its body) stays out of tracebacks


@pytest.mark.parametrize(
    ("exception", "dispatched", "kind"),
    [
        (httpx.ConnectError("x"), False, O.UNAVAILABLE),  # the request never left
        (httpx.ConnectTimeout("x"), False, O.UNAVAILABLE),
        (httpx.PoolTimeout("x"), False, O.UNAVAILABLE),
        (httpx.ReadTimeout("x"), True, O.OUTCOME_UNKNOWN),  # sent; no answer: it may be billed
        (httpx.WriteTimeout("x"), True, O.OUTCOME_UNKNOWN),
        (httpx.ReadError("x"), True, O.OUTCOME_UNKNOWN),
        (httpx.RemoteProtocolError("x"), True, O.OUTCOME_UNKNOWN),
    ],
)
async def test_connection_failures_distinguish_not_sent_from_possibly_sent(
    exception: Exception, dispatched: bool, kind: O
) -> None:
    raised, wire = await failure(raises(exception))
    assert (raised.kind, raised.dispatched) == (kind, dispatched)
    assert len(wire.requests) == 1
    assert not raised.usage.known  # nothing was reported: unknown, never zero


async def test_cancellation_propagates_after_exactly_one_request() -> None:
    started = asyncio.Event()

    async def never(_: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError  # pragma: no cover

    wire = Wire(never)
    provider = wire.provider()
    task = asyncio.create_task(provider.invoke(request()))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(wire.requests) == 1
    await provider.aclose()


# --- configuration and secrets ----------------------------------------------------------------


async def test_without_a_key_the_provider_is_not_configured_and_sends_nothing() -> None:
    wire = Wire(ok())
    provider = OpenAiResponsesProvider(None, http_client=wire.http_client())
    assert not provider.is_configured()
    assert provider.secret_values() == ()
    with pytest.raises(LlmProviderError) as info:
        await provider.invoke(request())
    assert (info.value.kind, info.value.dispatched) == (O.AUTH_FAILED, False)
    assert wire.requests == []


def test_a_configured_provider_never_shows_its_key() -> None:
    provider = Wire(ok()).provider()
    assert provider.is_configured()
    assert provider.secret_values() == (DUMMY_KEY,)  # for log masking only
    assert DUMMY_KEY not in repr(provider) + str(provider)


async def test_nothing_private_reaches_the_logs_even_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    for handler in (
        ok(f'{{"answer": "{PRIVATE}"}}'),
        answer(output=[message(refusal=PRIVATE)]),
        answer(
            status="incomplete",
            output=[message(PRIVATE)],
            incomplete={"reason": "max_output_tokens"},
        ),
        http_status(429, error={"code": "rate_limit_exceeded"}),
        http_status(401),
        raises(httpx.ReadTimeout("x")),
    ):
        wire = Wire(handler)
        provider = wire.provider()
        try:
            await provider.invoke(request())
        except LlmProviderError:
            pass
        finally:
            await provider.aclose()
    for name in ("openai", "httpx2"):
        assert logging.getLogger(name).level == logging.WARNING  # request bodies stay unlogged
    text = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    for secret in (PRIVATE, "PRIVATE-INPUT-9c1d", "PRIVATE-INSTRUCTIONS-5b7e", DUMMY_KEY):
        assert secret not in text


# --- strict schema capability -----------------------------------------------------------------


def issues(schema: dict[str, Any]) -> set[tuple[tuple[str | int, ...], str]]:
    return {(i.loc, i.type) for i in check_strict_schema(schema)}


def test_a_closed_object_with_every_property_required_is_acceptable() -> None:
    nested = {
        "type": "object",
        "properties": {
            "a": {"type": "string"},
            "b": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"c": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
                    "required": ["c"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["a", "b"],
        "additionalProperties": False,
    }
    assert issues(nested) == set()
    assert (
        OpenAiResponsesProvider(None).check_output_schema(freeze_json_object(nested), strict=True)
        == ()
    )


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string"}, {(("output_schema",), "root")}),
        (
            {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
            {(("output_schema",), "strict")},  # additionalProperties is not false
        ),
        (
            {"type": "object", "properties": {"a": {}, "b": {}}, "required": ["a"],
             "additionalProperties": False},
            {(("output_schema",), "strict")},  # b is optional
        ),
        (
            {"type": "object", "properties": {"a": {"type": "object", "properties": {"x": {}},
             "required": ["x"]}}, "required": ["a"], "additionalProperties": False},
            {(("output_schema", "properties", "a"), "strict")},
        ),
        (
            {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": {"type": "string"},
            },
            {(("output_schema",), "strict")},
        ),
        (
            {"type": "object", "properties": {"a": {"oneOf": [{"type": "string"}]}},
             "required": ["a"], "additionalProperties": False},
            {(("output_schema", "properties", "a", "oneOf"), "unsupported")},
        ),
        (
            {"type": "object", "properties": {}, "required": [], "additionalProperties": False,
             "minProperties": 1},
            {(("output_schema", "minProperties"), "unsupported")},
        ),
    ],
)  # fmt: skip
def test_schemas_that_strict_mode_cannot_enforce_are_reported_by_location(
    schema: dict[str, Any], expected: set[tuple[tuple[str | int, ...], str]]
) -> None:
    assert issues(schema) == expected


def test_validated_mode_has_no_provider_side_schema_requirement() -> None:
    provider = OpenAiResponsesProvider(None)
    assert provider.check_output_schema(freeze_json_object({"type": "string"}), strict=False) == ()
    assert provider.check_output_schema(freeze_json_object({"type": "string"}), strict=True)


def test_the_published_capabilities() -> None:
    capabilities = OpenAiResponsesProvider.capabilities
    assert capabilities.strict_output
    assert capabilities.temperature
    assert capabilities.max_output_tokens >= 4096
    assert response_body()["id"]  # the synthetic body helper itself is well formed
