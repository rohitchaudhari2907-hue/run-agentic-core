"""Pure domain models for agent definitions, inputs and results (no framework imports)."""

import asyncio
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import NoReturn, Protocol
from uuid import UUID

from run_agentic.domain.errors import RunAgenticError
from run_agentic.domain.json_types import JsonObject, freeze_json_object
from run_agentic.domain.llm import AttemptLog, RunBudget
from run_agentic.domain.tools import ToolCaller


class ExecutionStatus(StrEnum):
    """Outcome of an agent execution. Failures are raised as domain errors, not statuses."""

    COMPLETED = "completed"


@dataclass(frozen=True, slots=True)
class AgentDefinition:
    """Identity and version of an agent."""

    id: str
    name: str
    version: str
    description: str


@dataclass(frozen=True, slots=True)
class AgentInput:
    """Input handed to an agent runtime.

    Exactly one representation must be provided: the legacy M1 text ``message`` or the
    structured JSON object ``data`` (deeply frozen on construction). Supplying both or neither
    is rejected so that an execution can never silently run without its required input.
    """

    message: str | None = None
    data: JsonObject | None = None

    def __post_init__(self) -> None:
        if (self.message is None) == (self.data is None):
            msg = "AgentInput requires exactly one of 'message' or 'data'."
            raise ValueError(msg)
        if self.data is not None:
            object.__setattr__(self, "data", freeze_json_object(self.data))


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Token accounting for one execution."""

    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True, slots=True)
class AgentResult:
    """Result returned by an agent runtime.

    Exactly one of the legacy text ``output`` (M1) or the structured JSON object ``data`` must be
    provided. Structured data is deeply frozen on construction; non-JSON data raises
    :class:`~run_agentic.domain.json_types.JsonValueError`.
    """

    output: str | None = None
    status: ExecutionStatus = ExecutionStatus.COMPLETED
    usage: TokenUsage = field(default_factory=TokenUsage)
    data: JsonObject | None = None

    def __post_init__(self) -> None:
        if (self.output is None) == (self.data is None):
            msg = "AgentResult requires exactly one of 'output' or 'data'."
            raise ValueError(msg)
        if self.data is not None:
            object.__setattr__(self, "data", freeze_json_object(self.data))


@dataclass(frozen=True, slots=True)
class ParentLink:
    """Where a delegated execution came from."""

    execution_id: UUID
    sequence: int
    depth: int


@dataclass(frozen=True, slots=True)
class RunScope:
    """The resumable run an execution tree belongs to (specification 006, section 8)."""

    run_id: UUID
    fencing: int
    """Held by the run's current owner; every owner write is conditional on it."""
    reused: Mapping[str, JsonObject] = field(default_factory=dict, repr=False)
    """Outputs of steps that succeeded under an earlier owner: those steps are not run again."""
    earlier: "Sequence[DelegationView]" = field(default=(), repr=False)
    """The delegation records of the run's earlier owners, oldest first (never payloads). A
    compensation after a resume names the forward record of a reused step from here."""


@dataclass(slots=True)
class RunTree:
    """Limits and counters shared by every execution of one supervisor run (M6). Mutable, and
    used by one event loop only."""

    max_depth: int
    max_delegations: int
    max_parallel: int
    budget: RunBudget | None = None
    run: RunScope | None = None
    delegations: int = 0
    """Children created so far, anywhere in the tree."""
    active_work: int = 0
    """Delegates doing work now. A supervisor waiting for its children holds no slot."""
    peak_work: int = 0
    """The most ``active_work`` ever reached; the cap must never be exceeded."""
    slots: asyncio.Semaphore = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.slots = asyncio.Semaphore(self.max_parallel)

    def work_started(self) -> None:
        self.active_work += 1
        self.peak_work = max(self.peak_work, self.active_work)

    def work_ended(self) -> None:
        self.active_work -= 1
        self.slots.release()


class DelegationView(Protocol):
    """The part of a stored delegation record a supervisor may read (see ``DelegationRecord``)."""

    @property
    def parent_execution_id(self) -> UUID: ...
    @property
    def sequence(self) -> int: ...
    @property
    def compensates(self) -> int | None: ...
    @property
    def compensates_execution_id(self) -> UUID | None: ...
    @property
    def step(self) -> str | None: ...
    @property
    def attempt(self) -> int: ...
    @property
    def mode(self) -> StrEnum: ...
    @property
    def outcome(self) -> StrEnum | None: ...


class AgentCaller(Protocol):
    """How a supervisor execution delegates. It is closed when that execution ends."""

    async def invoke(
        self,
        key: str,
        arguments: Mapping[str, object],
        *,
        step: str | None = None,
        max_attempts: int = 1,
    ) -> JsonObject:
        """Run the pinned version of ``key`` and return its validated output (untrusted data).

        ``max_attempts`` above 1 allows a retry of a delegation whose handler provably never
        started (workflow steps only; never of anything that may have been delivered)."""
        ...

    async def compensate(
        self,
        key: str,
        arguments: Mapping[str, object],
        *,
        step: str,
        compensates: int,
        compensates_execution_id: UUID | None = None,
    ) -> JsonObject:
        """Run the compensation of the successful step ``step`` (forward delegation
        ``compensates``, under ``compensates_execution_id`` when an earlier owner of the run
        completed it): once, never retried."""
        ...

    async def delegations(self) -> "Sequence[DelegationView]":
        """The delegation records of this execution, as stored."""
        ...

    async def refuse(
        self,
        key: str,
        error: RunAgenticError,
        *,
        step: str | None = None,
        compensates: int | None = None,
        compensates_execution_id: UUID | None = None,
    ) -> NoReturn:
        """Record a delegation that cannot be dispatched and raise ``error``. ``compensates``
        marks the record as the refused compensation of that forward delegation."""
        ...

    async def close(self) -> None:
        """Stop accepting delegations and cancel any that are still running."""
        ...


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Immutable, per-execution context. One instance is created for each execution.

    ``execution_id`` is generated independently of ``correlation_id`` (which identifies the
    inbound request; children of a supervisor inherit it). ``deadline`` is a
    ``time.monotonic()`` timestamp. Future capabilities (tenant, shared state) will be added as
    new optional fields.
    """

    execution_id: str
    correlation_id: str
    deadline: float
    metadata: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    attempts: AttemptLog | None = field(default=None, compare=False)
    """M4: collector for model attempts, owned by the execution use case (``None`` elsewhere)."""
    tools: ToolCaller | None = field(default=None, compare=False)
    """M5: the tools this execution may call, owned and closed by the execution use case."""
    parent: ParentLink | None = None
    """M6: set on a delegated execution."""
    call_stack: tuple[str, ...] = ()
    """M6: agent keys from the root execution down to this one."""
    tree: RunTree | None = field(default=None, compare=False)
    """M6: set for every execution of a supervisor run."""
    agents: AgentCaller | None = field(default=None, compare=False)
    """M6: the delegates of a supervisor execution (``None`` for every other agent)."""

    @classmethod
    def create(
        cls,
        *,
        correlation_id: str,
        timeout_seconds: float,
        metadata: Mapping[str, str] | None = None,
        attempts: AttemptLog | None = None,
        execution_id: UUID | None = None,
        parent: ParentLink | None = None,
        call_stack: tuple[str, ...] = (),
        tree: RunTree | None = None,
    ) -> "ExecutionContext":
        return cls(
            execution_id=str(execution_id or uuid.uuid4()),
            correlation_id=correlation_id,
            deadline=time.monotonic() + timeout_seconds,
            metadata=MappingProxyType(dict(metadata or {})),
            attempts=attempts,
            parent=parent,
            call_stack=call_stack,
            tree=tree,
        )

    def remaining_seconds(self) -> float:
        """Seconds left before the deadline (never negative)."""
        return max(0.0, self.deadline - time.monotonic())
