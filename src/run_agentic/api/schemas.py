"""Pydantic API contracts (request, response and error models)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from run_agentic.domain.agents import ExecutionStatus


class HealthResponse(BaseModel):
    """Liveness probe response."""

    status: Literal["ok"] = "ok"
    service: str = Field(examples=["run-agentic-core"])
    version: str = Field(examples=["0.1.0"])
    environment: str = Field(examples=["local"])


class MockExecuteRequest(BaseModel):
    """Input for the mock agent."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    message: str = Field(
        min_length=1,
        description=(
            "Text for the agent to process. Leading/trailing whitespace is stripped. The maximum "
            "length is configured with RUN_AGENTIC_MAX_INPUT_CHARS (default 4000)."
        ),
        examples=["Hello, agent!"],
    )


class UsageModel(BaseModel):
    """Token usage for the execution."""

    input_tokens: int
    output_tokens: int
    total_tokens: int


class MockExecuteResponse(BaseModel):
    """Structured result of a mock agent execution."""

    execution_id: str = Field(description="Unique ID of this execution.")
    correlation_id: str = Field(description="ID of the request; echoes X-Correlation-ID.")
    agent_id: str
    agent_version: str
    status: ExecutionStatus
    output: str
    duration_ms: float
    usage: UsageModel


class ErrorDetail(BaseModel):
    """One validation problem. Never contains the submitted value."""

    loc: list[str | int]
    msg: str
    type: str


class ErrorBody(BaseModel):
    code: str = Field(examples=["VALIDATION_ERROR"])
    message: str
    correlation_id: str
    details: list[ErrorDetail] | None = None


class ErrorResponse(BaseModel):
    """Standard error envelope returned for every non-2xx response."""

    error: ErrorBody
