"""Rows <-> domain objects.

Rows are rebuilt through the domain constructors, so JSON is re-frozen and timestamps are UTC.
JSONB normalises key order and numeric spelling; values compare equal to what was stored.
Folded search text is derived from the original strings on **every** write.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from run_agentic.domain.agent_registry import (
    DELEGATES_CONFIG_SCHEMA_VERSION,
    Agent,
    AgentConfig,
    AgentLifecycleStatus,
    AgentRef,
    AgentRole,
    AgentVersion,
    ExecutionConfig,
    fold_for_search,
)
from run_agentic.domain.errors import InvalidAgentConfigurationError, PersistenceError
from run_agentic.domain.json_types import thaw_json
from run_agentic.domain.tools import ToolRef


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(UTC)


def _required_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def agent_values(agent: Agent) -> dict[str, Any]:
    return {
        "agent_id": agent.agent_id,
        "key": agent.key,
        "runtime_type": agent.runtime_type,
        "role": agent.role.value,
        "revision": agent.revision,
        "last_version_number": agent.last_version_number,
        "created_at": agent.created_at,
        "updated_at": agent.updated_at,
        "archived_at": agent.archived_at,
    }


def config_document(config: AgentConfig) -> dict[str, Any]:
    # ``tools`` and ``delegates`` are written only when present, so other documents are unchanged.
    tools = [{"key": pin.key, "version": pin.version} for pin in config.tools]
    delegates = [{"key": pin.key, "version": pin.version} for pin in config.delegates]
    pins = ({"tools": tools} if tools else {}) | ({"delegates": delegates} if delegates else {})
    return pins | {
        "input_schema": thaw_json(config.input_schema),
        "output_schema": thaw_json(config.output_schema),
        "runtime_config": thaw_json(config.runtime_config),
        "execution": {"timeout_seconds": config.execution.timeout_seconds},
    }


def config_columns(config: AgentConfig) -> dict[str, Any]:
    """The columns that carry an :class:`AgentConfig` (including folded search text)."""
    return {
        "display_name": config.display_name,
        "description": config.description,
        "display_name_folded": fold_for_search(config.display_name),
        "description_folded": fold_for_search(config.description),
        "config_schema_version": config.config_schema_version,
        "config": config_document(config),
    }


def version_values(version: AgentVersion) -> dict[str, Any]:
    return {
        "version_id": version.version_id,
        "agent_id": version.agent_id,
        "number": version.number,
        "status": version.status.value,
        **config_columns(version.config),
        "revision": version.revision,
        "created_at": version.created_at,
        "updated_at": version.updated_at,
        "published_at": version.published_at,
        "archived_at": version.archived_at,
    }


def agent_from(row: Mapping[str, Any]) -> Agent:
    try:
        return Agent(
            agent_id=_as_uuid(row["agent_id"]),
            key=row["key"],
            runtime_type=row["runtime_type"],
            role=AgentRole(row["role"]),
            created_at=_required_utc(row["created_at"]),
            updated_at=_required_utc(row["updated_at"]),
            revision=row["revision"],
            last_version_number=row["last_version_number"],
            archived_at=_utc(row["archived_at"]),
        )
    except (InvalidAgentConfigurationError, ValueError):
        raise PersistenceError from None


def _as_uuid(value: UUID | str) -> UUID:
    return value if isinstance(value, UUID) else UUID(value)


def config_from(row: Mapping[str, Any]) -> AgentConfig:
    if row["config_schema_version"] > DELEGATES_CONFIG_SCHEMA_VERSION:
        # Written by a newer release; never guess how to read it.
        raise PersistenceError
    document = row["config"]
    try:
        execution = document["execution"]
        return AgentConfig(
            display_name=row["display_name"],
            description=row["description"],
            input_schema=document["input_schema"],
            output_schema=document["output_schema"],
            runtime_config=document["runtime_config"],
            execution=ExecutionConfig(timeout_seconds=execution.get("timeout_seconds")),
            config_schema_version=row["config_schema_version"],
            tools=tuple(ToolRef(t["key"], t["version"]) for t in document.get("tools", ())),
            delegates=tuple(
                AgentRef(d["key"], d["version"]) for d in document.get("delegates", ())
            ),
        )
    except (InvalidAgentConfigurationError, KeyError, TypeError, AttributeError):
        raise PersistenceError from None


def version_from(row: Mapping[str, Any]) -> AgentVersion:
    try:
        return AgentVersion(
            version_id=_as_uuid(row["version_id"]),
            agent_id=_as_uuid(row["agent_id"]),
            number=row["number"],
            status=AgentLifecycleStatus(row["status"]),
            config=config_from(row),
            created_at=_required_utc(row["created_at"]),
            updated_at=_required_utc(row["updated_at"]),
            revision=row["revision"],
            published_at=_utc(row["published_at"]),
            archived_at=_utc(row["archived_at"]),
        )
    except ValueError:
        raise PersistenceError from None
