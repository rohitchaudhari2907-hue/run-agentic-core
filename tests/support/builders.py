"""Builders for domain objects used across test suites."""

from datetime import UTC, datetime
from uuid import uuid4

from run_agentic.domain.agent_registry import (
    Agent,
    AgentConfig,
    AgentLifecycleStatus,
    AgentRole,
    AgentVersion,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
S = AgentLifecycleStatus


def make_config(name: str = "Agent", **overrides: object) -> AgentConfig:
    values: dict[str, object] = {
        "display_name": name,
        "description": "d",
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "runtime_config": {},
    }
    values.update(overrides)
    return AgentConfig(**values)  # type: ignore[arg-type]


def make_agent(key: str = "agent-one", **overrides: object) -> Agent:
    values: dict[str, object] = {
        "agent_id": uuid4(),
        "key": key,
        "runtime_type": "mock",
        "role": AgentRole.STANDALONE,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return Agent(**values)  # type: ignore[arg-type]


def make_version(agent: Agent, number: int, status: S = S.DRAFT) -> AgentVersion:
    return AgentVersion(
        version_id=uuid4(),
        agent_id=agent.agent_id,
        number=number,
        status=status,
        config=make_config(f"V{number}"),
        created_at=NOW,
        updated_at=NOW,
    )
