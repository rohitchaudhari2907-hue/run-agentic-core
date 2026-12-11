"""Amazon Bedrock adapter on the **Converse API**, called with ``aiobotocore`` (async, cancellable).

It implements the same :class:`~run_agentic.application.ports.LlmProviderClient` port and obeys the
same contract as the OpenAI and Anthropic adapters; this module imports only ``aiobotocore`` and
``botocore`` and is loaded lazily, only when the operator enables the provider.

Contract with the gateway
-------------------------
* ``invoke`` performs **at most one** transport request. SDK retries are disabled
  (``retries = {"total_max_attempts": 1}``): the gateway owns every retry and fallback.
* **The deadline.** botocore has no per-call timeout, so the remaining execution deadline is not
  passed to the SDK; the gateway enforces it by cancelling the awaiting coroutine. ``aiobotocore``
  is non-blocking (``aiohttp``, no worker thread), so cancellation really abandons the request and
  leaves nothing running. The client-level connect/read timeouts only bound a call that the
  deadline would not. This is **local** cancellation: this process stops waiting and closes its
  connection. Whether Bedrock then stopped, finished the inference or bills for it cannot be
  established offline, so such an attempt is recorded ``outcome_unknown`` (usage and cost ``null``),
  never retried and never replaced by a fallback.
* **Endpoint and region** are fixed: an explicit region, and ambient ``AWS_ENDPOINT_URL*``
  variables are ignored, so the environment cannot redirect requests (and the signature) elsewhere.
* **Credentials** come from the AWS default chain (environment, profile, role) and are resolved
  lazily at the first request: checking them in advance would need network I/O. No credential
  means ``NoCredentialsError`` before anything is sent, which is reported as an authentication
  failure with ``dispatched = False``. ``is_configured`` therefore means "a region is set".
* **Classification** uses structured fields only (``stopReason``, the error ``Code`` and HTTP
  status, exception classes). Provider messages, model output and request bodies are never read into
  an error, a log line or history; every error carries fixed text.
* **Dispatch certainty.** Failures raised before the request leaves (no credentials, parameter
  validation, connect error or timeout, TLS handshake failure, proxy error) are
  ``dispatched=False``;
  a read timeout, a closed connection or a ``ModelTimeoutException`` after sending began is
  ``outcome_unknown`` and is never retried by the gateway.

What Converse exposes, and what it cannot (``tests/unit/test_bedrock_converse_adapter.py``)
------------------------------------------------------------------------------------------
* The response has **no model identity** (no field names the model that answered): the reported
  model is always unknown, only the requested ``modelId`` is recorded.
* There is **no refusal stop reason**. Guardrail and content-filter stops are
  ``content_filtered``; a model that declines in prose is an ordinary ``end_turn`` and is caught
  only by RUN's output validation.
* "Input too long" and "model does not support this feature" are both ``ValidationException``
  (HTTP 400) whose only distinguishing signal is the message, which RUN never reads: ``rejected``.
* Structured output uses Converse's native ``outputConfig.textFormat`` (JSON schema); whether a
  *given model* supports it, and which schema subset it enforces, needs live evidence. RUN
  validates the answer either way. The plan's forced tool use is not used (see specification 004).
"""

import asyncio
import json
import logging
import os
from collections.abc import Callable, Mapping
from typing import Any, Final

from aiobotocore.config import AioConfig
from aiobotocore.session import get_session
from botocore import exceptions as boto
from botocore.session import get_session as get_botocore_session

from run_agentic.domain.errors import ErrorIssue
from run_agentic.domain.json_types import JsonObject, thaw_json
from run_agentic.domain.llm import (
    AttemptOutcome,
    FinishReason,
    LlmProviderError,
    LlmRequest,
    LlmResponse,
    ProviderCapabilities,
    UsageReport,
    safe_request_id,
)
from run_agentic.infrastructure.llm.schema_prep import (
    check_typed_nodes,
    close_and_describe,
    prepare,
)

SERVICE: Final = "bedrock-runtime"
MAX_RETRY_AFTER_SECONDS: Final = 3600.0
_QUIET_LOGGERS: Final = ("botocore", "aiobotocore", "aiohttp")
_SECRET_ENV: Final = ("AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")

_AUTH_CODES: Final = frozenset(
    {
        "AccessDeniedException",
        "UnrecognizedClientException",
        "ExpiredTokenException",
        "InvalidSignatureException",
        "IncompleteSignature",
        "MissingAuthenticationToken",
        "InvalidClientTokenId",
        "SignatureDoesNotMatch",
    }
)
_THROTTLE_CODES: Final = frozenset({"ThrottlingException", "TooManyRequestsException"})
_UNAVAILABLE_CODES: Final = frozenset(
    {"InternalServerException", "ServiceUnavailableException", "ModelNotReadyException"}
)
_NOT_SENT_CREDENTIALS: Final = (
    boto.NoCredentialsError,
    boto.PartialCredentialsError,
    boto.CredentialRetrievalError,
    boto.TokenRetrievalError,
)
_NOT_SENT_LOCAL: Final = (
    boto.ParamValidationError,
    boto.NoRegionError,
    boto.InvalidRegionError,
    boto.UnknownEndpointError,
)
_NOT_SENT_NETWORK: Final = (
    boto.EndpointConnectionError,
    boto.ConnectTimeoutError,
    boto.ProxyConnectionError,
    boto.SSLError,
)


def native_structured_output_supported() -> bool:
    """Whether the installed SDK's service model has Converse ``outputConfig.textFormat``.

    This is the capability gate for strict structured output: an SDK that predates the feature
    makes the provider declare ``strict_output = False``, so publication demands ``validated``.
    """
    try:
        # botocore's own (synchronous) loader: it only reads the packaged service model
        model = get_botocore_session().get_service_model(SERVICE)
        shape = model.operation_model("Converse").input_shape
        config = shape.members.get("outputConfig")
        return config is not None and "textFormat" in config.members
    except Exception:  # an unreadable model is "not supported", never a crash at import
        return False


def check_output_schema_for_bedrock(schema: Mapping[str, Any]) -> tuple[ErrorIssue, ...]:
    return check_typed_nodes(schema)


def provider_schema_text(schema: JsonObject) -> str:
    """The schema as Converse takes it: JSON text, closed objects, keywords folded into text."""
    return json.dumps(close_and_describe(prepare(thaw_json(schema))), separators=(",", ":"))


def _retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if 0 <= value <= MAX_RETRY_AFTER_SECONDS else None


def _client_error(exc: boto.ClientError) -> LlmProviderError:
    response = exc.response if isinstance(exc.response, Mapping) else {}
    code = (response.get("Error") or {}).get("Code")
    metadata = response.get("ResponseMetadata") or {}
    status = metadata.get("HTTPStatusCode")
    status = status if isinstance(status, int) else 0
    headers = metadata.get("HTTPHeaders") or {}
    kind: AttemptOutcome
    retry_after: float | None = None
    if code in _AUTH_CODES or status in (401, 403):
        kind = AttemptOutcome.AUTH_FAILED
    elif code == "ServiceQuotaExceededException":
        kind = AttemptOutcome.QUOTA_EXHAUSTED
    elif code in _UNAVAILABLE_CODES:  # ModelNotReady is HTTP 429, so this precedes throttling
        kind = AttemptOutcome.UNAVAILABLE
    elif code == "ModelTimeoutException" or status == 408:
        kind = AttemptOutcome.OUTCOME_UNKNOWN  # the model ran too long: it may have been billed
    elif code in _THROTTLE_CODES or status == 429:
        kind = AttemptOutcome.RATE_LIMITED
        retry_after = _retry_after_seconds(headers)
    elif status == 413:
        kind = AttemptOutcome.INPUT_TOO_LARGE
    elif status >= 500:
        kind = AttemptOutcome.UNAVAILABLE
    else:  # ValidationException (including "too long"), ResourceNotFound, ModelError, other 4xx
        kind = AttemptOutcome.REJECTED
    return LlmProviderError(
        kind,
        dispatched=True,  # an error answer proves the request arrived
        retry_after_seconds=retry_after,
        provider_request_id=safe_request_id(metadata.get("RequestId")),
        status_code=status or None,
    )


def classify(exc: BaseException) -> LlmProviderError:
    """Map an SDK exception to a classified error. Never reads the exception's message."""
    if isinstance(exc, boto.ClientError):
        return _client_error(exc)
    if isinstance(exc, _NOT_SENT_CREDENTIALS):
        return LlmProviderError(AttemptOutcome.AUTH_FAILED, dispatched=False)
    if isinstance(exc, _NOT_SENT_LOCAL):
        return LlmProviderError(AttemptOutcome.REJECTED, dispatched=False)
    if isinstance(exc, _NOT_SENT_NETWORK):
        return LlmProviderError(AttemptOutcome.UNAVAILABLE, dispatched=False)
    # A read timeout, a closed connection, a truncated body or any other SDK failure happened
    # after sending began, or at an unknown point: it may have been processed and billed.
    return LlmProviderError(AttemptOutcome.OUTCOME_UNKNOWN, dispatched=True)


def usage_of(response: Mapping[str, Any]) -> UsageReport:
    """Provider-reported tokens. Missing, incomplete or non-integer usage is unknown, never zero."""
    usage = response.get("usage")
    if not isinstance(usage, Mapping):
        return UsageReport()
    total_input = usage.get("inputTokens")
    for extra in ("cacheReadInputTokens", "cacheWriteInputTokens"):
        part = usage.get(extra)
        if part is None:
            continue
        if not isinstance(part, int) or isinstance(part, bool) or not isinstance(total_input, int):
            return UsageReport()
        total_input += part
    return UsageReport.of(total_input, usage.get("outputTokens"))


def response_to_llm_response(response: Mapping[str, Any]) -> LlmResponse:
    """Classify a Converse response by its structured fields."""
    stop = response.get("stopReason")
    text: str | None = None
    if stop in ("content_filtered", "guardrail_intervened"):
        finish = FinishReason.CONTENT_FILTERED
    elif stop == "end_turn":
        finish = FinishReason.COMPLETE
        message = (response.get("output") or {}).get("message") or {}
        blocks = message.get("content") or ()
        text = "".join(
            block["text"]
            for block in blocks
            if isinstance(block, Mapping) and isinstance(block.get("text"), str)
        )  # "" when there is no text: the gateway reports invalid output
    else:  # max_tokens, model_context_window_exceeded, malformed_*, tool_use, stop_sequence, ...
        finish = FinishReason.INCOMPLETE
    metadata = response.get("ResponseMetadata") or {}
    return LlmResponse(
        finish=finish,
        text=text,
        usage=usage_of(response),
        response_model=None,  # Converse does not report which model answered
        provider_request_id=safe_request_id(metadata.get("RequestId")),
    )


class BedrockConverseProvider:
    """``provider = "bedrock"``. One lazily created client per provider; safe for concurrent use."""

    provider = "bedrock"

    def __init__(
        self,
        region: str | None,
        *,
        credentials: Mapping[str, str] | None = None,
        endpoint_url: str | None = None,
        connect_timeout_seconds: float = 5.0,
        read_timeout_seconds: float = 300.0,
        native_structured_output: bool | None = None,
        client_hook: Callable[[Any], None] | None = None,
    ) -> None:
        """``credentials`` (explicit static keys), ``endpoint_url``, ``native_structured_output``
        and ``client_hook`` exist for tests; production passes only the region and uses the AWS
        default credential chain."""
        for name in _QUIET_LOGGERS:  # SDK debug logs include request bodies: keep them off
            logging.getLogger(name).setLevel(logging.WARNING)
        self._region = region or None
        self._credentials = dict(credentials or {})
        self._endpoint_url = endpoint_url
        self._config = AioConfig(
            retries={"total_max_attempts": 1, "mode": "standard"},  # the gateway owns retries
            connect_timeout=connect_timeout_seconds,
            read_timeout=read_timeout_seconds,
            ignore_configured_endpoint_urls=True,  # ambient AWS_ENDPOINT_URL* cannot redirect us
        )
        self._client_hook = client_hook
        self._client: Any = None
        self._context: Any = None
        self._lock: asyncio.Lock | None = None
        supported = (
            native_structured_output_supported()
            if native_structured_output is None
            else native_structured_output
        )
        self.capabilities = ProviderCapabilities(
            strict_output=supported, temperature=True, max_output_tokens=64_000
        )

    def is_configured(self) -> bool:
        return self._region is not None  # credentials are resolved lazily (no I/O here)

    def secret_values(self) -> tuple[str, ...]:
        values = [v for k, v in self._credentials.items() if "secret" in k or "token" in k]
        values += [os.environ[name] for name in _SECRET_ENV if os.environ.get(name)]
        return tuple(dict.fromkeys(v for v in values if v))

    def check_output_schema(self, schema: JsonObject, *, strict: bool) -> tuple[ErrorIssue, ...]:
        return check_output_schema_for_bedrock(thaw_json(schema)) if strict else ()

    async def client(self) -> Any:
        """The shared client, created on first use inside the running event loop."""
        if self._client is not None:
            return self._client
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._client is None:
                context = get_session().create_client(
                    SERVICE,
                    region_name=self._region,
                    endpoint_url=self._endpoint_url,
                    config=self._config,
                    **self._credentials,
                )
                client = await context.__aenter__()  # if cancelled here, nothing is kept
                self._context, self._client = context, client
                if self._client_hook is not None:
                    self._client_hook(client)
        return self._client

    async def invoke(self, request: LlmRequest) -> LlmResponse:
        if self._region is None:  # the gateway checks is_configured first
            raise LlmProviderError(AttemptOutcome.AUTH_FAILED, dispatched=False)
        inference: dict[str, Any] = {"maxTokens": request.max_output_tokens}
        if request.temperature is not None:
            inference["temperature"] = request.temperature
        parameters: dict[str, Any] = {
            "modelId": request.model.model,
            "system": [{"text": request.instructions}],
            "messages": [
                {
                    "role": "user",
                    "content": [{"text": json.dumps(thaw_json(request.input), ensure_ascii=False)}],
                }
            ],
            "inferenceConfig": inference,
        }
        if request.strict_output:
            try:
                schema = provider_schema_text(request.output_schema)
            except (ValueError, TypeError):
                raise LlmProviderError(AttemptOutcome.REJECTED, dispatched=False) from None
            parameters["outputConfig"] = {
                "textFormat": {
                    "type": "json_schema",
                    "structure": {"jsonSchema": {"name": "final_output", "schema": schema}},
                }
            }
        try:
            client = await self.client()
        except Exception as exc:  # creating the client sends nothing: whatever failed, not sent
            failure = classify(exc) if isinstance(exc, boto.BotoCoreError) else None
            if failure is None or failure.dispatched:
                failure = LlmProviderError(AttemptOutcome.REJECTED, dispatched=False)
            raise failure from None
        try:
            response = await client.converse(**parameters)
        except Exception as exc:  # CancelledError is not an Exception: it propagates
            # Includes a response the SDK could not parse (it arrived, so it was processed).
            raise classify(exc) from None
        return response_to_llm_response(response)

    async def aclose(self) -> None:
        context, self._context, self._client = self._context, None, None
        if context is not None:
            await context.__aexit__(None, None, None)
