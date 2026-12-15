"""Pydantic API contracts for execution history and readiness.

Responses never contain inputs, outputs, prompts, schemas, stack traces or deadlines: only the
identifiers, exact version, runtime type, status, timing, token counts and a stable error code.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from run_agentic.api.schemas import UsageModel
from run_agentic.api.schemas_agents import (
    CostInfo,
    DelegationResponse,
    ModelInfo,
    RunInfo,
    ToolCallResponse,
)
from run_agentic.domain.executions import ExecutionRecordStatus
from run_agentic.domain.llm import AttemptOutcome


class AttemptResponse(BaseModel):
    """One model call of an LLM execution. Never contains a prompt, an input, an output, a refusal
    text or a provider error message."""

    number: int
    provider: str
    model: str = Field(description="Model requested by the published configuration.")
    response_model: str | None = Field(description="Model the provider reported, when it did.")
    dispatched: bool = Field(
        description=(
            "`false` only when the request certainly never left the server (for example a "
            "pre-flight refusal). `true` means sent or possibly sent: it is never inferred to be "
            "`false` from a missing response."
        )
    )
    outcome: AttemptOutcome = Field(
        description="`in_flight` while running; `outcome_unknown` if it was never resolved."
    )
    started_at: datetime
    duration_ms: float | None = Field(description="`null` while in flight or after a crash.")
    usage: UsageModel | None = Field(
        description="Token counts as the provider reported them; `null` = not reported (not zero)."
    )
    estimated_cost: CostInfo | None = Field(
        description=(
            "An estimate from the server's price table; `null` when usage or price is unknown."
        )
    )
    error_code: str | None
    provider_request_id: str | None


class ParentResponse(BaseModel):
    """The delegation that created a child execution."""

    execution_id: UUID
    sequence: int
    depth: int = Field(description="1 for a child of the root execution.")


class ExecutionResponse(BaseModel):
    execution_id: UUID
    correlation_id: str
    agent_id: UUID
    agent_key: str
    version: int = Field(description="Agent version number that ran.")
    version_id: UUID
    runtime_type: str
    status: ExecutionRecordStatus = Field(
        description=(
            "`interrupted` means the outcome is unknown (the process stopped or the terminal "
            "write failed); the agent is never re-run automatically."
        )
    )
    started_at: datetime
    completed_at: datetime | None
    duration_ms: float | None
    usage: UsageModel | None = Field(
        description=(
            "Token counts. For LLM executions: the sum of what the provider reported across "
            "attempts (a lower bound when `usage_status` is `partial`), also on failed runs; "
            "`null` = unknown, never zero."
        )
    )
    error_code: str | None
    usage_status: Literal["reported", "partial", "unknown", "none"] | None = Field(
        default=None, description="LLM executions only; `null` for mock and Python agents."
    )
    model: ModelInfo | None = Field(
        default=None,
        description="LLM executions only: the model that produced the result or was tried last.",
    )
    attempt_count: int | None = None
    cost: CostInfo | None = Field(
        default=None, description="LLM executions only; `null` when usage or a price is unknown."
    )
    attempts: list[AttemptResponse] | None = Field(
        default=None,
        description=(
            "Ordered attempts. Present only on `GET /executions/{id}` and only for LLM "
            "executions; absent in list responses."
        ),
    )
    tool_calls: list[ToolCallResponse] | None = Field(
        default=None,
        description=(
            "Ordered tool calls and refusals. Present only on `GET /executions/{id}` and only "
            "when there were any."
        ),
    )
    parent: ParentResponse | None = Field(
        default=None, description="Delegated executions only; `null` for a root execution."
    )
    delegations: list[DelegationResponse] | None = Field(
        default=None,
        description=(
            "What a supervisor delegated or was refused, in call order. Present only on "
            "`GET /executions/{id}` and only when there were any."
        ),
    )
    run: RunInfo | None = Field(
        default=None,
        description=(
            "Root executions of a `workflow` supervisor only (`GET /executions/{id}` only): the "
            "resumable run this execution belongs to."
        ),
    )


class ExecutionListResponse(BaseModel):
    items: list[ExecutionResponse]
    total: int
    limit: int
    offset: int


class ReadinessResponse(BaseModel):
    status: Literal["ready"] = "ready"
    checks: dict[str, str] = Field(
        description="Fixed-vocabulary status per dependency (`ok`, `not_applicable`)."
    )
