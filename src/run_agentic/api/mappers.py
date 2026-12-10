"""Conversions between domain objects and API schemas."""

from run_agentic.api.schemas_agents import (
    AgentConfigRequest,
    AgentConfigResponse,
    AgentResponse,
    ExecutionConfigResponse,
    VersionResponse,
)
from run_agentic.application.agent_registry import AgentConfigInput
from run_agentic.domain.agent_registry import AgentConfig, AgentSummary, AgentVersion
from run_agentic.domain.json_types import thaw_json


def to_config_input(config: AgentConfigRequest) -> AgentConfigInput:
    return AgentConfigInput(
        display_name=config.display_name,
        description=config.description,
        input_schema=config.input_schema,
        output_schema=config.output_schema,
        runtime_config=config.runtime_config,
        timeout_seconds=config.execution.timeout_seconds,
    )


def to_config_response(config: AgentConfig) -> AgentConfigResponse:
    return AgentConfigResponse(
        config_schema_version=config.config_schema_version,
        display_name=config.display_name,
        description=config.description,
        input_schema=thaw_json(config.input_schema),
        output_schema=thaw_json(config.output_schema),
        runtime_config=thaw_json(config.runtime_config),
        execution=ExecutionConfigResponse(timeout_seconds=config.execution.timeout_seconds),
    )


def to_version_response(version: AgentVersion) -> VersionResponse:
    return VersionResponse(
        version_id=version.version_id,
        agent_id=version.agent_id,
        number=version.number,
        status=version.status,
        revision=version.revision,
        config=to_config_response(version.config),
        created_at=version.created_at,
        updated_at=version.updated_at,
        published_at=version.published_at,
        archived_at=version.archived_at,
    )


def to_agent_response(summary: AgentSummary) -> AgentResponse:
    agent = summary.agent
    return AgentResponse(
        id=agent.agent_id,
        key=agent.key,
        runtime_type=agent.runtime_type,
        role=agent.role,
        status=summary.status,
        display_name=summary.display_name,
        description=summary.description,
        default_version=summary.default_version,
        latest_version=summary.latest_version,
        revision=agent.revision,
        created_at=agent.created_at,
        updated_at=agent.updated_at,
        archived_at=agent.archived_at,
    )
