"""Pure domain models for agent definitions, inputs and results (no framework imports)."""

import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType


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
    """Input handed to an agent runtime."""

    message: str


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
    """Result returned by an agent runtime."""

    output: str
    status: ExecutionStatus = ExecutionStatus.COMPLETED
    usage: TokenUsage = field(default_factory=TokenUsage)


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

    @classmethod
    def create(
        cls,
        *,
        correlation_id: str,
        timeout_seconds: float,
        metadata: Mapping[str, str] | None = None,
    ) -> "ExecutionContext":
        return cls(
            execution_id=str(uuid.uuid4()),
            correlation_id=correlation_id,
            deadline=time.monotonic() + timeout_seconds,
            metadata=MappingProxyType(dict(metadata or {})),
        )

    def remaining_seconds(self) -> float:
        """Seconds left before the deadline (never negative)."""
        return max(0.0, self.deadline - time.monotonic())
