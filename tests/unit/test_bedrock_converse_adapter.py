"""The Bedrock Converse adapter on the real aiobotocore client, fully offline.

``offline_aws`` guarantees that no AWS endpoint, credential endpoint or instance metadata service is
contacted (any attempt is recorded and fails the test); credentials are placeholders; the HTTP send
is replaced through ``before-send`` so parameter validation, signing, the retry loop and response
parsing are the SDK's own. Skipped when the optional ``bedrock`` extra is not installed.
"""

import asyncio
import json
import logging
import threading
from typing import Any

import pytest
from support.bedrock_wire import (
    DUMMY_AWS,
    DUMMY_KEY,
    MISSING,
    PRIVATE,
    REQUEST_ID,
    USAGE,
    BedrockWire,
    Handler,
    answer,
    error,
    offline_network_guard,  # noqa: F401 - registers the `offline_aws` fixture
    ok,
    raises,
)

pytest.importorskip("aiobotocore")

from botocore import exceptions as boto

from run_agentic.application.llm_gateway import LlmGateway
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
from run_agentic.infrastructure.llm import bedrock_converse
from run_agentic.infrastructure.llm.bedrock_converse import (
    BedrockConverseProvider,
    check_output_schema_for_bedrock,
    native_structured_output_supported,
    provider_schema_text,
)

pytestmark = pytest.mark.usefixtures("offline_aws")

MODEL = "test.model-v1:0"
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}
SYSTEM_TEXT = "Classify the ticket. PRIVATE-INSTRUCTIONS-5b7e"
HTTP_DATE = "Wed, 21 Oct 2026 07:28:00 GMT"


def request(**overrides: Any) -> LlmRequest:
    values: dict[str, Any] = {
        "model": ModelRef("bedrock", MODEL),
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


async def call(handler: Handler, **overrides: Any) -> tuple[Any, BedrockWire]:
    wire = BedrockWire(handler)
    provider = wire.provider()
    try:
        return await provider.invoke(request(**overrides)), wire
    finally:
        await provider.aclose()


async def failure(handler: Handler, **overrides: Any) -> tuple[LlmProviderError, BedrockWire]:
    wire = BedrockWire(handler)
    provider = wire.provider()
    try:
        with pytest.raises(LlmProviderError) as info:
            await provider.invoke(request(**overrides))
    finally:
        await provider.aclose()
    return info.value, wire


# --- the request ------------------------------------------------------------------------------


async def test_one_call_is_one_signed_request_with_the_limits_and_structured_output() -> None:
    _, wire = await call(ok(), temperature=0.2)
    (sent,) = wire.requests
    assert (
        sent.url
        == f"https://bedrock-runtime.us-east-1.amazonaws.com/model/{MODEL.replace(':', '%3A')}"
        "/converse"
    )
    assert sent.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIA")
    body = sent.body
    assert body["system"] == [{"text": SYSTEM_TEXT}]  # kept apart from the user content
    (user,) = body["messages"]
    assert user["role"] == "user"
    assert "PRIVATE-INPUT-9c1d" in user["content"][0]["text"]
    assert "PRIVATE-INSTRUCTIONS" not in user["content"][0]["text"]  # the input is data
    assert body["inferenceConfig"] == {"maxTokens": 50, "temperature": 0.2}
    jsonschema = body["outputConfig"]["textFormat"]["structure"]["jsonSchema"]
    assert body["outputConfig"]["textFormat"]["type"] == "json_schema"
    assert jsonschema["name"] == "final_output"
    assert json.loads(jsonschema["schema"]) == {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    for absent in ("toolConfig", "guardrailConfig", "additionalModelRequestFields"):
        assert absent not in body  # no tools, no forced tool use, no extras


async def test_the_validated_mode_sends_no_schema_and_no_temperature_when_unset() -> None:
    _, wire = await call(ok(), strict_output=False)
    body = wire.requests[0].body
    assert "outputConfig" not in body  # RUN validates; the provider is not asked
    assert body["inferenceConfig"] == {"maxTokens": 50}


async def test_the_sdk_is_configured_for_exactly_one_attempt() -> None:
    wire = BedrockWire(ok())
    provider = wire.provider()
    client = await provider.client()
    assert client.meta.config.retries == {"total_max_attempts": 1, "mode": "standard"}
    await provider.aclose()


@pytest.mark.parametrize(
    "handler",
    [
        error("InternalServerException", 500),
        error("ServiceUnavailableException", 503),
        error("ThrottlingException", 429),
        error("ModelNotReadyException", 429),
        error("ValidationException", 400),
    ],
)
async def test_one_gateway_attempt_causes_at_most_one_sdk_transport_request(
    handler: Handler,
) -> None:
    """The SDK would retry most of these; with one-attempt configuration it never does."""
    _, wire = await failure(handler)
    assert len(wire.requests) == 1


async def test_the_endpoint_ignores_an_ambient_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "https://attacker.invalid")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://attacker.invalid")
    _, wire = await call(ok())
    assert "attacker.invalid" not in wire.requests[0].url
    assert wire.requests[0].url.startswith("https://bedrock-runtime.us-east-1.amazonaws.com/")


async def test_parameter_validation_fails_before_anything_is_sent() -> None:
    raised, wire = await failure(ok(), max_output_tokens=0)
    assert (raised.kind, raised.dispatched) == (O.REJECTED, False)
    assert wire.requests == []


async def test_a_schema_the_provider_cannot_take_is_refused_before_anything_is_sent() -> None:
    odd = freeze_json_object({"type": "object", "properties": {"x": {"minimum": 1}}})
    raised, wire = await failure(ok(), output_schema=odd)
    assert (raised.kind, raised.dispatched) == (O.REJECTED, False)
    assert wire.requests == []


# --- the response -----------------------------------------------------------------------------


async def test_a_completed_answer_reports_no_model_identity_and_the_request_id() -> None:
    result, _ = await call(ok())
    assert result.finish is FinishReason.COMPLETE
    assert result.text == '{"answer": "42"}'
    assert result.usage == UsageReport(12, 3)
    assert result.response_model is None  # Converse cannot say which model answered
    assert result.provider_request_id == REQUEST_ID
    assert request().model.model == MODEL  # only the requested model identity exists


async def test_text_blocks_are_joined_and_other_blocks_are_ignored() -> None:
    content = [
        {"reasoningContent": {"reasoningText": {"text": PRIVATE}}},
        {"text": '{"answer": '},
        {"toolUse": {"toolUseId": "t", "name": "n", "input": {}}},
        {"text": '"42"}'},
    ]
    result, _ = await call(answer(content=content))
    assert result.text == '{"answer": "42"}'
    assert PRIVATE not in repr(result)


async def test_a_known_zero_usage_stays_zero() -> None:
    result, _ = await call(ok(usage={"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}))
    assert result.usage == UsageReport(0, 0)
    assert result.usage.known


@pytest.mark.parametrize(
    "usage",
    [MISSING, None, {}, {"inputTokens": 5}, {"outputTokens": 5}],
)
async def test_absent_or_incomplete_usage_is_unknown_never_zero(usage: object) -> None:
    response = answer(usage=usage)
    result, _ = await call(response)
    assert not result.usage.known
    assert result.usage == UsageReport()
    assert result.finish is FinishReason.COMPLETE


@pytest.mark.parametrize("usage", ["oops", []])
async def test_a_response_the_sdk_cannot_parse_is_an_unknown_outcome(usage: object) -> None:
    """It arrived, so the call was processed; the failure is classified, not leaked."""
    raised, wire = await failure(answer(usage=usage))
    assert (raised.kind, raised.dispatched) == (O.OUTCOME_UNKNOWN, True)
    assert len(wire.requests) == 1
    assert not raised.usage.known


def test_non_integer_and_negative_counts_are_unknown() -> None:
    from run_agentic.infrastructure.llm.bedrock_converse import usage_of

    for usage in (
        {"inputTokens": "5", "outputTokens": 2},
        {"inputTokens": True, "outputTokens": 2},
        {"inputTokens": -1, "outputTokens": 2},
        {"inputTokens": 5, "outputTokens": 2, "cacheReadInputTokens": "x"},
        {"outputTokens": 2, "cacheReadInputTokens": 1},
    ):
        assert usage_of({"usage": usage}) == UsageReport()


async def test_cached_input_tokens_are_added_to_the_input_count() -> None:
    usage = {**USAGE, "inputTokens": 10, "cacheReadInputTokens": 2, "cacheWriteInputTokens": 5}
    result, _ = await call(ok(usage=usage))
    assert result.usage == UsageReport(17, 3)  # 10 + 2 + 5 input tokens, 3 output tokens


@pytest.mark.parametrize(
    ("stop", "finish"),
    [
        ("content_filtered", FinishReason.CONTENT_FILTERED),
        ("guardrail_intervened", FinishReason.CONTENT_FILTERED),
        ("max_tokens", FinishReason.INCOMPLETE),
        ("model_context_window_exceeded", FinishReason.INCOMPLETE),
        ("malformed_model_output", FinishReason.INCOMPLETE),
        ("malformed_tool_use", FinishReason.INCOMPLETE),
        ("tool_use", FinishReason.INCOMPLETE),
        ("stop_sequence", FinishReason.INCOMPLETE),
        ("a_brand_new_reason", FinishReason.INCOMPLETE),
        (None, FinishReason.INCOMPLETE),
    ],
)
async def test_a_stop_reason_other_than_end_turn_is_never_a_result(
    stop: str | None, finish: FinishReason
) -> None:
    result, _ = await call(answer(stop=stop, content=[{"text": f'{{"answer": "{PRIVATE}'}]))
    assert result.finish is finish
    assert result.text is None  # a partial or filtered answer is not data
    assert result.usage == UsageReport(12, 3)  # the tokens were spent and stay known
    assert PRIVATE not in repr(result)


async def test_an_answer_without_any_text_is_empty_so_the_gateway_calls_it_invalid() -> None:
    result, _ = await call(answer(content=[]))
    assert (result.finish, result.text) == (FinishReason.COMPLETE, "")


# --- failures ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "status", "headers", "kind", "retry_after"),
    [
        ("AccessDeniedException", 403, {}, O.AUTH_FAILED, None),
        ("UnrecognizedClientException", 403, {}, O.AUTH_FAILED, None),
        ("ExpiredTokenException", 400, {}, O.AUTH_FAILED, None),
        ("InvalidSignatureException", 403, {}, O.AUTH_FAILED, None),
        ("SomethingElse", 401, {}, O.AUTH_FAILED, None),
        ("ServiceQuotaExceededException", 400, {}, O.QUOTA_EXHAUSTED, None),
        ("ThrottlingException", 429, {"retry-after": "7"}, O.RATE_LIMITED, 7.0),
        ("ThrottlingException", 429, {"retry-after": HTTP_DATE}, O.RATE_LIMITED, None),
        ("ThrottlingException", 429, {"retry-after": "-3"}, O.RATE_LIMITED, None),
        ("ThrottlingException", 429, {"retry-after": "999999"}, O.RATE_LIMITED, None),
        ("ThrottlingException", 429, {}, O.RATE_LIMITED, None),
        ("TooManyRequestsException", 429, {}, O.RATE_LIMITED, None),
        ("ModelNotReadyException", 429, {}, O.UNAVAILABLE, None),  # HTTP 429, but not a rate limit
        ("InternalServerException", 500, {}, O.UNAVAILABLE, None),
        ("ServiceUnavailableException", 503, {}, O.UNAVAILABLE, None),
        ("Whatever", 502, {}, O.UNAVAILABLE, None),
        ("ModelTimeoutException", 408, {}, O.OUTCOME_UNKNOWN, None),  # the model ran too long
        ("Whatever", 413, {}, O.INPUT_TOO_LARGE, None),
        ("ValidationException", 400, {}, O.REJECTED, None),  # incl. "input too long": see the docs
        ("ResourceNotFoundException", 404, {}, O.REJECTED, None),
        ("ModelErrorException", 424, {}, O.REJECTED, None),
    ],
)  # fmt: skip
async def test_http_errors_are_classified_without_using_the_provider_message(
    code: str, status: int, headers: dict[str, str], kind: O, retry_after: float | None
) -> None:
    raised, wire = await failure(error(code, status, **headers))
    assert (raised.kind, raised.dispatched, raised.status_code) == (kind, True, status)
    assert raised.retry_after_seconds == retry_after
    assert raised.provider_request_id == REQUEST_ID
    assert len(wire.requests) == 1  # no hidden retry: the gateway alone decides
    assert str(raised) == f"LLM provider call failed: {kind.value}."
    assert PRIVATE not in str(raised) + repr(raised) + repr(raised.args)
    assert raised.__cause__ is None
    assert raised.__suppress_context__  # the SDK exception (and its body) stays out of tracebacks


@pytest.mark.parametrize(
    ("exception", "dispatched", "kind"),
    [
        # known to have failed before the request left
        (boto.EndpointConnectionError(endpoint_url="x"), False, O.UNAVAILABLE),
        (boto.ConnectTimeoutError(endpoint_url="x"), False, O.UNAVAILABLE),
        (boto.ProxyConnectionError(proxy_url="x"), False, O.UNAVAILABLE),
        (boto.SSLError(endpoint_url="x", error="handshake"), False, O.UNAVAILABLE),
        (boto.CredentialRetrievalError(provider="p", error_msg="m"), False, O.AUTH_FAILED),
        (boto.PartialCredentialsError(provider="p", cred_var="v"), False, O.AUTH_FAILED),
        (boto.NoRegionError(), False, O.REJECTED),
        # after sending began, or at an unknown point
        (boto.ReadTimeoutError(endpoint_url="x"), True, O.OUTCOME_UNKNOWN),
        (boto.ConnectionClosedError(endpoint_url="x"), True, O.OUTCOME_UNKNOWN),
        (boto.ResponseStreamingError(error="cut"), True, O.OUTCOME_UNKNOWN),
        (boto.BotoCoreError(), True, O.OUTCOME_UNKNOWN),
    ],
)
async def test_sdk_failures_distinguish_not_sent_from_possibly_sent(
    exception: Exception, dispatched: bool, kind: O
) -> None:
    raised, wire = await failure(raises(exception))
    assert (raised.kind, raised.dispatched) == (kind, dispatched)
    assert len(wire.requests) == 1  # one transport attempt, never a retry
    assert not raised.usage.known  # nothing was reported: unknown, never zero


async def test_without_credentials_nothing_is_sent_and_it_is_an_authentication_failure() -> None:
    wire = BedrockWire(ok())
    wire.credentials = {}  # no keys; the offline environment has no profile, role or metadata
    provider = wire.provider()
    with pytest.raises(LlmProviderError) as info:
        await provider.invoke(request())
    await provider.aclose()
    assert (info.value.kind, info.value.dispatched) == (O.AUTH_FAILED, False)
    assert wire.requests == []


async def test_a_real_refused_connection_is_not_dispatched_and_is_one_connect_attempt(
    offline_aws: dict[str, list[Any]],
) -> None:
    """No hook: the SDK really tries to connect, to a closed *loopback* port (never AWS)."""
    provider = BedrockConverseProvider(
        "us-east-1", credentials=DUMMY_AWS, endpoint_url="http://127.0.0.1:1"
    )
    with pytest.raises(LlmProviderError) as info:
        await provider.invoke(request())
    await provider.aclose()
    assert (info.value.kind, info.value.dispatched) == (O.UNAVAILABLE, False)
    assert len(offline_aws["loopback_connects"]) == 1  # one transport attempt, no SDK retry


# --- cancellation and timeouts: what happens to the SDK's work --------------------------------


class Hang:
    """A send that never completes; records whether the SDK cancelled it."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.cancelled = False

    async def __call__(self, request_: Any) -> Any:
        self.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_cancelling_the_caller_cancels_the_inflight_request_and_leaves_nothing_behind() -> (
    None
):
    hang = Hang()
    wire = BedrockWire(hang)
    provider = wire.provider()
    threads_before = threading.active_count()
    task = asyncio.create_task(provider.invoke(request()))
    await asyncio.wait_for(hang.entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert hang.cancelled  # the SDK's in-flight work was cancelled with the caller
    assert len(wire.requests) == 1  # and exactly one request had been attempted
    assert threading.active_count() == threads_before  # aiobotocore uses no worker thread

    wire.handler = ok()  # the provider (and its connection pool) is still usable afterwards
    assert (await provider.invoke(request())).finish is FinishReason.COMPLETE
    await provider.aclose()  # and closes cleanly


async def test_a_timeout_in_the_caller_behaves_like_cancellation() -> None:
    hang = Hang()
    wire = BedrockWire(hang)
    provider = wire.provider()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.3):  # what the gateway does with the remaining deadline
            await provider.invoke(request())
    assert hang.cancelled
    assert len(wire.requests) == 1
    wire.handler = ok()
    assert (await provider.invoke(request())).finish is FinishReason.COMPLETE
    await provider.aclose()


async def test_closing_the_provider_twice_and_before_use_is_harmless() -> None:
    provider = BedrockWire(ok()).provider()
    await provider.aclose()  # never used
    await provider.invoke(request())
    await provider.aclose()
    await provider.aclose()


# --- configuration and secrets ----------------------------------------------------------------


def test_without_a_region_the_provider_is_not_configured() -> None:
    assert not BedrockWire(ok()).provider(None).is_configured()
    assert BedrockWire(ok()).provider().is_configured()  # credentials are resolved lazily


async def test_without_a_region_nothing_is_sent() -> None:
    wire = BedrockWire(ok())
    provider = wire.provider(None)
    with pytest.raises(LlmProviderError) as info:
        await provider.invoke(request())
    assert (info.value.kind, info.value.dispatched) == (O.AUTH_FAILED, False)
    assert wire.requests == []


def test_secret_values_cover_explicit_keys_and_the_ambient_aws_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = BedrockWire(ok()).provider()
    assert provider.secret_values() == (DUMMY_KEY,)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret-1")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "ambient-token-2")
    assert set(provider.secret_values()) == {DUMMY_KEY, "ambient-secret-1", "ambient-token-2"}
    assert DUMMY_KEY not in repr(provider) + str(provider)


async def test_nothing_private_reaches_the_logs_even_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    handlers = (
        ok(f'{{"answer": "{PRIVATE}"}}'),
        answer(stop="content_filtered", content=[{"text": PRIVATE}]),
        error("ThrottlingException", 429),
        error("AccessDeniedException", 403),
        raises(boto.ReadTimeoutError(endpoint_url="x")),
    )
    for handler in handlers:
        wire = BedrockWire(handler)
        provider = wire.provider()
        try:
            await provider.invoke(request())
        except LlmProviderError:
            pass
        finally:
            await provider.aclose()
    for name in ("botocore", "aiobotocore"):
        assert logging.getLogger(name).level == logging.WARNING  # bodies stay unlogged
    text = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    for secret in (PRIVATE, "PRIVATE-INPUT-9c1d", "PRIVATE-INSTRUCTIONS-5b7e", DUMMY_KEY):
        assert secret not in text


# --- the capability gate and the schemas ------------------------------------------------------


def test_the_locked_sdk_supports_native_structured_output_so_strict_mode_is_declared() -> None:
    assert native_structured_output_supported() is True
    assert BedrockWire(ok()).provider().capabilities.strict_output is True


def test_an_sdk_without_the_feature_makes_the_provider_refuse_strict_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Old:
        def get_service_model(self, _: str) -> Any:
            raise LookupError

    monkeypatch.setattr(bedrock_converse, "get_botocore_session", lambda: Old())
    assert native_structured_output_supported() is False  # an unreadable model is "unsupported"


def test_publication_refuses_strict_mode_when_the_gate_is_closed() -> None:
    from support.llm import agent_config, policy

    provider = BedrockConverseProvider("us-east-1", native_structured_output=False)
    assert provider.capabilities.strict_output is False
    pol = policy(
        enabled_providers=frozenset({"bedrock"}),
        allowed_models=frozenset({"bedrock:*"}),
        known_providers=("bedrock",),
    )
    gateway = LlmGateway({"bedrock": provider}, pol)
    config = agent_config(pol, model={"provider": "bedrock", "name": MODEL})
    issues = {(i.loc, i.type) for i in gateway.publish_issues(config, freeze_json_object(SCHEMA))}
    assert (("structured_output",), "unsupported") in issues  # "use 'validated'"
    relaxed = agent_config(
        pol, model={"provider": "bedrock", "name": MODEL}, structured_output="validated"
    )
    assert gateway.publish_issues(relaxed, freeze_json_object(SCHEMA)) == []


def test_typed_schemas_are_acceptable_and_untyped_nodes_are_located() -> None:
    schema = {
        "type": "object",
        "properties": {"category": {"enum": ["a", "b"]}, "n": {"type": "integer", "minimum": 1}},
    }
    assert check_output_schema_for_bedrock(schema) == ()
    bad = {"type": "object", "properties": {"x": {}}}
    assert {(i.loc, i.type) for i in check_output_schema_for_bedrock(bad)} == {
        (("output_schema", "properties", "x"), "untyped")
    }
    provider = BedrockWire(ok()).provider()
    assert provider.check_output_schema(freeze_json_object(bad), strict=True)
    assert provider.check_output_schema(freeze_json_object(bad), strict=False) == ()


def test_the_provider_schema_is_closed_json_text_with_unsupported_keywords_described() -> None:
    text = provider_schema_text(
        freeze_json_object(
            {
                "type": "object",
                "properties": {
                    "category": {"enum": ["a", "b"]},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "maybe": {"type": ["string", "null"]},
                },
                "required": ["category"],
            }
        )
    )
    schema = json.loads(text)
    assert schema["additionalProperties"] is False
    assert schema["properties"]["category"] == {"type": "string", "enum": ["a", "b"]}
    assert "minimum" not in schema["properties"]["confidence"]  # described, enforced by RUN
    assert "minimum: 0" in schema["properties"]["confidence"]["description"]
    assert schema["properties"]["maybe"] == {"anyOf": [{"type": "string"}, {"type": "null"}]}
    assert " " not in text.split('"description"')[0]  # compact separators


def test_the_published_capabilities() -> None:
    capabilities = BedrockWire(ok()).provider().capabilities
    assert capabilities.temperature  # Converse takes inferenceConfig.temperature (per model)
    assert capabilities.max_output_tokens >= 4096
