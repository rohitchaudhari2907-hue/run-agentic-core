"""LLM gateway models (pure domain, standard library only).

These types describe *what happened* when RUN asked a model for an answer, without ever holding
the prompt, the input or the output text in anything that is logged or persisted:

* :class:`ModelRef` identifies a route (``provider`` + ``model``).
* :class:`LlmRequest` / :class:`LlmResponse` cross the provider port. Only the gateway and the
  provider adapters see their text; they are never logged.
* :class:`LlmProviderError` is the *classified* failure every adapter raises. The classification
  (:class:`AttemptOutcome`) and ``dispatched`` decide retries and fallback (ADR-0017).
* :class:`AttemptLog` collects one :class:`AttemptRecord` per provider call of one execution. The
  execution use case owns it, so attempts are known on every exit path, including deadline
  expiry and cancellation.
* :class:`UsageReport` keeps unknown usage (``None``) distinct from zero, everywhere.
"""

import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Protocol

from run_agentic.domain.json_types import JsonObject, thaw_json

PROVIDER_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
MODEL_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
PROVIDER_REQUEST_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")

KNOWN_PROVIDERS: Final = ("fake", "openai", "anthropic", "bedrock")
"""Provider adapters this build knows about. Operators enable a subset (settings)."""

MAX_ATTEMPTS_LIMIT: Final = 10
MICROS_PER_UNIT: Final = 1_000_000


def _require_utc(value: datetime, field_name: str) -> None:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        msg = f"{field_name} must be a timezone-aware UTC datetime."
        raise ValueError(msg)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# --- identities -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, order=True)
class ModelRef:
    """One route: a provider adapter and a provider-specific model identifier."""

    provider: str
    model: str

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str) or not PROVIDER_PATTERN.fullmatch(self.provider):
            msg = "provider has an invalid format."
            raise ValueError(msg)
        if not isinstance(self.model, str) or not MODEL_PATTERN.fullmatch(self.model):
            msg = "model has an invalid format."
            raise ValueError(msg)

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"


# --- usage and cost ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UsageReport:
    """Token usage of one provider call. ``None`` means *not reported*; it is never zero.

    Both counts are known or both are unknown: a half-reported usage is treated as unknown by
    the adapters, so totals are never silently understated.
    """

    input_tokens: int | None = None
    output_tokens: int | None = None

    def __post_init__(self) -> None:
        if (self.input_tokens is None) != (self.output_tokens is None):
            msg = "Token counts are either both known or both unknown."
            raise ValueError(msg)
        for value in (self.input_tokens, self.output_tokens):
            if value is not None and not _is_count(value):
                msg = "Token counts must be non-negative integers."
                raise ValueError(msg)

    @property
    def known(self) -> bool:
        return self.input_tokens is not None

    @classmethod
    def of(cls, input_tokens: object, output_tokens: object) -> "UsageReport":
        """Build from provider-reported values; anything missing or malformed becomes unknown."""
        if _is_count(input_tokens) and _is_count(output_tokens):
            return cls(input_tokens, output_tokens)  # type: ignore[arg-type]
        return cls()


UNKNOWN_USAGE: Final = UsageReport()


class UsageStatus(StrEnum):
    """How complete the usage of an execution is."""

    REPORTED = "reported"  # every dispatched attempt reported its usage
    PARTIAL = "partial"  # some dispatched attempts did not: totals are a lower bound
    UNKNOWN = "unknown"  # no dispatched attempt reported usage
    NONE = "none"  # nothing was dispatched to a provider


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """Operator-supplied price in micro-units of the table currency per one million tokens."""

    input_micros_per_million: int
    output_micros_per_million: int

    def __post_init__(self) -> None:
        if not (
            _is_count(self.input_micros_per_million) and _is_count(self.output_micros_per_million)
        ):
            msg = "Prices must be non-negative integers."
            raise ValueError(msg)

    def cost_micros(self, input_tokens: int, output_tokens: int) -> int:
        """Estimated cost, rounded up to the next micro-unit (never understated)."""
        numerator = (
            input_tokens * self.input_micros_per_million
            + output_tokens * self.output_micros_per_million
        )
        return -(-numerator // 1_000_000)


@dataclass(frozen=True, slots=True)
class PriceTable:
    """A versioned, operator-supplied price list. Costs computed from it are estimates."""

    table_id: str
    prices: Mapping[ModelRef, ModelPrice] = field(default_factory=dict)
    currency: str = "USD"

    def __post_init__(self) -> None:
        if not re.fullmatch(r"^[A-Za-z0-9._-]{1,64}$", self.table_id):
            msg = "table_id has an invalid format."
            raise ValueError(msg)
        if self.currency != "USD":
            msg = "Only USD price tables are supported."
            raise ValueError(msg)
        object.__setattr__(self, "prices", MappingProxyType(dict(self.prices)))

    def price(self, model: ModelRef) -> ModelPrice | None:
        return self.prices.get(model)


# --- provider port payloads -------------------------------------------------------------------


class FinishReason(StrEnum):
    """Why the model stopped, normalised across providers. Only COMPLETE can become a result."""

    COMPLETE = "complete"
    REFUSED = "refused"
    CONTENT_FILTERED = "content_filtered"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    """What an adapter can enforce. Checked at publish time."""

    strict_output: bool = True
    temperature: bool = True
    max_output_tokens: int = 4096


@dataclass(frozen=True, slots=True)
class LlmRequest:
    """One provider call. Text fields are confidential: never log or persist them."""

    model: ModelRef
    instructions: str
    input: JsonObject
    output_schema: JsonObject
    strict_output: bool
    max_output_tokens: int
    temperature: float | None
    timeout_seconds: float
    user_text: str | None = None
    """Rendered user message (M5). ``None``: the user message is ``input`` as JSON. Any string,
    including an empty one, replaces that JSON and ``input`` is not sent."""

    def user_message(self) -> str:
        """The exact text every adapter sends in the user role."""
        if self.user_text is not None:
            return self.user_text
        return json.dumps(thaw_json(self.input), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class LlmResponse:
    """A provider answer. ``text`` is confidential; the identifiers are opaque and loggable."""

    finish: FinishReason
    text: str | None
    usage: UsageReport = UNKNOWN_USAGE
    response_model: str | None = None
    provider_request_id: str | None = None


class AttemptOutcome(StrEnum):
    """Classified result of one attempt (see the error matrix in specification 004)."""

    SUCCEEDED = "succeeded"
    REFUSED = "refused"
    CONTENT_FILTERED = "content_filtered"
    INCOMPLETE = "incomplete"
    INVALID_OUTPUT = "invalid_output"
    AUTH_FAILED = "auth_failed"
    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"
    INPUT_TOO_LARGE = "input_too_large"
    OUTCOME_UNKNOWN = "outcome_unknown"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    NOT_DISPATCHED = "not_dispatched"
    IN_FLIGHT = "in_flight"
    """Durably announced before the provider call and not yet resolved. Only ever *read* from
    history of a running execution, or from a crash that left it unresolved; never a final state
    of a finalised execution (finalisation and reconciliation close it)."""


RETRYABLE_OUTCOMES: Final = frozenset({AttemptOutcome.RATE_LIMITED, AttemptOutcome.UNAVAILABLE})
"""Definitive rejections that did not process the request: retrying the same route is safe."""

FALLBACK_OUTCOMES: Final = frozenset(
    {AttemptOutcome.RATE_LIMITED, AttemptOutcome.QUOTA_EXHAUSTED, AttemptOutcome.UNAVAILABLE}
)
"""The route was not usable at all; another route may be tried (if the operator opted in)."""

FINISH_OUTCOMES: Final[Mapping[FinishReason, AttemptOutcome]] = MappingProxyType(
    {
        FinishReason.COMPLETE: AttemptOutcome.SUCCEEDED,
        FinishReason.REFUSED: AttemptOutcome.REFUSED,
        FinishReason.CONTENT_FILTERED: AttemptOutcome.CONTENT_FILTERED,
        FinishReason.INCOMPLETE: AttemptOutcome.INCOMPLETE,
    }
)


class LlmProviderError(Exception):
    """A classified provider failure raised by adapters (an internal signal, never an API error).

    The message is fixed text: provider error bodies may echo prompts and are never kept.
    ``dispatched`` is ``False`` only when the request certainly never left the process (for
    example a connection that could not be established).
    """

    def __init__(
        self,
        kind: AttemptOutcome,
        *,
        dispatched: bool,
        retry_after_seconds: float | None = None,
        usage: UsageReport = UNKNOWN_USAGE,
        provider_request_id: str | None = None,
        status_code: int | None = None,
    ) -> None:
        if kind in {AttemptOutcome.SUCCEEDED, AttemptOutcome.NOT_DISPATCHED}:
            msg = "A provider error cannot be a success or a pre-flight outcome."
            raise ValueError(msg)
        super().__init__(f"LLM provider call failed: {kind.value}.")
        self.kind = kind
        self.dispatched = dispatched
        self.retry_after_seconds = (
            retry_after_seconds
            if retry_after_seconds is not None
            and math.isfinite(retry_after_seconds)
            and retry_after_seconds >= 0
            else None
        )
        self.usage = usage
        self.provider_request_id = provider_request_id
        self.status_code = status_code


# --- attempts ---------------------------------------------------------------------------------


def safe_request_id(value: object) -> str | None:
    """Keep a provider request identifier only if it is a short opaque token."""
    if isinstance(value, str) and PROVIDER_REQUEST_ID_PATTERN.fullmatch(value):
        return value
    return None


def safe_model_name(value: object) -> str | None:
    if isinstance(value, str) and MODEL_PATTERN.fullmatch(value):
        return value
    return None


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    """One provider call (or one pre-flight refusal) of an execution. Never holds content.

    * ``dispatched`` is ``False`` only on **positive evidence** that the request never left the
      process (a pre-flight refusal, or a connection that could not be established). ``True``
      means *sent or possibly sent*; it is never inferred to be ``False`` from a missing response.
    * ``usage`` holds token counts **as reported by the provider** (``None`` = not reported).
      ``estimated_cost_micros`` is an **estimate** computed from those counts and the price table
      named by ``price_table_id``; both are present together, and only if usage is known.
    * ``duration_ms`` is ``None`` only while the attempt is ``in_flight``, or after a crash left it
      unresolved (``outcome_unknown``): a duration is never invented.
    """

    number: int
    model: ModelRef
    dispatched: bool
    outcome: AttemptOutcome
    started_at: datetime
    duration_ms: float | None
    usage: UsageReport = UNKNOWN_USAGE
    estimated_cost_micros: int | None = None
    error_code: str | None = None
    response_model: str | None = None
    provider_request_id: str | None = None
    price_table_id: str | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.number <= MAX_ATTEMPTS_LIMIT:
            msg = "Attempt number is out of range."
            raise ValueError(msg)
        _require_utc(self.started_at, "started_at")
        if self.duration_ms is not None and (
            not math.isfinite(self.duration_ms) or self.duration_ms < 0
        ):
            msg = "duration_ms must be a finite, non-negative number."
            raise ValueError(msg)
        if self.estimated_cost_micros is not None and not _is_count(self.estimated_cost_micros):
            msg = "estimated_cost_micros must be a non-negative integer."
            raise ValueError(msg)
        if (self.estimated_cost_micros is None) != (self.price_table_id is None):
            msg = "An estimated cost and its price table identifier come together."
            raise ValueError(msg)
        if self.estimated_cost_micros is not None and not self.usage.known:
            msg = "A cost is estimated from reported usage; unknown usage has no cost."
            raise ValueError(msg)
        if self.outcome is AttemptOutcome.IN_FLIGHT:
            if (
                not self.dispatched
                or self.duration_ms is not None
                or self.error_code is not None
                or self.usage.known
            ):
                msg = "An in-flight attempt is announced, has no result and may have been sent."
                raise ValueError(msg)
            return
        if self.duration_ms is None and self.outcome is not AttemptOutcome.OUTCOME_UNKNOWN:
            msg = "A resolved attempt needs a duration."
            raise ValueError(msg)
        if self.outcome is AttemptOutcome.NOT_DISPATCHED and self.dispatched:
            msg = "A not-dispatched attempt cannot be dispatched."
            raise ValueError(msg)
        if not self.dispatched and (self.usage.known or self.estimated_cost_micros):
            msg = "An attempt that was never dispatched has no usage or cost."
            raise ValueError(msg)
        if self.outcome is AttemptOutcome.SUCCEEDED:
            if not self.dispatched or self.error_code is not None:
                msg = "A succeeded attempt was dispatched and has no error code."
                raise ValueError(msg)
        elif self.error_code is None:
            msg = "An unsuccessful attempt needs an error code."
            raise ValueError(msg)


ERROR_ATTEMPT_INTERRUPTED: Final = "EXECUTION_INTERRUPTED"


def close_unresolved(
    attempts: tuple[AttemptRecord, ...], error_code: str = ERROR_ATTEMPT_INTERRUPTED
) -> tuple[AttemptRecord, ...]:
    """Resolve announced-but-unfinished attempts after a crash or an unrecorded finish.

    The call may or may not have reached the provider and may or may not have been billed, so each
    becomes ``outcome_unknown`` with ``dispatched`` kept ``True`` and usage unknown. Nothing is
    inferred from the missing response, and nothing is replayed.
    """
    return tuple(
        replace(a, outcome=AttemptOutcome.OUTCOME_UNKNOWN, duration_ms=None, error_code=error_code)
        if a.outcome is AttemptOutcome.IN_FLIGHT
        else a
        for a in attempts
    )


@dataclass(frozen=True, slots=True)
class ModelRunSummary:
    """What one execution did with models: route used, attempts, usage and estimated cost."""

    model: ModelRef
    response_model: str | None
    attempt_count: int
    fallback_used: bool
    usage: UsageReport
    usage_status: UsageStatus
    estimated_cost_micros: int | None
    price_table_id: str | None


def summarize_attempts(
    attempts: tuple[AttemptRecord, ...], price_table_id: str | None = None
) -> ModelRunSummary | None:
    """Aggregate attempts. Usage sums only reported values; cost is known only if every
    dispatched attempt has a cost (a partial sum is never presented as the cost)."""
    if not attempts:
        return None
    dispatched = [a for a in attempts if a.dispatched]
    known = [a.usage for a in dispatched if a.usage.known]
    if not dispatched:
        status = UsageStatus.NONE
    elif len(known) == len(dispatched):
        status = UsageStatus.REPORTED
    elif known:
        status = UsageStatus.PARTIAL
    else:
        status = UsageStatus.UNKNOWN
    usage = (
        UsageReport(
            sum(u.input_tokens or 0 for u in known), sum(u.output_tokens or 0 for u in known)
        )
        if known
        else UNKNOWN_USAGE
    )
    price_table_id = price_table_id or next(
        (a.price_table_id for a in attempts if a.price_table_id), None
    )
    costs = [a.estimated_cost_micros for a in dispatched]
    cost = sum(c for c in costs if c is not None) if dispatched and None not in costs else None
    succeeded = [a for a in attempts if a.outcome is AttemptOutcome.SUCCEEDED]
    final = succeeded[-1] if succeeded else attempts[-1]
    return ModelRunSummary(
        model=final.model,
        response_model=final.response_model,
        attempt_count=len(attempts),
        fallback_used=final.model != attempts[0].model,
        usage=usage,
        usage_status=status,
        estimated_cost_micros=cost,
        price_table_id=price_table_id if cost is not None else None,
    )


@dataclass(slots=True)
class _OpenAttempt:
    number: int
    model: ModelRef
    started_at: datetime
    started_monotonic: float


type AttemptAnnouncer = Callable[[int, ModelRef, datetime], Awaitable[None]]


class AttemptBudget(Protocol):
    """The share of a run's budget that one execution draws on."""

    def allows(self, worst_case_micros: int | None) -> bool: ...

    def reserve(self, number: int, worst_case_micros: int) -> None: ...

    def settle(self, record: "AttemptRecord") -> None: ...


class RunBudget:
    """Cost held by the model attempts of every execution of one supervisor run (M6).

    One entry per ``(execution_id, attempt_number)``: the worst case is reserved before dispatch,
    replaced by the estimate only when usage is known, and released only when the request
    certainly never left. One event loop, no threads.
    """

    def __init__(self, limit_micros: int) -> None:
        self.limit_micros = limit_micros
        self._held: dict[tuple[str, int], int] = {}

    @property
    def held_micros(self) -> int:
        return sum(self._held.values())

    @property
    def entries(self) -> Mapping[tuple[str, int], int]:
        return dict(self._held)

    def restore(self, entries: Mapping[tuple[str, int], int]) -> None:
        """Hold what earlier owners of a resumed run still hold (specification 006, section 10)."""
        self._held.update(entries)

    def for_execution(self, execution_id: str) -> "AttemptBudget":
        return _ExecutionShare(self, execution_id)


class _ExecutionShare:
    def __init__(self, run: RunBudget, execution_id: str) -> None:
        self._run = run
        self._execution_id = execution_id

    def allows(self, worst_case_micros: int | None) -> bool:
        run = self._run
        # A route without a price cannot be bounded, so it cannot be dispatched.
        return (
            worst_case_micros is not None
            and run.held_micros + worst_case_micros <= run.limit_micros
        )

    def reserve(self, number: int, worst_case_micros: int) -> None:
        self._run._held[(self._execution_id, number)] = worst_case_micros

    def settle(self, record: "AttemptRecord") -> None:
        key = (self._execution_id, record.number)
        if not record.dispatched:
            self._run._held.pop(key, None)
        elif record.estimated_cost_micros is not None:
            self._run._held[key] = record.estimated_cost_micros


class AttemptLog:
    """Append-only collector of the attempts of **one** execution (one event loop, no threads).

    The execution use case creates it and passes it in :class:`ExecutionContext`; the gateway
    records into it. Because the use case keeps a reference, attempts that were still in flight
    when the deadline expired or the caller cancelled can be closed with the right outcome
    (``close_open``), and their usage stays *unknown*: the call may have been billed.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        price_table_id: str | None = None,
    ) -> None:
        self._clock = clock
        self._monotonic = monotonic
        self._records: list[AttemptRecord] = []
        self._open: dict[int, _OpenAttempt] = {}
        self._next = 1
        self._announcer: AttemptAnnouncer | None = None
        self._budget: AttemptBudget | None = None
        self.price_table_id = price_table_id

    def set_budget(self, budget: AttemptBudget | None) -> None:
        """Install the run budget this execution shares (M6; the execution use case does this)."""
        self._budget = budget

    def budget_allows(self, worst_case_micros: int | None) -> bool:
        return self._budget is None or self._budget.allows(worst_case_micros)

    def reserve(self, number: int, worst_case_micros: int | None) -> None:
        """Hold the worst case of attempt ``number`` before it is dispatched."""
        if self._budget is not None and worst_case_micros is not None:
            self._budget.reserve(number, worst_case_micros)

    def set_announcer(self, announcer: "AttemptAnnouncer | None") -> None:
        """Install the durable "about to dispatch" hook (the execution use case does this)."""
        self._announcer = announcer

    async def announce_dispatch(self, number: int) -> None:
        """Make the attempt durable **before** the provider is called.

        Raises if it cannot be recorded; the gateway then does not dispatch (fail closed), exactly
        like the start record of an execution. Without an announcer this is a no-op.
        """
        if self._announcer is None:
            return
        attempt = self._open[number]
        await self._announcer(number, attempt.model, attempt.started_at)

    @property
    def count(self) -> int:
        return self._next - 1

    def begin(self, model: ModelRef) -> int:
        """Start an attempt immediately before dispatching it; returns its number."""
        if self._next > MAX_ATTEMPTS_LIMIT:
            msg = "Too many attempts for one execution."
            raise ValueError(msg)
        number = self._next
        self._next += 1
        self._open[number] = _OpenAttempt(number, model, self._clock(), self._monotonic())
        return number

    def finish(
        self,
        number: int,
        outcome: AttemptOutcome,
        *,
        error_code: str | None,
        dispatched: bool = True,
        usage: UsageReport = UNKNOWN_USAGE,
        estimated_cost_micros: int | None = None,
        response_model: str | None = None,
        provider_request_id: str | None = None,
    ) -> AttemptRecord:
        attempt = self._open.pop(number)
        record = AttemptRecord(
            number=number,
            model=attempt.model,
            dispatched=dispatched,
            outcome=outcome,
            started_at=attempt.started_at,
            duration_ms=round(max(0.0, self._monotonic() - attempt.started_monotonic) * 1000, 3),
            usage=usage if dispatched else UNKNOWN_USAGE,
            estimated_cost_micros=estimated_cost_micros if dispatched else None,
            error_code=error_code,
            response_model=response_model,
            provider_request_id=provider_request_id,
            price_table_id=(
                self.price_table_id if dispatched and estimated_cost_micros is not None else None
            ),
        )
        self._records.append(record)
        if self._budget is not None:  # the one place every attempt is resolved
            self._budget.settle(record)
        return record

    def not_dispatched(self, model: ModelRef, error_code: str) -> AttemptRecord:
        """Record a pre-flight refusal: nothing was sent to the provider."""
        number = self.begin(model)
        return self.finish(
            number, AttemptOutcome.NOT_DISPATCHED, error_code=error_code, dispatched=False
        )

    def reclassify_success(self, outcome: AttemptOutcome, error_code: str) -> None:
        """Downgrade the last SUCCEEDED attempt (e.g. its output failed RUN schema validation)."""
        for index in range(len(self._records) - 1, -1, -1):
            record = self._records[index]
            if record.outcome is AttemptOutcome.SUCCEEDED:
                self._records[index] = replace(record, outcome=outcome, error_code=error_code)
                return

    def close_open(self, outcome: AttemptOutcome, error_code: str) -> None:
        """Close attempts still in flight (deadline or cancellation): usage unknown."""
        for number in sorted(self._open):
            self.finish(number, outcome, error_code=error_code, dispatched=True)

    def records(self) -> tuple[AttemptRecord, ...]:
        return tuple(sorted(self._records, key=lambda r: r.number))

    def summary(self) -> ModelRunSummary | None:
        return summarize_attempts(self.records(), self.price_table_id)
