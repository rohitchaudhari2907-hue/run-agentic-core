"""Pure domain models for agent definitions, inputs and results (no framework imports)."""

import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

from run_agentic.domain.json_types import JsonObject, freeze_json_object
from run_agentic.domain.llm import AttemptLog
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
class ExecutionContext:
    """Immutable, per-execution context. One instance is created for each execution.

    ``execution_id`` is generated independently of ``correlation_id`` (which identifies the
    inbound request). ``deadline`` is a ``time.monotonic()`` timestamp. Future capabilities
    (tenant, parent execution, shared state, budgets) will be added as new optional fields.
    """

    execution_id: str
    correlation_id: str
    deadline: float
    metadata: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    attempts: AttemptLog | None = field(default=None, compare=False)
    """M4: collector for model attempts, owned by the execution use case (``None`` elsewhere)."""
    tools: ToolCaller | None = field(default=None, compare=False)
    """M5: the tools this execution may call, owned and closed by the execution use case."""

    @classmethod
    def create(
        cls,
        *,
        correlation_id: str,
        timeout_seconds: float,
        metadata: Mapping[str, str] | None = None,
        attempts: AttemptLog | None = None,
    ) -> "ExecutionContext":
        return cls(
            execution_id=str(uuid.uuid4()),
            correlation_id=correlation_id,
            deadline=time.monotonic() + timeout_seconds,
            metadata=MappingProxyType(dict(metadata or {})),
            attempts=attempts,
        )

    def remaining_seconds(self) -> float:
        """Seconds left before the deadline (never negative)."""
        return max(0.0, self.deadline - time.monotonic())
