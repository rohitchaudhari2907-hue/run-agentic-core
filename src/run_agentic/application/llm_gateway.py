"""Provider-independent LLM gateway: routing, retries, deadline slicing, budget and cost.

The gateway is the **only** place where model calls are retried (ADR-0017). Provider SDKs are
configured with zero retries, ``ExecuteRegisteredAgentUseCase`` never retries, and one gateway
attempt is exactly one provider request. Every attempt is recorded in the execution's
:class:`~run_agentic.domain.llm.AttemptLog`.

Rules
-----
* **One deadline.** Attempts, back-off waits and the reserve for RUN's output validation all draw
  on ``ExecutionContext.deadline``. An attempt receives ``remaining - validation_reserve``; none
  starts with less than ``min_attempt_seconds`` left.
* **Pre-flight before dispatch.** The route must still be enabled and allowed, credentials must
  be configured and the worst-case cost must fit the budget. A failed pre-flight sends nothing and
  is recorded as ``not_dispatched``.
* **Retry** the same route only after a definitive rejection that did not process the request
  (``rate_limited``, ``unavailable``) and only if the wait fits the deadline.
* **Fallback** to the next published route only if the operator enabled it, and only after
  ``rate_limited``, ``quota_exhausted`` or ``unavailable``. Never after a refusal, filter,
  incomplete or invalid output, authentication failure, rejection, an ambiguous outcome,
  a timeout or cancellation: the model was reached, and switching would hide its answer.
* **Ambiguous outcomes are never retried**: the call may have been processed and billed.
* **Only a COMPLETE finish can produce a result.** Refusals, filtered and incomplete answers and
  unparseable output are raised as errors; they are never returned as data.

Nothing here logs or stores instructions, input or output. Log records carry identifiers,
provider, model, attempt number, outcome, duration and token counts only.
"""

import asyncio
import json
import logging
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from run_agentic.application.llm_config import LlmAgentConfig, LlmPolicy
from run_agentic.application.ports import LlmProviderClient
from run_agentic.domain.agents import ExecutionContext
from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentOutputInvalidError,
    AgentTimeoutError,
    ErrorIssue,
    LlmBudgetExceededError,
    LlmContentFilteredError,
    LlmError,
    LlmInputTooLargeError,
    LlmOutcomeUnknownError,
    LlmOutputIncompleteError,
    LlmProviderAuthError,
    LlmProviderNotConfiguredError,
    LlmProviderUnavailableError,
    LlmQuotaExhaustedError,
    LlmRateLimitedError,
    LlmRefusedError,
    LlmRequestRejectedError,
    LlmRouteNotAllowedError,
    RunAgenticError,
)
from run_agentic.domain.executions import normalise_error_code
from run_agentic.domain.json_types import JsonObject, JsonValueError, freeze_json_object
from run_agentic.domain.llm import (
    FALLBACK_OUTCOMES,
    FINISH_OUTCOMES,
    RETRYABLE_OUTCOMES,
    AttemptLog,
    AttemptOutcome,
    FinishReason,
    LlmProviderError,
    LlmRequest,
    ModelRef,
    PriceTable,
    UsageReport,
    safe_model_name,
    safe_request_id,
)

logger = logging.getLogger(__name__)

_INPUT_OVERHEAD_TOKENS = 64  # message framing added by providers (estimate)

_ERRORS: Mapping[AttemptOutcome, type[RunAgenticError]] = {
    AttemptOutcome.REFUSED: LlmRefusedError,
    AttemptOutcome.CONTENT_FILTERED: LlmContentFilteredError,
    AttemptOutcome.INCOMPLETE: LlmOutputIncompleteError,
    AttemptOutcome.INVALID_OUTPUT: AgentOutputInvalidError,
    AttemptOutcome.AUTH_FAILED: LlmProviderAuthError,
    AttemptOutcome.RATE_LIMITED: LlmRateLimitedError,
    AttemptOutcome.QUOTA_EXHAUSTED: LlmQuotaExhaustedError,
    AttemptOutcome.UNAVAILABLE: LlmProviderUnavailableError,
    AttemptOutcome.REJECTED: LlmRequestRejectedError,
    AttemptOutcome.INPUT_TOO_LARGE: LlmInputTooLargeError,
    AttemptOutcome.OUTCOME_UNKNOWN: LlmOutcomeUnknownError,
    AttemptOutcome.TIMED_OUT: AgentTimeoutError,
}


def error_code_for(outcome: AttemptOutcome) -> str:
    """The stable error code recorded for an unsuccessful attempt outcome."""
    return _ERRORS.get(outcome, AgentExecutionError).code


def _announce_error_code(exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "EXECUTION_CANCELLED"
    if isinstance(exc, RunAgenticError):
        return normalise_error_code(exc.code)
    return "PERSISTENCE_UNAVAILABLE"


def _error_for(failure: LlmProviderError) -> RunAgenticError:
    error_type = _ERRORS.get(failure.kind, AgentExecutionError)
    if error_type is LlmRateLimitedError:
        return LlmRateLimitedError(retry_after_seconds=failure.retry_after_seconds)
    return error_type()


@dataclass(frozen=True, slots=True)
class GatewayResult:
    """A validated-as-JSON model answer. RUN's output schema validation happens afterwards."""

    data: JsonObject
    model: ModelRef


class _Stop(Exception):
    """Internal: give up the current route and surface ``error`` (no further routes)."""

    def __init__(self, error: RunAgenticError) -> None:
        super().__init__()
        self.error = error


class LlmGateway:
    """Stateless across executions; all per-execution state lives in the ``AttemptLog``."""

    def __init__(
        self,
        clients: Mapping[str, LlmProviderClient],
        policy: LlmPolicy,
        prices: PriceTable | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._clients = dict(clients)
        self._policy = policy
        self._prices = prices
        self._sleep = sleep
        self._jitter = jitter

    @property
    def policy(self) -> LlmPolicy:
        return self._policy

    @property
    def price_table_id(self) -> str | None:
        return self._prices.table_id if self._prices else None

    def client(self, provider: str) -> LlmProviderClient | None:
        return self._clients.get(provider)

    def secret_values(self) -> tuple[str, ...]:
        """Credentials held by provider adapters, for log masking. Never log the result."""
        values: list[str] = []
        for client in self._clients.values():
            getter = getattr(client, "secret_values", None)
            if callable(getter):
                values.extend(getter())
        return tuple(values)

    async def aclose(self) -> None:
        """Release provider HTTP clients (each adapter may offer ``aclose``)."""
        for client in self._clients.values():
            closer = getattr(client, "aclose", None)
            if callable(closer):
                await closer()

    def configured_providers(self) -> dict[str, bool]:
        """Enabled providers and whether credentials are present (never the credentials)."""
        return {name: client.is_configured() for name, client in sorted(self._clients.items())}

    # --- publish-time checks -----------------------------------------------------------------

    def publish_issues(self, config: LlmAgentConfig, output_schema: JsonObject) -> list[ErrorIssue]:
        issues = self._policy.publish_issues(config)
        budget = self._policy.budget_micros(config)
        for index, route in enumerate(config.routes):
            loc: tuple[str | int, ...] = ("model",) if index == 0 else ("fallbacks", index - 1)
            client = self._clients.get(route.provider)
            if client is None:
                continue  # reported by the policy as not enabled
            capabilities = client.capabilities
            if config.max_output_tokens > capabilities.max_output_tokens:
                issues.append(
                    ErrorIssue(
                        ("generation", "max_output_tokens"),
                        "Exceeds the provider's output limit.",
                        "limit",
                    )
                )
            if config.temperature is not None and not capabilities.temperature:
                issues.append(
                    ErrorIssue(
                        ("generation", "temperature"),
                        "The provider does not support temperature.",
                        "unsupported",
                    )
                )
            if config.strict_output and not capabilities.strict_output:
                issues.append(
                    ErrorIssue(
                        ("structured_output",),
                        "The provider cannot enforce strict structured output; use 'validated'.",
                        "unsupported",
                    )
                )
            for issue in client.check_output_schema(output_schema, strict=config.strict_output):
                issues.append(ErrorIssue((*loc, *issue.loc), issue.msg, issue.type))
            if budget is not None and (self._prices is None or self._prices.price(route) is None):
                issues.append(
                    ErrorIssue(
                        (*loc, "name"),
                        "A cost budget requires a price for every route.",
                        "price_missing",
                    )
                )
        return list(dict.fromkeys(issues))

    # --- execution ---------------------------------------------------------------------------

    async def generate(
        self,
        config: LlmAgentConfig,
        output_schema: JsonObject,
        data: JsonObject,
        context: ExecutionContext,
        log: AttemptLog,
    ) -> GatewayResult:
        """Run the published routes in order. Raises a typed ``RunAgenticError`` on failure."""
        policy = self._policy
        log.price_table_id = self.price_table_id
        budget = policy.budget_micros(config)
        input_estimate = self._estimate_input_tokens(config, output_schema, data)
        attempts_left = min(config.max_attempts, policy.max_attempts)
        last_error: RunAgenticError | None = None
        last_kind: AttemptOutcome | None = None
        routes = config.routes if policy.fallback_enabled else (config.model,)

        for route_index, route in enumerate(routes):
            if route_index > 0 and (last_kind not in FALLBACK_OUTCOMES or attempts_left <= 0):
                break
            client = self._preflight_route(route, log, first=last_error is None)
            if client is None:
                break  # a fallback route that cannot run: surface the primary's failure
            retry_index = 0
            reserved = len(routes) - route_index - 1  # one attempt is kept for each later route
            worst_case = self._worst_case_micros(route, input_estimate, config.max_output_tokens)
            while attempts_left > 0:
                try:
                    self._check_budget(route, budget, input_estimate, config, log)
                    timeout = self._attempt_timeout(context)
                except _Stop as stop:
                    if last_error is None:
                        raise stop.error from None
                    raise last_error from None
                attempts_left -= 1
                try:
                    return await self._attempt(
                        client, route, config, output_schema, data, timeout, log, worst_case
                    )
                except LlmProviderError as failure:
                    last_error, last_kind = _error_for(failure), failure.kind
                    if failure.kind not in RETRYABLE_OUTCOMES | FALLBACK_OUTCOMES:
                        raise last_error from None
                    if failure.kind not in RETRYABLE_OUTCOMES or attempts_left <= reserved:
                        break  # try the next route, if fallback allows it
                    delay = self._retry_delay(retry_index, failure.retry_after_seconds)
                    if not self._fits(context, delay):
                        break
                    retry_index += 1
                    await self._sleep(delay)
        if last_error is None:  # pragma: no cover - routes is never empty
            raise AgentExecutionError
        raise last_error

    # --- steps -------------------------------------------------------------------------------

    def _preflight_route(
        self, route: ModelRef, log: AttemptLog, *, first: bool
    ) -> LlmProviderClient | None:
        """Route still allowed and credentials present; otherwise record ``not_dispatched``."""
        client = self._clients.get(route.provider)
        error: LlmError | None = None
        if client is None or not self._policy.is_allowed(route):
            error = LlmRouteNotAllowedError()
        elif not client.is_configured():
            error = LlmProviderNotConfiguredError()
        if error is None:
            return client
        log.not_dispatched(route, error.code)
        logger.warning(
            "model route not dispatched",
            extra={
                "llm_provider": route.provider,
                "llm_model": route.model,
                "error_code": error.code,
            },
        )
        if first:
            raise error
        return None

    def _estimate_input_tokens(
        self, config: LlmAgentConfig, output_schema: JsonObject, data: JsonObject
    ) -> int:
        """A conservative *upper bound*: every token is at least one UTF-8 byte."""
        # What is actually sent as the user message: the rendered template, else the input.
        payload = (
            config.user_text
            if config.user_text is not None
            else json.dumps(data, ensure_ascii=False, default=_thaw)
        )
        schema = json.dumps(output_schema, ensure_ascii=False, default=_thaw)
        size = sum(len(part.encode("utf-8")) for part in (config.instructions, payload, schema))
        return size + _INPUT_OVERHEAD_TOKENS

    def _worst_case_micros(
        self, route: ModelRef, input_tokens: int, output_tokens: int
    ) -> int | None:
        price = self._prices.price(route) if self._prices else None
        return None if price is None else price.cost_micros(input_tokens, output_tokens)

    def _check_budget(
        self,
        route: ModelRef,
        budget: int | None,
        input_estimate: int,
        config: LlmAgentConfig,
        log: AttemptLog,
    ) -> None:
        next_worst = self._worst_case_micros(route, input_estimate, config.max_output_tokens)
        if not log.budget_allows(next_worst):  # M6: the budget shared by a supervisor run
            log.not_dispatched(route, LlmBudgetExceededError.code)
            raise _Stop(LlmBudgetExceededError())
        if budget is None:
            return
        spent = 0
        for attempt in log.records():
            if not attempt.dispatched:
                continue
            if attempt.estimated_cost_micros is not None:
                spent += attempt.estimated_cost_micros
            else:  # unknown usage may have been billed: charge its worst case
                worst = self._worst_case_micros(
                    attempt.model, input_estimate, config.max_output_tokens
                )
                spent += worst if worst is not None else budget
        if next_worst is None or spent + next_worst > budget:
            log.not_dispatched(route, LlmBudgetExceededError.code)
            raise _Stop(LlmBudgetExceededError())

    def _attempt_timeout(self, context: ExecutionContext) -> float:
        available = context.remaining_seconds() - self._policy.validation_reserve_seconds
        if available < self._policy.min_attempt_seconds:
            raise _Stop(AgentTimeoutError())
        return available

    def _fits(self, context: ExecutionContext, delay: float) -> bool:
        needed = delay + self._policy.validation_reserve_seconds + self._policy.min_attempt_seconds
        return context.remaining_seconds() > needed

    def _retry_delay(self, retry_index: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return retry_after
        base = min(
            self._policy.retry_max_delay_seconds,
            self._policy.retry_base_delay_seconds * (2**retry_index),
        )
        return base * (0.5 + self._jitter() / 2)

    def _cost(self, route: ModelRef, usage: UsageReport) -> int | None:
        if not usage.known:
            return None
        return self._worst_case_micros(route, usage.input_tokens or 0, usage.output_tokens or 0)

    async def _attempt(
        self,
        client: LlmProviderClient,
        route: ModelRef,
        config: LlmAgentConfig,
        output_schema: JsonObject,
        data: JsonObject,
        attempt_seconds: float,
        log: AttemptLog,
        worst_case_micros: int | None = None,
    ) -> GatewayResult:
        request = LlmRequest(
            model=route,
            instructions=config.instructions,
            input=data,
            output_schema=output_schema,
            strict_output=config.strict_output,
            max_output_tokens=config.max_output_tokens,
            temperature=config.temperature,
            timeout_seconds=attempt_seconds,
            user_text=config.user_text,
        )
        number = log.begin(route)
        log.reserve(number, worst_case_micros)  # released below if the request never leaves
        fields = {"llm_provider": route.provider, "llm_model": route.model, "llm_attempt": number}
        try:
            await log.announce_dispatch(number)  # durable BEFORE the provider is called
        except BaseException as exc:
            # The request was certainly not sent: this is the one place "not dispatched" is
            # known for sure, because nothing has called the provider yet.
            log.finish(
                number,
                AttemptOutcome.NOT_DISPATCHED,
                error_code=_announce_error_code(exc),
                dispatched=False,
            )
            raise
        scope = asyncio.timeout(attempt_seconds)
        try:
            async with scope:
                response = await client.invoke(request)  # CancelledError propagates (still open)
        except TimeoutError as exc:
            if not scope.expired():
                self._fail(log, number, AttemptOutcome.OUTCOME_UNKNOWN, fields, exc)
                raise AgentExecutionError from None
            self._fail(log, number, AttemptOutcome.TIMED_OUT, fields)
            raise AgentTimeoutError from None
        except LlmProviderError as failure:
            self._fail(
                log,
                number,
                failure.kind,
                fields,
                dispatched=failure.dispatched,
                usage=failure.usage,
                request_id=failure.provider_request_id,
                status_code=failure.status_code,
            )
            raise
        except RunAgenticError:
            self._fail(log, number, AttemptOutcome.OUTCOME_UNKNOWN, fields)
            raise
        except Exception as exc:  # an adapter bug or an unclassified SDK error
            self._fail(log, number, AttemptOutcome.OUTCOME_UNKNOWN, fields, exc)
            raise AgentExecutionError from None

        outcome = FINISH_OUTCOMES[response.finish]
        result: GatewayResult | None = None
        if response.finish is FinishReason.COMPLETE:
            parsed = _parse_object(response.text)
            if parsed is None:
                outcome = AttemptOutcome.INVALID_OUTPUT
            else:
                result = GatewayResult(parsed, route)
        usage = response.usage
        log.finish(
            number,
            outcome,
            error_code=None if result is not None else error_code_for(outcome),
            usage=usage,
            estimated_cost_micros=self._cost(route, usage),
            response_model=safe_model_name(response.response_model),
            provider_request_id=safe_request_id(response.provider_request_id),
        )
        logger.info(
            "model attempt finished",
            extra={
                **fields,
                "llm_outcome": outcome.value,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
            },
        )
        if result is None:
            raise _ERRORS[outcome]()
        return result

    def _fail(
        self,
        log: AttemptLog,
        number: int,
        outcome: AttemptOutcome,
        fields: Mapping[str, object],
        exc: BaseException | None = None,
        *,
        dispatched: bool = True,
        usage: UsageReport | None = None,
        request_id: str | None = None,
        status_code: int | None = None,
    ) -> None:
        usage = usage or UsageReport()
        log.finish(
            number,
            outcome,
            error_code=error_code_for(outcome),
            dispatched=dispatched,
            usage=usage,
            estimated_cost_micros=self._cost(_route_of(fields), usage) if dispatched else None,
            provider_request_id=safe_request_id(request_id),
        )
        extra = {**fields, "llm_outcome": outcome.value, "llm_dispatched": dispatched}
        if status_code is not None:
            extra["llm_status_code"] = status_code
        if exc is not None:
            extra["error_type"] = type(exc).__name__  # never the message: it may echo content
        logger.warning("model attempt failed", extra=extra)


def _route_of(fields: Mapping[str, object]) -> ModelRef:
    return ModelRef(str(fields["llm_provider"]), str(fields["llm_model"]))


def _thaw(value: object) -> object:
    """``json.dumps`` fallback for frozen JSON (mapping proxies and tuples)."""
    if isinstance(value, Mapping):
        return dict(value)
    msg = "not JSON serialisable"
    raise TypeError(msg)


def _reject_constant(_: str) -> None:
    msg = "non-finite number"
    raise ValueError(msg)


def _parse_object(text: str | None) -> JsonObject | None:
    """Parse model text as one JSON object; ``None`` if it is not exactly that."""
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    try:
        return freeze_json_object(value)
    except JsonValueError:
        return None
