"""Builders for tool registry and invocation tests."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.tools import SideEffect, Tool, ToolConfig, ToolKind, ToolVersion

NOW = datetime(2026, 1, 1, tzinfo=UTC)
S = AgentLifecycleStatus

# Strings that must never appear in logs, errors or invocation records (privacy tests).
ARGUMENT_SENTINEL = "ARGUMENT-SECRET-3a7f"
RESULT_SENTINEL = "RESULT-SECRET-c41d"

ADD_INPUT: dict[str, Any] = {
    "type": "object",
    "properties": {"a": {"type": "number"}, "b": {"type": "number"}, "note": {"type": "string"}},
    "required": ["a", "b"],
    "additionalProperties": False,
}
ADD_OUTPUT: dict[str, Any] = {
    "type": "object",
    "properties": {"sum": {"type": "number"}, "note": {"type": "string"}},
    "required": ["sum"],
    "additionalProperties": False,
}


def config_body(**overrides: Any) -> dict[str, Any]:
    """The HTTP request shape of a Python tool configuration."""
    value: dict[str, Any] = {
        "display_name": "Add numbers",
        "description": "d",
        "input_schema": ADD_INPUT,
        "output_schema": ADD_OUTPUT,
        "side_effect": "none",
        "binding": {"handler": "add-numbers"},
    }
    value.update(overrides)
    return value


def make_tool_config(name: str = "Tool", **overrides: Any) -> ToolConfig:
    values: dict[str, Any] = {
        "display_name": name,
        "description": "d",
        "input_schema": ADD_INPUT,
        "output_schema": ADD_OUTPUT,
        "side_effect": SideEffect.NONE,
        "binding": {"handler": "add-numbers"},
    }
    values.update(overrides)
    return ToolConfig(**values)


def make_tool(key: str = "tool-one", **overrides: Any) -> Tool:
    values: dict[str, Any] = {
        "tool_id": uuid4(),
        "key": key,
        "kind": ToolKind.PYTHON,
        "created_at": NOW,
        "updated_at": NOW,
        "last_version_number": 1,
    }
    values.update(overrides)
    return Tool(**values)


def make_tool_version(
    tool: Tool, number: int, status: AgentLifecycleStatus = S.DRAFT
) -> ToolVersion:
    return ToolVersion(
        version_id=uuid4(),
        tool_id=tool.tool_id,
        number=number,
        status=status,
        config=make_tool_config(f"V{number}"),
        created_at=NOW,
        updated_at=NOW,
    )
