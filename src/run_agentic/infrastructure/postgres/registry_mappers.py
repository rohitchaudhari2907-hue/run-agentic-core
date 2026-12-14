"""Rows <-> prompt and tool domain objects (revision 0003).

Like the agent mappers: rows are rebuilt through the domain constructors, so JSON is re-frozen and
timestamps are UTC, and a row this release cannot read is an opaque ``PersistenceError`` rather
than a guess. Folded search text is derived from the original strings on every write.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from run_agentic.domain.errors import (
    InvalidPromptConfigurationError,
    InvalidToolConfigurationError,
    PersistenceError,
)
from run_agentic.domain.json_types import thaw_json
from run_agentic.domain.lifecycle import AgentLifecycleStatus, fold_for_search
from run_agentic.domain.prompts import (
    PROMPT_CONFIG_SCHEMA_VERSION,
    Prompt,
    PromptConfig,
    PromptVariable,
    PromptVersion,
    VariableType,
)
from run_agentic.domain.tools import (
    TOOL_CONFIG_SCHEMA_VERSION,
    SideEffect,
    Tool,
    ToolConfig,
    ToolKind,
    ToolVersion,
)

_UNREADABLE: Final = (
    InvalidPromptConfigurationError,
    InvalidToolConfigurationError,
    KeyError,
    TypeError,
    ValueError,
    AttributeError,
)


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(UTC)


# --- shared columns -----------------------------------------------------------------------


def _identity_values(item: Prompt | Tool) -> dict[str, Any]:
    return {
        "key": item.key,
        "revision": item.revision,
        "last_version_number": item.last_version_number,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "archived_at": item.archived_at,
    }


def _identity_from(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "key": row["key"],
        "revision": row["revision"],
        "last_version_number": row["last_version_number"],
        "created_at": row["created_at"].astimezone(UTC),
        "updated_at": row["updated_at"].astimezone(UTC),
        "archived_at": _utc(row["archived_at"]),
    }


def _lifecycle_values(version: PromptVersion | ToolVersion) -> dict[str, Any]:
    return {
        "version_id": version.version_id,
        "number": version.number,
        "status": version.status.value,
        "revision": version.revision,
        "created_at": version.created_at,
        "updated_at": version.updated_at,
        "published_at": version.published_at,
        "archived_at": version.archived_at,
    }


def _lifecycle_from(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "version_id": row["version_id"],
        "number": row["number"],
        "status": AgentLifecycleStatus(row["status"]),
        "revision": row["revision"],
        "created_at": row["created_at"].astimezone(UTC),
        "updated_at": row["updated_at"].astimezone(UTC),
        "published_at": _utc(row["published_at"]),
        "archived_at": _utc(row["archived_at"]),
    }


def _text_columns(config: PromptConfig | ToolConfig) -> dict[str, Any]:
    return {
        "display_name": config.display_name,
        "description": config.description,
        "display_name_folded": fold_for_search(config.display_name),
        "description_folded": fold_for_search(config.description),
        "config_schema_version": config.config_schema_version,
    }


# --- prompts ------------------------------------------------------------------------------


def prompt_values(prompt: Prompt) -> dict[str, Any]:
    return {"prompt_id": prompt.prompt_id, **_identity_values(prompt)}


def prompt_from(row: Mapping[str, Any]) -> Prompt:
    try:
        return Prompt(prompt_id=row["prompt_id"], **_identity_from(row))
    except _UNREADABLE:
        raise PersistenceError from None


def prompt_config_columns(config: PromptConfig) -> dict[str, Any]:
    document = {
        "system": config.system,
        "user_template": config.user_template,
        "variables": [
            {
                "name": v.name,
                "type": v.type.value,
                "required": v.required,
                "default": v.default,
                "max_length": v.max_length,
            }
            for v in config.variables
        ],
    }
    return {**_text_columns(config), "config": document}


def prompt_version_values(version: PromptVersion) -> dict[str, Any]:
    return {
        "prompt_id": version.prompt_id,
        **_lifecycle_values(version),
        **prompt_config_columns(version.config),
    }


def prompt_version_from(row: Mapping[str, Any]) -> PromptVersion:
    if row["config_schema_version"] > PROMPT_CONFIG_SCHEMA_VERSION:
        raise PersistenceError  # written by a newer release; never guess how to read it
    try:
        document = row["config"]
        config = PromptConfig(
            display_name=row["display_name"],
            description=row["description"],
            system=document["system"],
            user_template=document.get("user_template"),
            variables=tuple(
                PromptVariable(
                    name=v["name"],
                    type=VariableType(v["type"]),
                    required=v["required"],
                    default=v["default"],
                    max_length=v["max_length"],
                )
                for v in document["variables"]
            ),
            config_schema_version=row["config_schema_version"],
        )
        return PromptVersion(prompt_id=row["prompt_id"], config=config, **_lifecycle_from(row))
    except _UNREADABLE:
        raise PersistenceError from None


# --- tools --------------------------------------------------------------------------------


def tool_values(tool: Tool) -> dict[str, Any]:
    return {"tool_id": tool.tool_id, "kind": tool.kind.value, **_identity_values(tool)}


def tool_from(row: Mapping[str, Any]) -> Tool:
    try:
        return Tool(tool_id=row["tool_id"], kind=ToolKind(row["kind"]), **_identity_from(row))
    except _UNREADABLE:
        raise PersistenceError from None


def tool_config_columns(config: ToolConfig) -> dict[str, Any]:
    document = {
        "input_schema": thaw_json(config.input_schema),
        "output_schema": thaw_json(config.output_schema),
        "side_effect": config.side_effect.value,
        "requires_approval": config.requires_approval,
        "binding": thaw_json(config.binding),
        "timeout_seconds": config.timeout_seconds,
    }
    return {**_text_columns(config), "config": document}


def tool_version_values(version: ToolVersion) -> dict[str, Any]:
    return {
        "tool_id": version.tool_id,
        "contract_hash": version.contract_hash,
        **_lifecycle_values(version),
        **tool_config_columns(version.config),
    }


def tool_version_from(row: Mapping[str, Any]) -> ToolVersion:
    if row["config_schema_version"] > TOOL_CONFIG_SCHEMA_VERSION:
        raise PersistenceError
    try:
        document = row["config"]
        config = ToolConfig(
            display_name=row["display_name"],
            description=row["description"],
            input_schema=document["input_schema"],
            output_schema=document["output_schema"],
            side_effect=SideEffect(document["side_effect"]),
            binding=document["binding"],
            requires_approval=document["requires_approval"],
            timeout_seconds=document.get("timeout_seconds"),
            config_schema_version=row["config_schema_version"],
        )
        return ToolVersion(
            tool_id=row["tool_id"],
            config=config,
            contract_hash=row["contract_hash"],
            **_lifecycle_from(row),
        )
    except _UNREADABLE:
        raise PersistenceError from None
