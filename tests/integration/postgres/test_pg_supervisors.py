"""Supervisors and v0.5.0 configurations on PostgreSQL revision 0004 (M6 Phases 1 and 4).

Delegate pins live in the agent version's existing JSONB column; since Phase 4 the delegation
records live in ``agent_delegations`` and supervisors execute.
"""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, text
from support.builders import NOW, make_agent
from support.database_settings import IntegrationTestDatabaseSettings

from run_agentic.core.config import Settings
from run_agentic.domain.agent_registry import AgentLifecycleStatus, AgentVersion
from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository
from run_agentic.infrastructure.postgres.mappers import config_from
from run_agentic.loops import selector_loop_factory
from run_agentic.main import create_app

AGENTS = "/api/v1/agents"
STORED: dict[str, dict[str, Any]] = json.loads(
    (Path(__file__).parents[2] / "api" / "baseline" / "agent_configs_v0_5_0.json").read_text(
        encoding="utf-8"
    )
)
COLUMNS = (
    "display_name, description, display_name_folded, description_folded, "
    "config_schema_version, config"
)


def raw_row(connection: Connection, version_id: object) -> dict[str, Any]:
    statement = text(f"SELECT {COLUMNS} FROM run_core.agent_versions WHERE version_id = :id")
    row = connection.execute(statement, {"id": version_id}).mappings().one()
    connection.commit()
    return dict(row)


@pytest.mark.parametrize("case", sorted(STORED))
async def test_a_v0_5_0_configuration_is_stored_and_read_unchanged(
    case: str, repository: PostgresAgentRepository, owner_connection: Connection
) -> None:
    config = config_from(STORED[case])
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
    assert raw_row(owner_connection, version.version_id) == STORED[case]
    found = await repository.find_version("old-agent", 1)
    assert found is not None
    assert found.version.config == config


def settings_for(pg: IntegrationTestDatabaseSettings) -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        log_format="console",
        repository_backend="postgresql",
        database_host=pg.host,
        database_port=pg.port,
        database_name=pg.name,
        database_user=pg.app_user,
        database_password=pg.app_password.get_secret_value(),
    )


def body(key: str, role: str, pins: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    runtime_config: dict[str, Any] = {}
    if pins:
        step = {"id": "lookup", "delegate": pins[0]["key"], "input": {}}
        runtime_config = {"steps": [step], "output": {"answer": "/steps/lookup/output"}}
    config: dict[str, Any] = {
        "display_name": key,
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "runtime_config": runtime_config,
    }
    if pins:
        config["delegates"] = pins
    runtime = "workflow" if pins else "mock"
    return {"key": key, "runtime_type": runtime, "role": role, "config": config}


def test_publish_checks_stored_delegates_and_the_supervisor_then_executes(
    clean_tables: None,
    pg_settings: IntegrationTestDatabaseSettings,
    owner_connection: Connection,
) -> None:
    app = create_app(settings_for(pg_settings))
    options = {"loop_factory": selector_loop_factory}
    with TestClient(app, raise_server_exceptions=False, backend_options=options) as api:
        pins = [{"key": "pg-lookup", "version": 1}]
        boss = api.post(AGENTS, json=body("pg-boss", "supervisor", pins))
        assert boss.status_code == 201, boss.text
        boss_id = boss.json()["agent"]["id"]
        publish = f"{AGENTS}/{boss_id}/versions/1/publish"
        refused = api.post(publish, json={"expected_revision": 1})
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["details"][0]["type"] == "not_found"

        specialist = api.post(AGENTS, json=body("pg-lookup", "specialist")).json()["agent"]["id"]
        api.post(f"{AGENTS}/{specialist}/versions/1/publish", json={"expected_revision": 1})
        assert api.post(publish, json={"expected_revision": 1}).status_code == 200
        config = api.get(f"{AGENTS}/{boss_id}/versions/1").json()["config"]
        assert (config["delegates"], config["config_schema_version"]) == (pins, 3)

        run = api.post(f"{AGENTS}/{boss_id}/execute", json={"input": {}})
        assert run.status_code == 200, run.text
        (made,) = run.json()["delegations"]
        assert (made["agent_key"], made["version"], made["outcome"]) == (
            "pg-lookup",
            1,
            "succeeded",
        )
        parent_id = run.json()["execution_id"]
        child = api.get(f"/api/v1/executions/{made['child_execution_id']}").json()
        assert child["parent"] == {"execution_id": parent_id, "sequence": 1, "depth": 1}
        assert (child["agent_key"], child["status"]) == ("pg-lookup", "completed")
        parent = api.get(f"/api/v1/executions/{parent_id}").json()
        assert (parent["parent"], parent["delegations"]) == (None, run.json()["delegations"])
        assert api.get("/api/v1/executions").json()["total"] == 2
        listed = api.get("/api/v1/executions", params={"parent_execution_id": parent_id}).json()
        assert [row["execution_id"] for row in listed["items"]] == [child["execution_id"]]

    rows = owner_connection.execute(
        text("SELECT count(*) FROM run_core.agent_delegations")
    ).scalar_one()
    owner_connection.commit()
    assert rows == 1


def test_a_plain_execution_has_no_parent_and_no_children(
    clean_tables: None, pg_settings: IntegrationTestDatabaseSettings
) -> None:
    """The child filter is real: an execution that delegated nothing has no children."""
    app = create_app(settings_for(pg_settings))
    options = {"loop_factory": selector_loop_factory}
    with TestClient(app, raise_server_exceptions=False, backend_options=options) as api:
        agent_id = api.post(AGENTS, json=body("pg-solo", "specialist")).json()["agent"]["id"]
        api.post(f"{AGENTS}/{agent_id}/versions/1/publish", json={"expected_revision": 1})
        run = api.post(f"{AGENTS}/{agent_id}/execute", json={"input": {}})
        assert run.status_code == 200, run.text
        execution_id = run.json()["execution_id"]

        assert api.get("/api/v1/executions").json()["total"] == 1
        children = api.get("/api/v1/executions", params={"parent_execution_id": execution_id})
        assert children.json()["total"] == 0
        record = api.get(f"/api/v1/executions/{execution_id}").json()
        assert (record["parent"], record["delegations"]) == (None, None)
