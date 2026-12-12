"""Deterministic, offline LLM provider (``fake``). No network, no credentials, no cost.

Used by the default test suite, demonstrations and local development. It is refused when the
environment is ``production`` (settings validation).

Behaviour is chosen in one of two ways:

* **Scripted** (unit tests): ``FakeLlmProvider(script=[...])`` replays :class:`FakeStep` items in
  order, one per call.
* **By model name** (API tests and demos), so every row of the error matrix can be reached
  through the public API:

  ============== =================================================================
  model          behaviour
  ============== =================================================================
  ``echo``       ``{"echo": <input>}``, usage reported (any other name does this too)
  ``echo-prompt`` instructions plus the rendered user message (no template: the input)
  ``no-usage``   like ``echo`` but usage is not reported (unknown)
  ``zero-usage`` like ``echo`` but the provider reports a measured 0 input and 0 output tokens
  ``refuse``     refusal
  ``filter``     content filter
  ``truncate``   incomplete output (output limit reached)
  ``invalid``    text that is not JSON
  ``auth``       authentication failure (401)
  ``rate-limit`` rate limited (429) with ``Retry-After: 0``
  ``quota``      quota exhausted (429)
  ``down``       provider unavailable (503)
  ``bad``        request rejected (400)
  ``too-large``  input too large for the context window
  ``drop``       connection lost after dispatch (outcome unknown)
  ``hang``       never answers (the deadline decides)
  ============== =================================================================

Usage is deterministic: one token per four UTF-8 bytes, rounded up.
"""

import asyncio
import json
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from run_agentic.domain.errors import ErrorIssue
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.llm import (
    AttemptOutcome,
    FinishReason,
    LlmProviderError,
    LlmRequest,
    LlmResponse,
    ProviderCapabilities,
    UsageReport,
)


@dataclass(frozen=True, slots=True)
class FakeStep:
    """One scripted call: wait ``delay`` seconds, then return ``response`` or raise ``error``.
    ``delay=None`` with neither set never answers."""

    response: LlmResponse | None = None
    error: LlmProviderError | None = None
    delay: float | None = 0.0


def _tokens(text: str) -> int:
    return -(-len(text.encode("utf-8")) // 4)


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return value


def _rejection(kind: AttemptOutcome, status: int, **kwargs: object) -> LlmProviderError:
    return LlmProviderError(kind, dispatched=True, status_code=status, **kwargs)  # type: ignore[arg-type]


_ERRORS = {
    "auth": lambda: _rejection(AttemptOutcome.AUTH_FAILED, 401),
    "rate-limit": lambda: _rejection(AttemptOutcome.RATE_LIMITED, 429, retry_after_seconds=0.0),
    "quota": lambda: _rejection(AttemptOutcome.QUOTA_EXHAUSTED, 429),
    "down": lambda: _rejection(AttemptOutcome.UNAVAILABLE, 503),
    "bad": lambda: _rejection(AttemptOutcome.REJECTED, 400),
    "too-large": lambda: _rejection(AttemptOutcome.INPUT_TOO_LARGE, 400),
    "drop": lambda: LlmProviderError(AttemptOutcome.OUTCOME_UNKNOWN, dispatched=True),
}
_FINISH = {
    "refuse": FinishReason.REFUSED,
    "filter": FinishReason.CONTENT_FILTERED,
    "truncate": FinishReason.INCOMPLETE,
}


class FakeLlmProvider:
    """Stateless unless scripted. ``calls`` counts invocations (tests assert on it)."""

    def __init__(
        self,
        *,
        provider: str = "fake",
        script: Iterable[FakeStep] | None = None,
        configured: bool = True,
        capabilities: ProviderCapabilities | None = None,
        schema_issues: tuple[ErrorIssue, ...] = (),
    ) -> None:
        self.provider = provider
        self.capabilities = capabilities or ProviderCapabilities(max_output_tokens=32_768)
        self._script = deque(script) if script is not None else None
        self._configured = configured
        self._schema_issues = schema_issues
        self.calls = 0
        self.requests: list[LlmRequest] = []

    def is_configured(self) -> bool:
        return self._configured

    def check_output_schema(self, schema: JsonObject, *, strict: bool) -> tuple[ErrorIssue, ...]:
        return self._schema_issues

    async def invoke(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        self.requests.append(request)
        if self._script is not None:
            step = self._script.popleft() if self._script else FakeStep(delay=None)
            return await self._play(step)
        return await self._by_model(request)

    async def _play(self, step: FakeStep) -> LlmResponse:
        if step.delay is None:
            await asyncio.Event().wait()  # never answers; cancellation ends it
        elif step.delay > 0:
            await asyncio.sleep(step.delay)
        if step.error is not None:
            raise step.error
        if step.response is None:  # pragma: no cover - a malformed script
            msg = "FakeStep needs a response or an error."
            raise ValueError(msg)
        return step.response

    async def _by_model(self, request: LlmRequest) -> LlmResponse:
        name = request.model.model
        if name == "hang":
            await asyncio.Event().wait()
        await asyncio.sleep(0)  # a real await point, like a network call
        if name in _ERRORS:
            raise _ERRORS[name]()
        sent = (
            request.user_text
            if request.user_text is not None
            else json.dumps(_plain(request.input), sort_keys=True)
        )
        prompt = request.instructions + sent
        if name == "invalid":
            text = "this is not JSON"
        elif name == "echo-prompt":
            answer: dict[str, object] = {"instructions": request.instructions}
            if request.user_text is None:
                answer["echo"] = _plain(request.input)
            else:  # the input is not sent, so it is not echoed
                answer["user_text"] = request.user_text
            text = json.dumps(answer, sort_keys=True)
        else:
            text = json.dumps({"echo": _plain(request.input)}, sort_keys=True)
        finish = _FINISH.get(name, FinishReason.COMPLETE)
        if name == "no-usage":
            usage = UsageReport()
        elif name == "zero-usage":
            usage = UsageReport(0, 0)
        else:
            usage = UsageReport(_tokens(prompt), min(_tokens(text), request.max_output_tokens))
        return LlmResponse(
            finish=finish,
            text=text if finish is FinishReason.COMPLETE else None,
            usage=usage,
            response_model=f"{name}-0001",
            provider_request_id=f"fake-{self.calls}",
        )
