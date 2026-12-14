"""Pydantic API contracts for the M5 Prompt Registry."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr

from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.prompts import VariableType


class _Strict(BaseModel):
    """Request models reject unknown fields so unimplemented settings are never silently ignored."""

    model_config = ConfigDict(extra="forbid")


class PromptVariableModel(_Strict):
    name: str = Field(max_length=32, examples=["tone"], description="Placeholder name: {{name}}.")
    type: VariableType = VariableType.STRING
    required: bool = Field(default=True, description="A required variable has no default.")
    default: StrictBool | StrictInt | StrictFloat | StrictStr | None = Field(
        default=None, description="Required for an optional variable; forbidden otherwise."
    )
    max_length: int | None = Field(
        default=None, ge=1, description="Maximum characters of a string value."
    )


class PromptConfigRequest(_Strict):
    display_name: str = Field(min_length=1, max_length=100, examples=["Refund policy"])
    description: str = Field(default="", max_length=1000)
    system: str = Field(
        max_length=20_000,
        description="System template. Placeholders are {{name}} for declared variables.",
        examples=["You are a {{tone}} refund assistant."],
    )
    user_template: str | None = Field(
        default=None,
        max_length=20_000,
        description="Optional user template (used by agents from M5 Phase 3).",
    )
    variables: list[PromptVariableModel] = Field(default_factory=list, max_length=64)


class RegisterPromptRequest(_Strict):
    key: str = Field(
        pattern=r"^[a-z][a-z0-9-]{1,62}$",
        description="Unique, immutable, URL-safe prompt key.",
        examples=["refund-policy"],
    )
    config: PromptConfigRequest


class UpdatePromptDraftRequest(_Strict):
    expected_revision: int = Field(ge=1, description="Version revision last seen by the client.")
    config: PromptConfigRequest


class PromptVersionRevisionRequest(_Strict):
    expected_revision: int = Field(ge=1, description="Version revision last seen by the client.")


class CreatePromptDraftRequest(_Strict):
    expected_prompt_revision: int = Field(
        ge=1, description="Prompt revision last seen by the client."
    )
    base_version: int | None = Field(
        default=None, ge=1, description="Defaults to the latest version."
    )


class ArchivePromptRequest(_Strict):
    expected_prompt_revision: int = Field(ge=1)


class RenderPromptRequest(_Strict):
    variables: dict[str, Any] = Field(
        default_factory=dict,
        description="Values for the declared variables (string, integer, number or boolean).",
        examples=[{"tone": "formal"}],
    )


class PromptVariableResponse(BaseModel):
    name: str
    type: VariableType
    required: bool
    default: bool | int | float | str | None
    max_length: int | None


class PromptConfigResponse(BaseModel):
    config_schema_version: int
    display_name: str
    description: str
    system: str
    user_template: str | None
    variables: list[PromptVariableResponse]


class PromptVersionResponse(BaseModel):
    version_id: UUID
    prompt_id: UUID
    number: int
    status: AgentLifecycleStatus
    revision: int = Field(description="Send as expected_revision when updating this version.")
    config: PromptConfigResponse
    created_at: datetime
    updated_at: datetime
    published_at: datetime | None
    archived_at: datetime | None


class PromptResponse(BaseModel):
    id: UUID
    key: str
    status: AgentLifecycleStatus
    display_name: str
    description: str
    default_version: int | None = Field(description="Highest published version, if any.")
    latest_version: int
    revision: int = Field(
        description="Send as expected_prompt_revision when creating drafts/archiving."
    )
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None


class RegisterPromptResponse(BaseModel):
    prompt: PromptResponse
    version: PromptVersionResponse


class PromptListResponse(BaseModel):
    items: list[PromptResponse]
    total: int
    limit: int
    offset: int


class PromptVersionListResponse(BaseModel):
    items: list[PromptVersionResponse]


class ArchivePromptResponse(BaseModel):
    prompt: PromptResponse
    versions: list[PromptVersionResponse]


class RenderPromptResponse(BaseModel):
    prompt_id: UUID
    version: int
    system: str
    user_text: str | None
    system_chars: int
    user_chars: int | None
    variables_used: list[str]
    max_rendered_chars: int
