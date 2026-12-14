"""Pydantic API contracts for the M5 Tool Registry."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt

from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.tools import SideEffect, ToolKind


class _Strict(BaseModel):
    """Request models reject unknown fields so unimplemented settings are never silently ignored."""

    model_config = ConfigDict(extra="forbid")


class ToolConfigRequest(_Strict):
    display_name: str = Field(min_length=1, max_length=100, examples=["Add numbers"])
    description: str = Field(default="", max_length=1000)
    input_schema: dict[str, Any] = Field(
        description="JSON Schema of the arguments (an object).",
        examples=[
            {
                "type": "object",
                "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                "required": ["a", "b"],
                "additionalProperties": False,
            }
        ],
    )
    output_schema: dict[str, Any] = Field(description="JSON Schema of the result.")
    side_effect: SideEffect
    requires_approval: StrictBool = Field(
        default=False, description="Approval is not available yet: every call is refused."
    )
    timeout_seconds: StrictInt | StrictFloat | None = Field(default=None, gt=0, le=300)
    binding: dict[str, Any] = Field(
        description="For python: {'handler': <registered key>}. Never a URL or secret.",
        examples=[{"handler": "add-numbers"}],
    )


class RegisterToolRequest(_Strict):
    key: str = Field(
        pattern=r"^[a-z][a-z0-9-]{1,62}$",
        description="Unique, immutable, URL-safe tool key.",
        examples=["add-numbers"],
    )
    kind: ToolKind = Field(description="Immutable. Only `python` is implemented so far.")
    config: ToolConfigRequest


class UpdateToolDraftRequest(_Strict):
    expected_revision: int = Field(ge=1, description="Version revision last seen by the client.")
    config: ToolConfigRequest


class ToolVersionRevisionRequest(_Strict):
    expected_revision: int = Field(ge=1, description="Version revision last seen by the client.")


class CreateToolDraftRequest(_Strict):
    expected_tool_revision: int = Field(ge=1, description="Tool revision last seen by the client.")
    base_version: int | None = Field(
        default=None, ge=1, description="Defaults to the latest version."
    )


class ArchiveToolRequest(_Strict):
    expected_tool_revision: int = Field(ge=1)


class ToolConfigResponse(BaseModel):
    config_schema_version: int
    display_name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    side_effect: SideEffect
    requires_approval: bool
    timeout_seconds: float | None
    binding: dict[str, Any]


class ToolVersionResponse(BaseModel):
    version_id: UUID
    tool_id: UUID
    number: int
    status: AgentLifecycleStatus
    revision: int = Field(description="Send as expected_revision when updating this version.")
    config: ToolConfigResponse
    created_at: datetime
    updated_at: datetime
    published_at: datetime | None
    archived_at: datetime | None
    contract_hash: str | None = Field(
        default=None,
        description="MCP only: SHA-256 of the contract the server advertised at publication.",
    )


class ToolResponse(BaseModel):
    id: UUID
    key: str
    kind: ToolKind
    status: AgentLifecycleStatus
    display_name: str
    description: str
    default_version: int | None = Field(description="Highest published version, if any.")
    latest_version: int
    revision: int = Field(
        description="Send as expected_tool_revision when creating drafts/archiving."
    )
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None


class RegisterToolResponse(BaseModel):
    tool: ToolResponse
    version: ToolVersionResponse


class ToolListResponse(BaseModel):
    items: list[ToolResponse]
    total: int
    limit: int
    offset: int


class ToolVersionListResponse(BaseModel):
    items: list[ToolVersionResponse]


class ArchiveToolResponse(BaseModel):
    tool: ToolResponse
    versions: list[ToolVersionResponse]


class ToolKindsResponse(BaseModel):
    enabled_kinds: list[ToolKind] = Field(description="Kinds the operator allows to execute.")
    implemented_kinds: list[ToolKind] = Field(description="Kinds this build can register.")
    python_handlers: list[str] = Field(description="Keys registered by the host application.")
    connections: list[str] = Field(
        description="Names of the operator's connections; never addresses."
    )
