"""Pydantic API contracts for M2 agent management."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from run_agentic.domain.agent_registry import (
    MAX_DELEGATE_PINS,
    MAX_TOOL_PINS,
    AgentLifecycleStatus,
    AgentRole,
)
from run_agentic.domain.agents import ExecutionStatus
from run_agentic.domain.delegation import DelegationMode, DelegationOutcome
from run_agentic.domain.executions import ExecutionRecordStatus
from run_agentic.domain.runs import RunState
from run_agentic.domain.tools import InvocationOutcome, ToolKind


class _Strict(BaseModel):
    """Request models reject unknown fields so unimplemented settings are never silently ignored."""

    model_config = ConfigDict(extra="forbid")


class ExecutionConfigModel(_Strict):
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        description="Per-execution timeout; must not exceed the server's execution timeout.",
    )


class ToolPinModel(_Strict):
    """An exact tool version the agent may call. There is no ``latest``."""

    key: str = Field(examples=["add-numbers"])
    version: int = Field(examples=[1])


class DelegatePinModel(_Strict):
    """An exact agent version a supervisor may delegate to. There is no ``latest``."""

    key: str = Field(examples=["datapoint-lookup"])
    version: int = Field(examples=[1])


class AgentConfigRequest(_Strict):
    display_name: str = Field(min_length=1, max_length=100, examples=["Echo agent"])
    description: str = Field(default="", max_length=1000)
    input_schema: dict[str, Any] = Field(
        description="JSON Schema (2020-12 subset, root type 'object'). No references or patterns."
    )
    output_schema: dict[str, Any] = Field(description="JSON Schema for the agent output.")
    runtime_config: dict[str, Any] = Field(
        default_factory=dict, description="Runtime-specific configuration; see GET /runtimes."
    )
    execution: ExecutionConfigModel = Field(default_factory=ExecutionConfigModel)
    tools: list[ToolPinModel] = Field(
        default_factory=list,
        max_length=MAX_TOOL_PINS,
        description=(
            "`python` agents only: exact published tool versions the handler may call, at most "
            "one per key. Eligibility is checked at publication."
        ),
    )
    delegates: list[DelegatePinModel] = Field(
        default_factory=list,
        max_length=MAX_DELEGATE_PINS,
        description=(
            "Supervisors only: exact published specialist or supervisor versions it may delegate "
            "to, at most one per key. Eligibility is checked at publication."
        ),
    )


class RegisterAgentRequest(_Strict):
    key: str = Field(
        pattern=r"^[a-z][a-z0-9-]{1,62}$",
        description="Unique, immutable, URL-safe agent key.",
        examples=["echo-agent"],
    )
    runtime_type: str = Field(examples=["python"], description="One of GET /runtimes.")
    role: AgentRole = Field(
        default=AgentRole.STANDALONE,
        description="A 'supervisor' needs delegates and the 'workflow' or 'python' runtime.",
    )
    config: AgentConfigRequest


class UpdateDraftRequest(_Strict):
    expected_revision: int = Field(ge=1, description="Version revision last seen by the client.")
    config: AgentConfigRequest


class VersionRevisionRequest(_Strict):
    expected_revision: int = Field(ge=1, description="Version revision last seen by the client.")


class CreateDraftRequest(_Strict):
    expected_agent_revision: int = Field(
        ge=1, description="Agent revision last seen by the client."
    )
    base_version: int | None = Field(
        default=None, ge=1, description="Defaults to the latest version."
    )


class ArchiveAgentRequest(_Strict):
    expected_agent_revision: int = Field(ge=1)


class ExecuteAgentRequest(_Strict):
    input: dict[str, Any] = Field(description="Structured input; validated against input_schema.")
    version: int | None = Field(
        default=None,
        ge=1,
        description="Explicit published version; defaults to the highest published.",
    )


class ExecutionConfigResponse(BaseModel):
    timeout_seconds: float | None


class AgentConfigResponse(BaseModel):
    config_schema_version: int
    display_name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    runtime_config: dict[str, Any]
    execution: ExecutionConfigResponse
    tools: list[ToolPinModel] = Field(default_factory=list)
    delegates: list[DelegatePinModel] = Field(default_factory=list)


class VersionResponse(BaseModel):
    version_id: UUID
    agent_id: UUID
    number: int
    status: AgentLifecycleStatus
    revision: int = Field(description="Send as expected_revision when updating this version.")
    config: AgentConfigResponse
    created_at: datetime
    updated_at: datetime
    published_at: datetime | None
    archived_at: datetime | None


class AgentResponse(BaseModel):
    id: UUID
    key: str
    runtime_type: str
    role: AgentRole
    status: AgentLifecycleStatus
    display_name: str
    description: str
    default_version: int | None = Field(description="Version executed when none is requested.")
    latest_version: int
    revision: int = Field(
        description="Send as expected_agent_revision when creating drafts/archiving."
    )
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None


class RegisterAgentResponse(BaseModel):
    agent: AgentResponse
    version: VersionResponse


class AgentListResponse(BaseModel):
    items: list[AgentResponse]
    total: int
    limit: int
    offset: int


class VersionListResponse(BaseModel):
    items: list[VersionResponse]


class ArchiveAgentResponse(BaseModel):
    agent: AgentResponse
    versions: list[VersionResponse]


class ModelInfo(BaseModel):
    """The model that produced the result (or, on failure, the last one attempted)."""

    provider: str
    name: str = Field(description="Model requested by the published configuration.")
    response_model: str | None = Field(
        description="Model identifier reported by the provider, when it reports one."
    )
    fallback_used: bool


class CostInfo(BaseModel):
    estimated_usd: str = Field(
        description="Estimate from the server's price table, not an invoice."
    )
    price_table: str


class PromptReferenceInfo(BaseModel):
    """The exact prompt version the executed agent version pins (never its text or constants)."""

    key: str
    version: int


class ToolCallResponse(BaseModel):
    """One tool call or refusal. Never contains an argument, a result or a message."""

    sequence: int
    tool_key: str
    tool_version: int | None = Field(
        description="Pinned version; `null` when the key is not pinned."
    )
    kind: ToolKind | None
    outcome: InvocationOutcome | None = Field(description="`null` while the call is in flight.")
    dispatched: bool = Field(
        description="`false` only when the tool was certainly not called (refused beforehand)."
    )
    error_code: str | None
    duration_ms: float | None
    argument_bytes: int | None
    result_bytes: int | None


class DelegationResponse(BaseModel):
    """One delegation of a supervisor execution. Never contains an input or an output."""

    sequence: int = Field(description="Call order within the parent, from 1.")
    step: str | None = Field(description="Workflow step; `null` for a Python supervisor.")
    agent_key: str
    version: int | None = Field(description="Pinned version; `null` if the key was not pinned.")
    child_execution_id: UUID | None = Field(
        description="`null` when the delegation was refused: no child exists."
    )
    dispatched: bool = Field(
        description=(
            "`true` once the delegate's handler may have run. It does not say that anything was "
            "sent outside the server; the child's attempts and tool calls do."
        )
    )
    outcome: DelegationOutcome | None = Field(description="`null` while unresolved.")
    error_code: str | None
    created_at: datetime
    completed_at: datetime | None
    mode: DelegationMode = Field(
        default=DelegationMode.FORWARD,
        description="`compensation` for the delegation that undoes a successful step.",
    )
    attempt: int = Field(
        default=1, description="1 for the original delegation; 2 and 3 are retries of it."
    )
    retry_of: int | None = Field(
        default=None,
        description=(
            "`sequence` of the attempt this one retries. A retry exists only where RUN had "
            "positive evidence that the previous attempt never started its handler."
        ),
    )
    compensates: int | None = Field(
        default=None, description="`sequence` of the forward delegation a compensation undoes."
    )
    compensates_execution_id: UUID | None = Field(
        default=None,
        description=(
            "The execution that holds that forward delegation, when it is not this one: after a "
            "resume, a compensation undoes a step an earlier execution of the same run completed."
        ),
    )


class RunInfo(BaseModel):
    """The resumable run a `workflow` supervisor execution belongs to. Metadata only: the
    checkpoints behind it are never returned."""

    run_id: UUID = Field(description="The first execution of the run; stable across resumes.")
    state: RunState = Field(
        description=(
            "`running`; `suspended` (resumable); `blocked` (a started step has no confirmed "
            "success: final); `completed`; `failed`; `expired`."
        )
    )
    ordinal: int = Field(description="1 for the original execution, then one more per resume.")
    resumed_from: UUID | None = Field(
        description="The execution this one continued; `null` for the original."
    )
    reused_steps: list[str] | None = Field(
        default=None,
        description=(
            "Resume responses only: the steps that succeeded earlier and were not run again."
        ),
    )


class DuplicateExecutionResponse(BaseModel):
    """The answer to a repeated `Idempotency-Key` request: nothing was started. History holds no
    output, so none is returned; read the execution for its status."""

    execution_id: UUID = Field(description="The first execution that used this key.")
    status: ExecutionRecordStatus | None = Field(
        description="Its status now (`running` while it is still running)."
    )
    run: RunInfo | None = None
    duplicate: Literal[True] = True


class AgentExecuteResponse(BaseModel):
    execution_id: str
    correlation_id: str
    agent_id: UUID
    agent_key: str
    version: int
    version_id: UUID
    status: ExecutionStatus
    output: dict[str, Any]
    duration_ms: float
    usage: dict[str, int] | None = Field(
        description=(
            "Token usage. `null` only for LLM agents whose provider did not report usage: "
            "unknown usage is never shown as zero."
        )
    )
    usage_status: Literal["reported", "partial", "unknown", "none"] | None = Field(
        default=None, description="LLM agents only: how complete `usage` is."
    )
    model: ModelInfo | None = Field(default=None, description="LLM agents only.")
    attempt_count: int | None = Field(default=None, description="LLM agents only.")
    cost: CostInfo | None = Field(
        default=None, description="LLM agents only; `null` when usage or a price is unknown."
    )
    prompt: PromptReferenceInfo | None = Field(
        default=None,
        description="Pinned prompt key and version; `null` for agents with inline instructions.",
    )
    delegations: list[DelegationResponse] | None = Field(
        default=None,
        description="Supervisors only: what was delegated or refused, in call order.",
    )
    tool_calls: list[ToolCallResponse] | None = Field(
        default=None,
        description="Tool calls and refusals of this run; `null` when there were none.",
    )
    run: RunInfo | None = Field(
        default=None, description="`workflow` supervisors only: the resumable run and its state."
    )


class RuntimeInfo(BaseModel):
    type: str
    description: str
    runtime_config_schema: dict[str, Any]
    details: dict[str, Any]


class RuntimesResponse(BaseModel):
    items: list[RuntimeInfo]
    supported_roles: list[AgentRole]


SortOption = Literal["key", "-key", "created_at", "-created_at", "updated_at", "-updated_at"]
