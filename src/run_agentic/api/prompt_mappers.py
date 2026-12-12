"""Mapping between prompt API schemas and domain objects."""

from run_agentic.api.schemas_prompts import (
    PromptConfigRequest,
    PromptConfigResponse,
    PromptResponse,
    PromptVariableResponse,
    PromptVersionResponse,
)
from run_agentic.domain.prompts import (
    PromptConfig,
    PromptSummary,
    PromptVariable,
    PromptVersion,
)


def to_prompt_config(config: PromptConfigRequest) -> PromptConfig:
    """Build the domain configuration; raises ``InvalidPromptConfigurationError`` (422)."""
    return PromptConfig(
        display_name=config.display_name,
        description=config.description,
        system=config.system,
        user_template=config.user_template,
        variables=tuple(
            PromptVariable(
                name=v.name,
                type=v.type,
                required=v.required,
                default=v.default,
                max_length=v.max_length,
            )
            for v in config.variables
        ),
    )


def to_config_response(config: PromptConfig) -> PromptConfigResponse:
    return PromptConfigResponse(
        config_schema_version=config.config_schema_version,
        display_name=config.display_name,
        description=config.description,
        system=config.system,
        user_template=config.user_template,
        variables=[
            PromptVariableResponse(
                name=v.name,
                type=v.type,
                required=v.required,
                default=v.default,
                max_length=v.max_length,
            )
            for v in config.variables
        ],
    )


def to_version_response(version: PromptVersion) -> PromptVersionResponse:
    return PromptVersionResponse(
        version_id=version.version_id,
        prompt_id=version.prompt_id,
        number=version.number,
        status=version.status,
        revision=version.revision,
        config=to_config_response(version.config),
        created_at=version.created_at,
        updated_at=version.updated_at,
        published_at=version.published_at,
        archived_at=version.archived_at,
    )


def to_prompt_response(summary: PromptSummary) -> PromptResponse:
    prompt = summary.prompt
    return PromptResponse(
        id=prompt.prompt_id,
        key=prompt.key,
        status=summary.status,
        display_name=summary.display_name,
        description=summary.description,
        default_version=summary.default_version,
        latest_version=summary.latest_version,
        revision=prompt.revision,
        created_at=prompt.created_at,
        updated_at=prompt.updated_at,
        archived_at=prompt.archived_at,
    )
