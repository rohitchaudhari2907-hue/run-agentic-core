"""Anthropic adapter on the **Messages API**, called with the official async client.

It implements the same :class:`~run_agentic.application.ports.LlmProviderClient` port as the OpenAI
adapter and obeys the same contract; this module imports only ``anthropic`` and is loaded lazily,
only when the operator enables the provider (the base install never imports it).

Contract with the gateway
-------------------------
* ``invoke`` performs **exactly one** HTTP request. Client retries are disabled
  (``max_retries=0``): the gateway owns every retry and every fallback. The remaining execution
  deadline arrives as ``request.timeout_seconds`` and is applied to the request (the gateway also
  cancels the call at that deadline).
* The base URL is fixed to the public API and never taken from ``ANTHROPIC_BASE_URL``, so an
  ambient variable cannot redirect requests (and the key) elsewhere.
* Classification uses **structured fields only** (``stop_reason``, ``stop_details``, HTTP status,
  the error ``type`` of the response body, exception classes and their httpx causes). Provider
  messages, refusal explanations and model output are never read into an error, a log line or
  history; every error carries fixed text.
* Dispatch certainty: a connection that could not be established (connect error, connect or pool
  timeout) never sent the request (``dispatched=False``); a read or write timeout, a reset or a
  protocol error after sending began is ``outcome_unknown`` and is never retried by the gateway.
* Usage is what the response reports: ``usage`` absent, ``null`` or incomplete is *unknown*, ``0``
  is a measured zero. Input tokens are the sum of the uncached, cache-creation and cache-read counts
  (RUN sends no ``cache_control``, so the last two are 0 or absent). The requested model and the
  model the provider reports are kept separately.

What the Messages API / SDK cannot express (tested in ``test_anthropic_sdk_fidelity``)
---------------------------------------------------------------------------------------
* No sampling parameters: ``anthropic`` 1.x has no ``temperature`` and the API rejects it, so
  this provider declares ``temperature = False`` and publication refuses a temperature setting.
* "Prompt too long" and "credit balance too low" both arrive as HTTP 400 ``invalid_request_error``
  whose only distinguishing signal is the message text, which RUN never reads. They are therefore
  classified ``rejected`` (not ``input_too_large`` / ``quota_exhausted``). HTTP 413
  (``request_too_large``) and 402 (``billing_error``) are structural and are classified exactly.
* A content filter is not a separate finish reason: every safety stop is ``stop_reason: "refusal"``.
* Provider-side structured output enforces a *subset* of JSON Schema (closed objects, ``anyOf``,
  enums, simple formats). Other constraints are folded into the description for the model and are
  enforced only by RUN's own validation, which stays authoritative.
"""

import json
import logging
from collections.abc import Mapping
from typing import Any, Final

import anthropic
from anthropic import AsyncAnthropic, transform_schema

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
    safe_model_name,
    safe_request_id,
)
from run_agentic.infrastructure.llm.schema_prep import check_typed_nodes, prepare

ANTHROPIC_BASE_URL: Final = "https://api.anthropic.com"
MAX_RETRY_AFTER_SECONDS: Final = 3600.0
_QUIET_LOGGERS: Final = ("anthropic", "httpx", "httpx2", "httpcore")
_NOT_SENT: Final = frozenset({"ConnectError", "ConnectTimeout", "PoolTimeout"})


def check_output_schema_for_anthropic(schema: Mapping[str, Any]) -> tuple[ErrorIssue, ...]:
    """Problems that stop provider-side structured output from being built (fixed vocabulary)."""
    return check_typed_nodes(schema)


def provider_schema(schema: JsonObject) -> dict[str, Any]:
    """The schema as the API accepts it (closed objects; unsupported keywords in descriptions)."""
    return transform_schema(prepare(thaw_json(schema)))


def _retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    """Numeric seconds from ``retry-after`` (HTTP dates are ignored)."""
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if 0 <= value <= MAX_RETRY_AFTER_SECONDS else None


def _body_error_type(exc: anthropic.APIStatusError) -> str | None:
    """The structured ``error.type`` of the response body, compared only against known constants."""
    body = exc.body
    error = body.get("error") if isinstance(body, Mapping) else None
    kind = error.get("type") if isinstance(error, Mapping) else None
    return kind if isinstance(kind, str) else None


def _status_error(exc: anthropic.APIStatusError) -> LlmProviderError:
    status = int(exc.status_code)
    body_type = _body_error_type(exc)
    kind: AttemptOutcome
    retry_after: float | None = None
    if status in (401, 403):
        kind = AttemptOutcome.AUTH_FAILED
    elif status == 402 or body_type == "billing_error":
        kind = AttemptOutcome.QUOTA_EXHAUSTED
    elif status == 413 or body_type == "request_too_large":
        kind = AttemptOutcome.INPUT_TOO_LARGE
    elif status == 429:
        kind = AttemptOutcome.RATE_LIMITED
        retry_after = _retry_after_seconds(exc.response.headers)
    elif status >= 500 or status == 408:  # includes 529 overloaded_error
        kind = AttemptOutcome.UNAVAILABLE
    else:  # 400 (including "prompt too long" and "credit too low"), 404, 409, 422 ...
        kind = AttemptOutcome.REJECTED
    return LlmProviderError(
        kind,
        dispatched=True,  # a status answer proves the request arrived (and was refused)
        retry_after_seconds=retry_after,
        provider_request_id=safe_request_id(getattr(exc, "request_id", None)),
        status_code=status,
    )


def _classify(exc: anthropic.AnthropicError) -> LlmProviderError:
    """Map an SDK exception to a classified error. Never reads the exception's message."""
    if isinstance(exc, anthropic.APIStatusError):
        return _status_error(exc)
    if isinstance(exc, anthropic.APIConnectionError):  # includes APITimeoutError
        if type(exc.__cause__).__name__ in _NOT_SENT:  # the request never left
            return LlmProviderError(AttemptOutcome.UNAVAILABLE, dispatched=False)
        # A read or write timeout, a reset or a protocol error happened after sending began.
        return LlmProviderError(AttemptOutcome.OUTCOME_UNKNOWN, dispatched=True)
    if isinstance(exc, anthropic.CredentialsError):  # no usable credential: nothing was sent
        return LlmProviderError(AttemptOutcome.AUTH_FAILED, dispatched=False)
    return LlmProviderError(AttemptOutcome.OUTCOME_UNKNOWN, dispatched=True)


def usage_of(response: Any) -> UsageReport:
    """Provider-reported tokens. Missing, null, partial or non-integer usage is unknown."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return UsageReport()
    total_input = getattr(usage, "input_tokens", None)
    for extra in ("cache_creation_input_tokens", "cache_read_input_tokens"):
        part = getattr(usage, extra, None)
        if part is None:
            continue
        if not isinstance(part, int) or isinstance(part, bool) or not isinstance(total_input, int):
            return UsageReport()
        total_input += part
    return UsageReport.of(total_input, getattr(usage, "output_tokens", None))


def response_to_llm_response(response: Any) -> LlmResponse:
    """Classify a Messages API object by its structured fields."""
    stop = response.stop_reason
    text: str | None = None
    if stop == "refusal":
        finish = FinishReason.REFUSED
    elif stop == "end_turn":
        finish = FinishReason.COMPLETE
        text = "".join(
            block.text or ""
            for block in response.content or ()
            if getattr(block, "type", None) == "text"
        )  # "" when there is no text: the gateway reports invalid output
    else:  # max_tokens, pause_turn, tool_use, stop_sequence, an unknown value: never a result
        finish = FinishReason.INCOMPLETE
    return LlmResponse(
        finish=finish,
        text=text,
        usage=usage_of(response),
        response_model=safe_model_name(getattr(response, "model", None)),
        provider_request_id=safe_request_id(getattr(response, "_request_id", None) or response.id),
    )


class AnthropicMessagesProvider:
    """``provider = "anthropic"``. Stateless per call; safe for concurrent use."""

    provider = "anthropic"
    capabilities = ProviderCapabilities(
        strict_output=True,
        temperature=False,  # the 1.x SDK has no sampling parameters and the API rejects them
        max_output_tokens=64_000,
    )

    def __init__(self, api_key: str | None, *, http_client: Any | None = None) -> None:
        for name in _QUIET_LOGGERS:  # SDK debug logs can include request bodies: keep them off
            logging.getLogger(name).setLevel(logging.WARNING)
        self._api_key = api_key or None
        self._client: AsyncAnthropic | None = None
        if self._api_key is not None:
            self._client = AsyncAnthropic(
                api_key=self._api_key,
                base_url=ANTHROPIC_BASE_URL,  # never the ANTHROPIC_BASE_URL environment variable
                max_retries=0,  # the gateway owns retries
                http_client=http_client,
            )

    def is_configured(self) -> bool:
        return self._client is not None

    def secret_values(self) -> tuple[str, ...]:
        return (self._api_key,) if self._api_key else ()

    def check_output_schema(self, schema: JsonObject, *, strict: bool) -> tuple[ErrorIssue, ...]:
        return check_output_schema_for_anthropic(thaw_json(schema)) if strict else ()

    async def invoke(self, request: LlmRequest) -> LlmResponse:
        if self._client is None:  # the gateway checks is_configured first
            raise LlmProviderError(AttemptOutcome.AUTH_FAILED, dispatched=False)
        if request.temperature is not None:  # publication refuses it; never silently ignore it
            raise LlmProviderError(AttemptOutcome.REJECTED, dispatched=False)
        parameters: dict[str, Any] = {
            "model": request.model.model,
            "max_tokens": request.max_output_tokens,
            "system": request.instructions,
            "messages": [
                {
                    "role": "user",
                    "content": json.dumps(thaw_json(request.input), ensure_ascii=False),
                }
            ],
            "timeout": request.timeout_seconds,
        }
        if request.strict_output:
            try:
                schema = provider_schema(request.output_schema)
            except (ValueError, AssertionError, TypeError):
                raise LlmProviderError(AttemptOutcome.REJECTED, dispatched=False) from None
            parameters["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        try:
            response = await self._client.messages.create(**parameters)
        except anthropic.AnthropicError as exc:
            raise _classify(exc) from None  # CancelledError is not an AnthropicError: it propagates
        return response_to_llm_response(response)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
