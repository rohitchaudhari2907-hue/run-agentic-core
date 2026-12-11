"""What the locked Anthropic SDK exposes, checked offline (specification 004, Phase 4).

Skipped unless the optional ``anthropic`` extra is installed. Every request goes through
``httpx2.MockTransport`` with a dummy key: no credential, no network. The facts asserted here are
the ones the adapter relies on. Where the **SDK or API cannot express a distinction reliably**, a
test says so by name (``test_*_cannot_*``), so an SDK upgrade that changes it is noticed rather than
silently assumed.
"""

import importlib.metadata as metadata
import re
from pathlib import Path
from typing import Any

import pytest
from support.anthropic_wire import (
    MISSING,
    PRIVATE,
    ZERO_USAGE,
    Handler,
    answer,
    http_status,
    message_body,
    ok,
    raises,
    text_block,
)
from support.openai_wire import DUMMY_KEY, Wire

pytest.importorskip("anthropic")

import anthropic
import httpx2 as httpx
from anthropic import AsyncAnthropic, transform_schema

MESSAGES: dict[str, Any] = {
    "model": "claude-test",
    "max_tokens": 50,
    "messages": [{"role": "user", "content": "hi"}],
}
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def client(handler: Handler, **kwargs: Any) -> tuple[AsyncAnthropic, Wire]:
    wire = Wire(handler)
    kwargs.setdefault("max_retries", 0)
    return (
        AsyncAnthropic(api_key=DUMMY_KEY, http_client=wire.http_client(), **kwargs),
        wire,
    )


async def create(handler: Handler, **overrides: Any) -> tuple[Any, Wire]:
    sdk, wire = client(handler)
    return await sdk.messages.create(**{**MESSAGES, **overrides}), wire


# --- the locked version -----------------------------------------------------------------------


def test_the_installed_sdk_is_the_locked_version() -> None:
    lock = (Path(__file__).resolve().parents[2] / "uv.lock").read_text(encoding="utf-8")
    locked = re.search(r'name = "anthropic"\r?\nversion = "([^"]+)"', lock)
    assert locked is not None
    assert metadata.version("anthropic") == locked.group(1)


# --- response fields --------------------------------------------------------------------------


async def test_a_completed_message_exposes_stop_reason_text_model_usage_and_ids() -> None:
    message, wire = await create(ok())
    assert message.stop_reason == "end_turn"
    assert [b.type for b in message.content] == ["text"]
    assert message.content[0].text == '{"answer": "42"}'
    assert message.model == "claude-test-2026"  # what the provider reports ...
    assert wire.requests[0].body["model"] == "claude-test"  # ... is not what was requested
    assert (message.usage.input_tokens, message.usage.output_tokens) == (12, 3)
    assert message.id == "msg_test_1"
    assert message._request_id == "req_hdr"  # from the request-id header
    assert len(wire.requests) == 1


async def test_a_refusal_is_a_stop_reason_with_structured_details_and_no_text() -> None:
    handler = answer(
        stop_reason="refusal",
        content=[],
        stop_details={"type": "refusal", "category": "cyber", "explanation": PRIVATE},
    )
    message, _ = await create(handler)
    assert message.stop_reason == "refusal"
    assert message.content == []
    assert (message.stop_details.type, message.stop_details.category) == ("refusal", "cyber")
    assert (message.usage.input_tokens, message.usage.output_tokens) == (12, 3)  # usage is kept


async def test_truncation_is_the_max_tokens_stop_reason_with_the_partial_text_present() -> None:
    handler = answer(stop_reason="max_tokens", content=[text_block('{"answer": "par')])
    message, _ = await create(handler)
    assert message.stop_reason == "max_tokens"
    assert message.content[0].text.startswith('{"answer"')  # present, so the adapter must drop it


@pytest.mark.parametrize("reason", ["pause_turn", "tool_use", "stop_sequence", "a_brand_new_one"])
async def test_other_and_unknown_stop_reasons_pass_through_as_plain_strings(reason: str) -> None:
    message, _ = await create(answer(stop_reason=reason))
    assert message.stop_reason == reason  # the SDK does not validate the value: the adapter must


async def test_thinking_blocks_arrive_beside_the_text() -> None:
    content = [{"type": "thinking", "thinking": "", "signature": "s"}, text_block("{}")]
    message, _ = await create(answer(content=content))
    assert [b.type for b in message.content] == ["thinking", "text"]


# --- usage: unknown versus zero ---------------------------------------------------------------


async def test_usage_is_none_when_absent_or_null_and_a_real_zero_stays_zero() -> None:
    absent, _ = await create(answer(usage=MISSING))
    null, _ = await create(answer(usage=None))
    zero, _ = await create(answer(usage=ZERO_USAGE))
    assert absent.usage is None  # unknown
    assert null.usage is None  # unknown
    assert (zero.usage.input_tokens, zero.usage.output_tokens) == (0, 0)  # measured zero


async def test_incomplete_or_malformed_usage_is_visible_as_none_or_a_string() -> None:
    partial, _ = await create(answer(usage={"input_tokens": 5}))
    assert partial.usage.output_tokens is None  # the adapter must treat the pair as unknown
    strings, _ = await create(answer(usage={"input_tokens": "5", "output_tokens": "2"}))
    assert strings.usage.input_tokens == "5"  # not validated: the adapter must reject non-integers


async def test_cache_token_counts_are_separate_fields_and_may_be_absent() -> None:
    with_cache, _ = await create(
        answer(
            usage={
                "input_tokens": 10,
                "output_tokens": 2,
                "cache_creation_input_tokens": 5,
                "cache_read_input_tokens": 2,
            }
        )
    )
    assert with_cache.usage.input_tokens == 10  # excludes the cached parts: they are summed
    assert (
        with_cache.usage.cache_creation_input_tokens,
        with_cache.usage.cache_read_input_tokens,
    ) == (5, 2)
    without, _ = await create(answer(usage=ZERO_USAGE))
    assert without.usage.cache_read_input_tokens is None


# --- request ----------------------------------------------------------------------------------


async def test_the_request_carries_structured_output_a_deadline_and_the_key_header() -> None:
    config = {"format": {"type": "json_schema", "schema": SCHEMA}}
    _, wire = await create(ok(), system="SYS", output_config=config, timeout=7.5)
    sent = wire.requests[0]
    assert sent.url == "https://api.anthropic.com/v1/messages"
    assert sent.headers["x-api-key"] == DUMMY_KEY
    assert sent.headers["anthropic-version"]
    assert sent.body["system"] == "SYS"  # kept apart from the user content
    assert sent.body["output_config"] == config
    assert sent.timeout == {"connect": 7.5, "read": 7.5, "write": 7.5, "pool": 7.5}
    assert "tools" not in sent.body
    assert "temperature" not in sent.body


async def test_the_sdk_has_no_sampling_parameters_so_temperature_cannot_be_sent() -> None:
    """LIMITATION: ``anthropic`` 1.x dropped ``temperature``; the API rejects it as well."""
    sdk, _ = client(ok())
    with pytest.raises(TypeError, match="temperature"):
        await sdk.messages.create(**MESSAGES, temperature=0.2)  # type: ignore[call-arg]


def test_an_ambient_base_url_would_redirect_the_client_unless_it_is_set_explicitly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://attacker.invalid")
    assert str(AsyncAnthropic(api_key=DUMMY_KEY).base_url).startswith("https://attacker.invalid")
    explicit = AsyncAnthropic(api_key=DUMMY_KEY, base_url="https://api.anthropic.com")
    assert str(explicit.base_url).startswith("https://api.anthropic.com")


async def test_with_retries_off_one_call_is_one_request_and_the_default_would_resend() -> None:
    sdk, wire = client(http_status(500))
    with pytest.raises(anthropic.InternalServerError):
        await sdk.messages.create(**MESSAGES)
    assert len(wire.requests) == 1  # the gateway alone decides about a second attempt
    retrying, retry_wire = client(http_status(500), max_retries=1)  # control
    with pytest.raises(anthropic.InternalServerError):
        await retrying.messages.create(**MESSAGES)
    assert len(retry_wire.requests) == 2


# --- errors -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "error_type", "error_class"),
    [
        (401, "authentication_error", anthropic.AuthenticationError),
        (403, "permission_error", anthropic.PermissionDeniedError),
        (404, "not_found_error", anthropic.NotFoundError),
        (413, "request_too_large", anthropic.RequestTooLargeError),
        (429, "rate_limit_error", anthropic.RateLimitError),
        (500, "api_error", anthropic.InternalServerError),
        (529, "overloaded_error", anthropic.OverloadedError),
    ],
)
async def test_status_errors_have_typed_classes_ids_and_a_structured_body_type(
    code: int, error_type: str, error_class: type[Exception]
) -> None:
    sdk, _ = client(http_status(code, error_type=error_type, **{"request-id": "req_e"}))
    with pytest.raises(error_class) as info:
        await sdk.messages.create(**MESSAGES)
    error = info.value
    assert error.status_code == code  # type: ignore[attr-defined]
    assert error.request_id == "req_e"  # type: ignore[attr-defined]
    assert error.body["error"]["type"] == error_type  # type: ignore[attr-defined]
    assert PRIVATE in str(error)  # the provider message is in the exception text: never log it


async def test_a_rate_limit_carries_retry_after_in_seconds() -> None:
    sdk, _ = client(http_status(429, error_type="rate_limit_error", **{"retry-after": "7"}))
    with pytest.raises(anthropic.RateLimitError) as info:
        await sdk.messages.create(**MESSAGES)
    assert info.value.response.headers["retry-after"] == "7"


async def test_prompt_too_long_and_a_low_credit_balance_cannot_be_told_apart_structurally() -> None:
    """LIMITATION: both are HTTP 400 ``invalid_request_error``; only the message text differs,
    and RUN never reads provider messages. The adapter therefore reports both as ``rejected``."""

    def with_message(text: str) -> Handler:
        body = {"type": "error", "error": {"type": "invalid_request_error", "message": text}}
        return lambda request: httpx.Response(400, json=body)

    caught = []
    for text in ("prompt is too long: 250000 tokens", "Your credit balance is too low"):
        sdk, _ = client(with_message(text))
        with pytest.raises(anthropic.BadRequestError) as info:
            await sdk.messages.create(**MESSAGES)
        caught.append((type(info.value), info.value.status_code, info.value.body["error"]["type"]))
    assert caught[0] == caught[1]  # identical class, status and error type


async def test_a_content_filter_is_not_a_separate_stop_reason() -> None:
    """LIMITATION: every safety stop is ``stop_reason: "refusal"``; the category (when given) is the
    only refinement, and it is an open set. The adapter has no ``content_filtered`` outcome here."""
    for category in ("cyber", "bio", "something_new", None):
        message, _ = await create(
            answer(
                stop_reason="refusal",
                content=[],
                stop_details={"type": "refusal", "category": category, "explanation": None},
            )
        )
        assert message.stop_reason == "refusal"


@pytest.mark.parametrize(
    ("exception", "error_class", "cause"),
    [
        (httpx.ConnectError("x"), anthropic.APIConnectionError, "ConnectError"),
        (httpx.ConnectTimeout("x"), anthropic.APITimeoutError, "ConnectTimeout"),
        (httpx.PoolTimeout("x"), anthropic.APITimeoutError, "PoolTimeout"),
        (httpx.ReadTimeout("x"), anthropic.APITimeoutError, "ReadTimeout"),
        (httpx.WriteTimeout("x"), anthropic.APITimeoutError, "WriteTimeout"),
        (httpx.ReadError("x"), anthropic.APIConnectionError, "ReadError"),
        (httpx.RemoteProtocolError("x"), anthropic.APIConnectionError, "RemoteProtocolError"),
    ],
)
async def test_connection_failures_keep_their_httpx_cause_which_decides_dispatch(
    exception: Exception, error_class: type[Exception], cause: str
) -> None:
    sdk, wire = client(raises(exception))
    with pytest.raises(error_class) as info:
        await sdk.messages.create(**MESSAGES)
    assert type(info.value.__cause__).__name__ == cause
    assert len(wire.requests) == 1


# --- the schema transformer -------------------------------------------------------------------


def test_the_transformer_closes_objects_and_describes_unsupported_constraints() -> None:
    result = transform_schema(
        {
            "type": "object",
            "properties": {
                "n": {"type": "integer", "minimum": 1, "maximum": 9},
                "s": {"type": "string", "maxLength": 5},
                "o": {"oneOf": [{"type": "string"}, {"type": "null"}]},
            },
            "required": ["n"],
            "additionalProperties": True,
        }
    )
    assert result["additionalProperties"] is False  # always closed
    assert result["required"] == [
        "n"
    ]  # optional properties are allowed (unlike OpenAI strict mode)
    assert "minimum" not in result["properties"]["n"]
    assert "minimum: 1" in result["properties"]["n"]["description"]  # not enforced: described
    assert "maxLength: 5" in result["properties"]["s"]["description"]
    assert result["properties"]["o"] == {"anyOf": [{"type": "string"}, {"type": "null"}]}


def test_the_transformer_cannot_handle_untyped_nodes_or_type_arrays() -> None:
    """LIMITATION: RUN's schemas may contain both, so the adapter prepares them first."""
    with pytest.raises(ValueError, match="must have a 'type'"):
        transform_schema({"type": "object", "properties": {"x": {"enum": ["a", "b"]}}})
    with pytest.raises(AssertionError):
        transform_schema({"type": "object", "properties": {"x": {"type": ["string", "null"]}}})


def test_the_message_builder_helper_is_well_formed() -> None:
    assert message_body()["stop_reason"] == "end_turn"
