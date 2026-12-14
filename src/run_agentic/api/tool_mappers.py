"""Mapping between tool API schemas and domain objects."""

from run_agentic.api.schemas_tools import (
    ToolConfigRequest,
    ToolConfigResponse,
    ToolResponse,
    ToolVersionResponse,
)
from run_agentic.domain.json_types import thaw_json
from run_agentic.domain.tools import ToolConfig, ToolSummary, ToolVersion


def to_tool_config(config: ToolConfigRequest) -> ToolConfig:
    """Build the domain configuration; raises ``InvalidToolConfigurationError`` (422)."""
    return ToolConfig(
        display_name=config.display_name,
        description=config.description,
        input_schema=config.input_schema,  # type: ignore[arg-type]  # frozen in the domain
        output_schema=config.output_schema,  # type: ignore[arg-type]
        side_effect=config.side_effect,
        binding=config.binding,  # type: ignore[arg-type]
        requires_approval=config.requires_approval,
        timeout_seconds=config.timeout_seconds,
    )


def to_config_response(config: ToolConfig) -> ToolConfigResponse:
    return ToolConfigResponse(
        config_schema_version=config.config_schema_version,
        display_name=config.display_name,
        description=config.description,
        input_schema=thaw_json(config.input_schema),
        output_schema=thaw_json(config.output_schema),
        side_effect=config.side_effect,
        requires_approval=config.requires_approval,
        timeout_seconds=config.timeout_seconds,
        binding=thaw_json(config.binding),
    )


def to_version_response(version: ToolVersion) -> ToolVersionResponse:
    return ToolVersionResponse(
        version_id=version.version_id,
        tool_id=version.tool_id,
        number=version.number,
        status=version.status,
        revision=version.revision,
        config=to_config_response(version.config),
        created_at=version.created_at,
        updated_at=version.updated_at,
        published_at=version.published_at,
        archived_at=version.archived_at,
        contract_hash=version.contract_hash,
    )


def to_tool_response(summary: ToolSummary) -> ToolResponse:
    tool = summary.tool
    return ToolResponse(
        id=tool.tool_id,
        key=tool.key,
        kind=tool.kind,
        status=summary.status,
        display_name=summary.display_name,
        description=summary.description,
        default_version=summary.default_version,
        latest_version=summary.latest_version,
        revision=tool.revision,
        created_at=tool.created_at,
        updated_at=tool.updated_at,
        archived_at=tool.archived_at,
    )
