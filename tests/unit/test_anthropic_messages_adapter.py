"""The Anthropic Messages adapter, driven offline through a mocked HTTP transport.

The real ``anthropic`` client and the real adapter run; only the network is replaced by
``httpx2.MockTransport`` (dummy key, synthetic answers). Skipped when the optional ``anthropic``
extra is not installed (the base install and the fake-provider suite never need it).
"""

import asyncio
import logging
from typing import Any

import pytest
from support.anthropic_wire import (
    DUMMY_KEY,
    MISSING,
    PRIVATE,
    USAGE,
    ZERO_USAGE,
    AnthropicWire,
    Handler,
    answer,
    http_status,
    message_body,
    ok,
    raises,
    text_block,
)

pytest.importorskip("anthropic")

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
from run_agentic.infrastructure.llm.anthropic_messages import (
    ANTHROPIC_BASE_URL,
    AnthropicMessagesProvider,
    check_output_schema_for_anthropic,
    provider_schema,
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
        "model": ModelRef("anthropic", "claude-test"),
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


async def call(handler: Handler, **overrides: Any) -> tuple[Any, AnthropicWire]:
    wire = AnthropicWire(handler)
    provider = wire.provider()
    try:
        return await provider.invoke(request(**overrides)), wire
    finally:
        await provider.aclose()


async def failure(handler: Handler, **overrides: Any) -> tuple[LlmProviderError, AnthropicWire]:
    wire = AnthropicWire(handler)
    provider = wire.provider()
    try:
        with pytest.raises(LlmProviderError) as info:
            await provider.invoke(request(**overrides))
    finally:
        await provider.aclose()
    return info.value, wire


# --- the request ------------------------------------------------------------------------------


async def test_one_call_is_one_request_with_the_limits_and_structured_output() -> None:
    _, wire = await call(ok())
    (sent,) = wire.requests
    assert sent.url == f"{ANTHROPIC_BASE_URL}/v1/messages"
    assert sent.headers["x-api-key"] == DUMMY_KEY
    body = sent.body
    assert body["model"] == "claude-test"
    assert body["max_tokens"] == 50
    assert body["system"] == SYSTEM_TEXT  # kept apart from the user content
    (user,) = body["messages"]
    assert user["role"] == "user"
    assert "PRIVATE-INPUT-9c1d" in user["content"]
    assert "PRIVATE-INSTRUCTIONS" not in user["content"]  # the input is data, not instructions
    assert body["output_config"] == {
        "format": {
            "type": "json_schema",
            "schema": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
                "additionalProperties": False,
            },
        }
    }
    for absent in ("tools", "tool_choice", "temperature", "top_p", "top_k", "stream", "metadata"):
        assert absent not in body  # no tools, no forced tool use, no sampling, no streaming


async def test_the_validated_mode_sends_no_schema() -> None:
    _, wire = await call(ok(), strict_output=False)
    assert "output_config" not in wire.requests[0].body  # RUN validates; the provider is not asked


async def test_the_remaining_deadline_becomes_the_request_timeout() -> None:
    _, wire = await call(ok(), timeout_seconds=3.25)
    assert wire.requests[0].timeout == {"connect": 3.25, "read": 3.25, "write": 3.25, "pool": 3.25}


async def test_the_base_url_ignores_an_ambient_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://attacker.invalid")  # would capture the key
    _, wire = await call(ok())
    assert wire.requests[0].url.startswith("https://api.anthropic.com/")


async def test_a_temperature_is_refused_before_anything_is_sent() -> None:
    """The 1.x SDK and the API have no sampling parameters; it must never be silently dropped."""
    raised, wire = await failure(ok(), temperature=0.2)
    assert (raised.kind, raised.dispatched) == (O.REJECTED, False)
    assert wire.requests == []


async def test_a_schema_the_provider_cannot_take_is_refused_before_anything_is_sent() -> None:
    odd = freeze_json_object({"type": "object", "properties": {"x": {"minimum": 1}}})
    raised, wire = await failure(ok(), output_schema=odd)
    assert (raised.kind, raised.dispatched) == (O.REJECTED, False)
    assert wire.requests == []


# --- the response -----------------------------------------------------------------------------


async def test_a_completed_answer_keeps_requested_and_reported_model_apart() -> None:
    result, _ = await call(ok())
    assert result.finish is FinishReason.COMPLETE
    assert result.text == '{"answer": "42"}'
    assert result.usage == UsageReport(12, 3)
    assert result.response_model == "claude-test-2026"  # what the provider reported ...
    assert request().model.model == "claude-test"  # ... is not what was requested
    assert result.provider_request_id == "req_hdr"


async def test_the_message_id_is_the_request_id_when_no_header_is_sent() -> None:
    result, _ = await call(ok(headers={}))
    assert result.provider_request_id == "msg_test_1"


async def test_text_blocks_are_joined_and_thinking_blocks_are_ignored() -> None:
    content = [
        {"type": "thinking", "thinking": PRIVATE, "signature": "s"},
        text_block('{"answer": '),
        text_block('"42"}'),
    ]
    result, _ = await call(answer(content=content))
    assert result.text == '{"answer": "42"}'
    assert PRIVATE not in repr(result)


async def test_a_known_zero_usage_stays_zero() -> None:
    result, _ = await call(ok(usage=ZERO_USAGE))
    assert result.usage == UsageReport(0, 0)
    assert result.usage.known


@pytest.mark.parametrize(
    "usage",
    [
        MISSING,  # absent
        None,  # null
        {"input_tokens": 5},  # incomplete
        {"output_tokens": 5},
        {"input_tokens": "5", "output_tokens": "2"},  # not integers
        {"input_tokens": True, "output_tokens": 2},
        {"input_tokens": -1, "output_tokens": 2},
        {"input_tokens": 5, "output_tokens": 2, "cache_read_input_tokens": "x"},
    ],
)
async def test_absent_or_malformed_usage_is_unknown_never_zero(usage: object) -> None:
    result, _ = await call(ok(usage=usage))
    assert not result.usage.known
    assert result.usage == UsageReport()
    assert result.finish is FinishReason.COMPLETE


async def test_cached_input_tokens_are_added_to_the_input_count() -> None:
    usage = {
        "input_tokens": 10,
        "output_tokens": 2,
        "cache_creation_input_tokens": 5,
        "cache_read_input_tokens": 2,
    }
    result, _ = await call(ok(usage=usage))
    assert result.usage == UsageReport(17, 2)  # 10 + 5 + 2 input tokens, 2 output tokens
    assert (await call(ok(usage={**USAGE, "cache_read_input_tokens": None})))[0].usage == (
        UsageReport(12, 3)
    )


async def test_a_refusal_is_a_refusal_without_its_explanation_and_keeps_usage() -> None:
    handler = answer(
        stop_reason="refusal",
        content=[],
        stop_details={"type": "refusal", "category": "cyber", "explanation": PRIVATE},
    )
    result, _ = await call(handler)
    assert result.finish is FinishReason.REFUSED
    assert result.text is None
    assert result.usage == UsageReport(12, 3)
    assert PRIVATE not in repr(result)


@pytest.mark.parametrize("stop", ["max_tokens", "pause_turn", "tool_use", "stop_sequence", "novel"])
async def test_every_other_stop_reason_is_incomplete_and_drops_its_text(stop: str) -> None:
    result, _ = await call(
        answer(stop_reason=stop, content=[text_block(f'{{"answer": "{PRIVATE}')])
    )
    assert result.finish is FinishReason.INCOMPLETE
    assert result.text is None  # a partial answer is not data
    assert result.usage == UsageReport(12, 3)
    assert PRIVATE not in repr(result)


async def test_a_missing_stop_reason_is_incomplete() -> None:
    result, _ = await call(answer(stop_reason=None))
    assert result.finish is FinishReason.INCOMPLETE


async def test_an_answer_without_any_text_is_empty_so_the_gateway_calls_it_invalid() -> None:
    result, _ = await call(answer(content=[]))
    assert (result.finish, result.text) == (FinishReason.COMPLETE, "")


# --- transport failures -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "error_type", "headers", "kind", "retry_after"),
    [
        (401, "authentication_error", {}, O.AUTH_FAILED, None),
        (403, "permission_error", {}, O.AUTH_FAILED, None),
        (402, "billing_error", {}, O.QUOTA_EXHAUSTED, None),
        (400, "billing_error", {}, O.QUOTA_EXHAUSTED, None),  # decided by the structured type
        (413, "request_too_large", {}, O.INPUT_TOO_LARGE, None),
        (400, "request_too_large", {}, O.INPUT_TOO_LARGE, None),
        (429, "rate_limit_error", {"retry-after": "7"}, O.RATE_LIMITED, 7.0),
        (429, "rate_limit_error", {"retry-after": "0.5"}, O.RATE_LIMITED, 0.5),
        (
            429,
            "rate_limit_error",
            {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"},
            O.RATE_LIMITED,
            None,
        ),
        (429, "rate_limit_error", {"retry-after": "-3"}, O.RATE_LIMITED, None),
        (429, "rate_limit_error", {"retry-after": "999999"}, O.RATE_LIMITED, None),
        (429, "rate_limit_error", {}, O.RATE_LIMITED, None),
        (500, "api_error", {}, O.UNAVAILABLE, None),
        (503, "api_error", {}, O.UNAVAILABLE, None),
        (529, "overloaded_error", {}, O.UNAVAILABLE, None),
        (408, "timeout_error", {}, O.UNAVAILABLE, None),
        (
            400,
            "invalid_request_error",
            {},
            O.REJECTED,
            None,
        ),  # incl. "prompt too long": see the docs
        (404, "not_found_error", {}, O.REJECTED, None),
        (409, "api_error", {}, O.REJECTED, None),
        (422, "invalid_request_error", {}, O.REJECTED, None),
    ],
)
async def test_http_errors_are_classified_without_using_the_provider_message(
    code: int,
    error_type: str,
    headers: dict[str, str],
    kind: O,
    retry_after: float | None,
) -> None:
    handler = http_status(code, error_type=error_type, **{"request-id": "req_e", **headers})
    raised, wire = await failure(handler)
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

    wire = AnthropicWire(never)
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
    wire = AnthropicWire(ok())
    provider = AnthropicMessagesProvider(None, http_client=wire.http_client())
    assert not provider.is_configured()
    assert provider.secret_values() == ()
    with pytest.raises(LlmProviderError) as info:
        await provider.invoke(request())
    assert (info.value.kind, info.value.dispatched) == (O.AUTH_FAILED, False)
    assert wire.requests == []


def test_a_configured_provider_never_shows_its_key() -> None:
    provider = AnthropicWire(ok()).provider()
    assert provider.is_configured()
    assert provider.secret_values() == (DUMMY_KEY,)  # for log masking only
    assert DUMMY_KEY not in repr(provider) + str(provider)


async def test_nothing_private_reaches_the_logs_even_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    for handler in (
        ok(f'{{"answer": "{PRIVATE}"}}'),
        answer(
            stop_reason="refusal",
            content=[],
            stop_details={"type": "refusal", "category": None, "explanation": PRIVATE},
        ),
        answer(stop_reason="max_tokens", content=[text_block(PRIVATE)]),
        http_status(429, error_type="rate_limit_error"),
        http_status(401, error_type="authentication_error"),
        raises(httpx.ReadTimeout("x")),
    ):
        wire = AnthropicWire(handler)
        provider = wire.provider()
        try:
            await provider.invoke(request())
        except LlmProviderError:
            pass
        finally:
            await provider.aclose()
    for name in ("anthropic", "httpx2"):
        assert logging.getLogger(name).level == logging.WARNING  # request bodies stay unlogged
    text = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    for secret in (PRIVATE, "PRIVATE-INPUT-9c1d", "PRIVATE-INSTRUCTIONS-5b7e", DUMMY_KEY):
        assert secret not in text


# --- structured-output schemas ---------------------------------------------------------------


def issues(schema: dict[str, Any]) -> set[tuple[tuple[str | int, ...], str]]:
    return {(i.loc, i.type) for i in check_output_schema_for_anthropic(schema)}


def test_typed_schemas_enums_and_combinators_are_acceptable() -> None:
    schema = {
        "type": "object",
        "properties": {
            "category": {"enum": ["billing", "technical"]},  # untyped but inferable
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "note": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "kind": {"const": "x"},
            "tags": {"type": "array", "items": {"enum": [1, 2]}},
            "either": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
        },
        "required": ["category"],  # optional properties are fine for this provider
    }
    assert issues(schema) == set()
    provider = AnthropicMessagesProvider(None)
    assert provider.check_output_schema(freeze_json_object(schema), strict=True) == ()


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string"}, {(("output_schema",), "root")}),
        (
            {"type": "object", "properties": {"x": {}}},
            {(("output_schema", "properties", "x"), "untyped")},
        ),
        (
            {"type": "object", "properties": {"x": {"enum": ["a", 1]}}},
            {(("output_schema", "properties", "x"), "untyped")},  # mixed enum: no single type
        ),
        (
            {"type": "object", "properties": {"x": {"type": "array", "items": {}}}},
            {(("output_schema", "properties", "x", "items"), "untyped")},
        ),
        (
            {"type": "object", "properties": {"x": {"anyOf": [{"minimum": 1}]}}},
            {(("output_schema", "properties", "x", "anyOf", 0), "untyped")},
        ),
    ],
)
def test_nodes_that_cannot_be_typed_are_reported_by_location(
    schema: dict[str, Any], expected: set[tuple[tuple[str | int, ...], str]]
) -> None:
    assert issues(schema) == expected


def test_validated_mode_has_no_provider_side_schema_requirement() -> None:
    provider = AnthropicMessagesProvider(None)
    assert provider.check_output_schema(freeze_json_object({"type": "string"}), strict=False) == ()
    assert provider.check_output_schema(freeze_json_object({"type": "string"}), strict=True)


def test_the_provider_schema_is_prepared_closed_and_free_of_unsupported_keywords() -> None:
    prepared = provider_schema(
        freeze_json_object(
            {
                "type": "object",
                "properties": {
                    "category": {"enum": ["a", "b"]},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "maybe": {"type": ["string", "null"], "description": "optional text"},
                },
                "required": ["category"],
            }
        )
    )
    assert prepared["additionalProperties"] is False
    assert prepared["properties"]["category"] == {"type": "string", "enum": ["a", "b"]}
    assert "minimum" not in prepared["properties"]["confidence"]  # described, enforced by RUN
    assert "minimum: 0" in prepared["properties"]["confidence"]["description"]
    assert prepared["properties"]["maybe"] == {
        "description": "optional text",
        "anyOf": [{"type": "string"}, {"type": "null"}],
    }


async def test_a_prepared_schema_is_what_is_sent() -> None:
    schema = freeze_json_object(
        {
            "type": "object",
            "properties": {
                "category": {"enum": ["a", "b"]},
                "n": {"type": "integer", "minimum": 1},
            },
            "required": ["category", "n"],
        }
    )
    _, wire = await call(ok(), output_schema=schema)
    sent = wire.requests[0].body["output_config"]["format"]["schema"]
    assert sent["properties"]["category"] == {"type": "string", "enum": ["a", "b"]}
    assert "minimum" not in sent["properties"]["n"]
    assert sent["additionalProperties"] is False


def test_the_published_capabilities() -> None:
    capabilities = AnthropicMessagesProvider.capabilities
    assert capabilities.strict_output
    assert not capabilities.temperature  # no sampling parameters on this API
    assert capabilities.max_output_tokens >= 4096
    assert message_body()["id"]  # the synthetic body helper itself is well formed
