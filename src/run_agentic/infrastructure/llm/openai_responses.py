"""OpenAI adapter on the **Responses API**, called directly with the official async client.

Decision D3 (ADR-0016): the OpenAI Agents SDK hides what RUN needs (it reports a missing ``usage``
as 0, folds truncation and a content filter into one exception whose reason lives in its text,
and drops the response id on errors), so the single-turn path reads the structured response
fields itself. The adapter imports only ``openai``; the base install never imports it (this module
is loaded lazily, and only when the operator enables the provider).

Contract with the gateway (:class:`~run_agentic.application.ports.LlmProviderClient`)
-----------------------------------------------------------------------------------
* ``invoke`` performs **exactly one** HTTP request. Client retries are disabled
  (``max_retries=0``): the gateway owns every retry. The remaining execution deadline arrives as
  ``request.timeout_seconds`` and is applied to the request; the gateway additionally cancels the
  call at that deadline.
* The base URL is fixed to the public API and never taken from the environment, so an ambient
  ``OPENAI_BASE_URL`` cannot redirect requests (and the key) elsewhere. ``store`` is ``false``.
* Classification uses **structured fields only** (status codes, ``error.code``, ``status``,
  ``incomplete_details.reason``, content item types, exception classes and their httpx causes).
  Provider messages, refusal text and model output are never read into an error, a log line or
  history; every error carries fixed text.
* Dispatch certainty: a connection that could not be established (connect error, connect or pool
  timeout) never sent the request (``dispatched=False``); anything that failed after the request
  may have left (read or write timeout, reset, protocol error) is ``outcome_unknown`` and is not
  retried by the gateway because it may have been billed.
* Usage is what the response reports: ``usage`` absent is *unknown*, ``0`` is a measured zero.
  The requested model and the model the provider reports are kept separately.
"""

import json
import logging
from collections.abc import Mapping
from typing import Any, Final

import openai
from openai import AsyncOpenAI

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

OPENAI_BASE_URL: Final = "https://api.openai.com/v1"
MAX_RETRY_AFTER_SECONDS: Final = 3600.0
_QUIET_LOGGERS: Final = ("openai", "httpx", "httpx2", "httpcore")

# Keywords that OpenAI strict structured outputs cannot enforce (structural rules only; other
# keyword support is the provider's, and a schema it refuses surfaces as ``rejected`` at call time).
_STRICT_UNSUPPORTED: Final = frozenset(
    {"allOf", "not", "oneOf", "prefixItems", "minProperties", "maxProperties"}
)
_NOT_SENT: Final = frozenset({"ConnectError", "ConnectTimeout", "PoolTimeout"})
_CODE_UNAVAILABLE: Final = frozenset({"server_error", "vector_store_timeout"})


def _issue(path: tuple[str | int, ...], msg: str, kind: str) -> ErrorIssue:
    return ErrorIssue(("output_schema", *path), msg, kind)


def _is_object(node: Mapping[str, Any]) -> bool:
    declared = node.get("type")
    kinds = declared if isinstance(declared, (list, tuple)) else (declared,)
    return "object" in kinds or "properties" in node


def check_strict_schema(schema: Mapping[str, Any]) -> tuple[ErrorIssue, ...]:
    """Problems that stop OpenAI strict mode from enforcing ``schema`` (fixed vocabulary)."""
    issues: list[ErrorIssue] = []
    if not isinstance(schema, Mapping) or schema.get("type") != "object":
        issues.append(_issue((), "The root of a strict output schema must be an object.", "root"))

    def walk(node: object, path: tuple[str | int, ...]) -> None:
        if not isinstance(node, Mapping):
            return
        for keyword in sorted(_STRICT_UNSUPPORTED & set(node)):
            issues.append(
                _issue(
                    (*path, keyword), "This keyword is not supported in strict mode.", "unsupported"
                )
            )
        if _is_object(node):
            properties = node.get("properties", {})
            if node.get("additionalProperties") is not False:
                issues.append(
                    _issue(path, "Strict mode requires additionalProperties to be false.", "strict")
                )
            required = node.get("required", ())
            names = set(properties) if isinstance(properties, Mapping) else set()
            if names - set(required if isinstance(required, (list, tuple)) else ()):
                issues.append(
                    _issue(path, "Strict mode requires every property to be required.", "strict")
                )
        if isinstance(node.get("properties"), Mapping):
            for name, child in node["properties"].items():
                walk(child, (*path, "properties", name))
        if "items" in node:
            walk(node["items"], (*path, "items"))
        for keyword in ("anyOf", "allOf", "oneOf", "prefixItems"):
            children = node.get(keyword)
            if isinstance(children, (list, tuple)):
                for index, child in enumerate(children):
                    walk(child, (*path, keyword, index))

    walk(schema, ())
    return tuple(dict.fromkeys(issues))


def _retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    """Seconds from ``retry-after-ms`` or a numeric ``retry-after`` (HTTP dates are ignored)."""
    for name, scale in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        raw = headers.get(name)
        if raw is None:
            continue
        try:
            value = float(raw) / scale
        except ValueError:
            continue
        if 0 <= value <= MAX_RETRY_AFTER_SECONDS:
            return value
    return None


def _status_error(exc: openai.APIStatusError) -> LlmProviderError:
    status = int(exc.status_code)
    request_id = safe_request_id(getattr(exc, "request_id", None))
    code = getattr(exc, "code", None)
    kind: AttemptOutcome
    retry_after: float | None = None
    if status in (401, 403):
        kind = AttemptOutcome.AUTH_FAILED
    elif status == 429:
        quota = code == "insufficient_quota" or getattr(exc, "type", None) == "insufficient_quota"
        kind = AttemptOutcome.QUOTA_EXHAUSTED if quota else AttemptOutcome.RATE_LIMITED
        retry_after = None if quota else _retry_after_seconds(exc.response.headers)
    elif status >= 500:
        kind = AttemptOutcome.UNAVAILABLE
    elif code in ("context_length_exceeded", "string_above_max_length"):
        kind = AttemptOutcome.INPUT_TOO_LARGE
    else:
        kind = AttemptOutcome.REJECTED
    return LlmProviderError(
        kind,
        dispatched=True,  # a status answer proves the request arrived (and was refused)
        retry_after_seconds=retry_after,
        provider_request_id=request_id,
        status_code=status,
    )


def _classify(exc: openai.OpenAIError) -> LlmProviderError:
    """Map an SDK exception to a classified error. Never reads the exception's message."""
    if isinstance(exc, openai.APIStatusError):
        return _status_error(exc)
    if isinstance(exc, openai.APIConnectionError):  # includes APITimeoutError
        cause = type(exc.__cause__).__name__
        if cause in _NOT_SENT:  # the request never left: safe to retry or fall back
            return LlmProviderError(AttemptOutcome.UNAVAILABLE, dispatched=False)
        # A read or write timeout, a reset or a protocol error happened after sending began.
        return LlmProviderError(AttemptOutcome.OUTCOME_UNKNOWN, dispatched=True)
    return LlmProviderError(AttemptOutcome.OUTCOME_UNKNOWN, dispatched=True)


def _usage_of(response: Any) -> UsageReport:
    usage = getattr(response, "usage", None)
    if usage is None:
        return UsageReport()  # not reported: unknown, never zero
    return UsageReport.of(
        getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None)
    )


def _has_refusal(response: Any) -> bool:
    for item in getattr(response, "output", None) or ():
        if getattr(item, "type", None) != "message":
            continue
        if any(getattr(part, "type", None) == "refusal" for part in item.content or ()):
            return True
    return False


def _failed(response: Any, request_id: str | None) -> LlmProviderError:
    code = getattr(getattr(response, "error", None), "code", None)
    if code == "rate_limit_exceeded":
        kind = AttemptOutcome.RATE_LIMITED
    elif code in _CODE_UNAVAILABLE:
        kind = AttemptOutcome.UNAVAILABLE
    else:
        kind = AttemptOutcome.REJECTED
    return LlmProviderError(
        kind, dispatched=True, usage=_usage_of(response), provider_request_id=request_id
    )


def response_to_llm_response(response: Any) -> LlmResponse:
    """Classify a Responses API object by its structured fields."""
    request_id = safe_request_id(getattr(response, "_request_id", None) or response.id)
    status = response.status
    if status == "failed":
        raise _failed(response, request_id)
    if status not in ("completed", "incomplete"):  # queued / in_progress / cancelled: no result
        raise LlmProviderError(
            AttemptOutcome.OUTCOME_UNKNOWN,
            dispatched=True,
            usage=_usage_of(response),
            provider_request_id=request_id,
        )
    text: str | None = None
    if status == "incomplete":
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        finish = (
            FinishReason.CONTENT_FILTERED if reason == "content_filter" else FinishReason.INCOMPLETE
        )
    elif _has_refusal(response):
        finish = FinishReason.REFUSED
    else:
        finish = FinishReason.COMPLETE
        text = response.output_text  # "" when there is no text: the gateway reports invalid output
    return LlmResponse(
        finish=finish,
        text=text,
        usage=_usage_of(response),
        response_model=safe_model_name(getattr(response, "model", None)),
        provider_request_id=request_id,
    )


class OpenAiResponsesProvider:
    """``provider = "openai"``. Stateless per call; safe for concurrent use."""

    provider = "openai"
    capabilities = ProviderCapabilities(
        strict_output=True, temperature=True, max_output_tokens=131_072
    )

    def __init__(self, api_key: str | None, *, http_client: Any | None = None) -> None:
        for name in _QUIET_LOGGERS:  # SDK debug logs include request bodies: keep them off
            logging.getLogger(name).setLevel(logging.WARNING)
        self._api_key = api_key or None
        self._client: AsyncOpenAI | None = None
        if self._api_key is not None:
            self._client = AsyncOpenAI(
                api_key=self._api_key,
                base_url=OPENAI_BASE_URL,  # never the OPENAI_BASE_URL environment variable
                max_retries=0,  # the gateway owns retries
                http_client=http_client,
            )

    def is_configured(self) -> bool:
        return self._client is not None

    def secret_values(self) -> tuple[str, ...]:
        return (self._api_key,) if self._api_key else ()

    def check_output_schema(self, schema: JsonObject, *, strict: bool) -> tuple[ErrorIssue, ...]:
        return check_strict_schema(thaw_json(schema)) if strict else ()

    async def invoke(self, request: LlmRequest) -> LlmResponse:
        if self._client is None:  # the gateway checks is_configured first
            raise LlmProviderError(AttemptOutcome.AUTH_FAILED, dispatched=False)
        parameters: dict[str, Any] = {
            "model": request.model.model,
            "instructions": request.instructions,
            "input": [
                {
                    "role": "user",
                    "content": json.dumps(thaw_json(request.input), ensure_ascii=False),
                }
            ],
            "max_output_tokens": request.max_output_tokens,
            "store": False,
            "timeout": request.timeout_seconds,
        }
        if request.temperature is not None:
            parameters["temperature"] = request.temperature
        if request.strict_output:
            parameters["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "final_output",
                    "schema": thaw_json(request.output_schema),
                    "strict": True,
                }
            }
        try:
            response = await self._client.responses.create(**parameters)
        except openai.OpenAIError as exc:
            raise _classify(exc) from None  # CancelledError is not an OpenAIError: it propagates
        return response_to_llm_response(response)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
