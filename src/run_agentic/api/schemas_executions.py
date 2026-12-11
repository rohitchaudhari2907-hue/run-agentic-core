"""Pydantic API contracts for execution history and readiness.

Responses never contain inputs, outputs, prompts, schemas, stack traces or deadlines: only the
identifiers, exact version, runtime type, status, timing, token counts and a stable error code.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from run_agentic.api.schemas import UsageModel
from run_agentic.domain.executions import ExecutionRecordStatus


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
    usage: UsageModel | None
    error_code: str | None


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
