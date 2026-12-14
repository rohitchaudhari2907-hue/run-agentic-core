"""Tool pins with the PostgreSQL backend (M5 Phase 8).

Agent configurations keep their pins in the agent's JSONB column; publishing checks them against
the tools stored by revision 0003. Tool-free agents behave as before.
"""

from collections.abc import Callable
from typing import Any

from support.database_settings import IntegrationTestDatabaseSettings

from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.core.config import Settings
from run_agentic.loops import selector_loop_factory
from run_agentic.main import create_app

BASE = "/api/v1/agents"


async def echo(request: HandlerRequest) -> HandlerResult:
    return HandlerResult(dict(request.input))


def body(key: str, tools: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "key": key,
        "runtime_type": "python",
        "config": {
            "display_name": key,
            "input_schema": {"type": "object"},
            "output_schema": {"type": "object"},
            "runtime_config": {"handler": "echo"},
            "tools": tools,
        },
    }


def test_pins_are_stored_and_publishing_checks_the_stored_tool(
    clean_tables: None, pg_settings: IntegrationTestDatabaseSettings
) -> None:
    from fastapi.testclient import TestClient

    settings = Settings(
        _env_file=None,
        environment="test",
        log_format="console",
        repository_backend="postgresql",
        database_host=pg_settings.host,
        database_port=pg_settings.port,
        database_name=pg_settings.name,
        database_user=pg_settings.app_user,
        database_password=pg_settings.app_password.get_secret_value(),
    )
    app = create_app(settings, python_handlers={"echo": echo})
    loop: dict[str, Callable[..., Any]] = {"loop_factory": selector_loop_factory}
    with TestClient(app, raise_server_exceptions=False, backend_options=loop) as api:
        pins = [{"key": "add-numbers", "version": 2}]
        pinned = api.post(BASE, json=body("pg-pinned", pins))
        assert pinned.status_code == 201, pinned.text
        agent_id = pinned.json()["agent"]["id"]
        stored = api.get(f"{BASE}/{agent_id}/versions/1").json()["config"]
        assert (stored["tools"], stored["config_schema_version"]) == (pins, 2)
        refused = api.post(f"{BASE}/{agent_id}/versions/1/publish", json={"expected_revision": 1})
        assert (refused.status_code, refused.json()["error"]["code"]) == (
            422,
            "INVALID_AGENT_CONFIGURATION",
        ), refused.text  # no such tool is stored

        plain = api.post(BASE, json=body("pg-plain", []))
        plain_id = plain.json()["agent"]["id"]
        config = plain.json()["version"]["config"]
        assert (config["tools"], config["config_schema_version"]) == ([], 1)
        api.post(f"{BASE}/{plain_id}/versions/1/publish", json={"expected_revision": 1})
        run = api.post(f"{BASE}/{plain_id}/execute", json={"input": {"q": 1}})
        assert run.status_code == 200, run.text
        history = api.get(f"/api/v1/executions/{run.json()['execution_id']}").json()
        assert (history["status"], history["tool_calls"]) == ("completed", None)
