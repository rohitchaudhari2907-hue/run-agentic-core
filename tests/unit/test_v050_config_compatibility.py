"""Configurations stored by v0.5.0 read and write back unchanged.

``api/baseline/agent_configs_v0_5_0.json`` holds the columns produced by the released v0.5.0
mapper (``034bc04``) for a mock, a tool-calling Python and a prompt-pinning LLM agent. The same
cases run against PostgreSQL in ``integration/postgres/test_pg_supervisors.py``.
"""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from support.builders import NOW, make_agent

from run_agentic.domain.agent_registry import AgentLifecycleStatus, AgentVersion
from run_agentic.infrastructure.in_memory_agent_repository import InMemoryAgentRepository
from run_agentic.infrastructure.postgres.mappers import config_columns, config_from

STORED: dict[str, dict[str, Any]] = json.loads(
    (Path(__file__).parents[1] / "api" / "baseline" / "agent_configs_v0_5_0.json").read_text(
        encoding="utf-8"
    )
)


def canonical(columns: dict[str, Any]) -> str:
    return json.dumps(columns, sort_keys=True)


@pytest.mark.parametrize("case", sorted(STORED))
async def test_a_v0_5_0_configuration_round_trips_unchanged(case: str) -> None:
    config = config_from(STORED[case])
    assert config.delegates == ()
    assert canonical(config_columns(config)) == canonical(STORED[case])
    repository = InMemoryAgentRepository()
    agent = make_agent("old-agent", last_version_number=1)
    version = AgentVersion(
        version_id=uuid4(),
        agent_id=agent.agent_id,
        number=1,
        status=AgentLifecycleStatus.DRAFT,
        config=replace(config),
        created_at=NOW,
        updated_at=NOW,
    )
    await repository.add_agent(agent, version)
    found = await repository.find_version("old-agent", 1)
    assert found is not None
    assert canonical(config_columns(found.version.config)) == canonical(STORED[case])
