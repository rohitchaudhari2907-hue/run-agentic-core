"""Persistence through real HTTP and real process restarts (M5 Phase 8).

Two different hosts are exercised, and each test names its own:

* ``scripts/demo/m5_tool_host.py --backend postgresql-test`` - the demo host of the walkthrough.
  It registers the Python handlers and tool; its counters are in-process.
* ``tests/support/pg_tool_host.py``, then ``python -m run_agentic serve`` - a tool-calling host
  that is killed during a call, followed by the plain launcher, which performs recovery. The
  remote service runs in this test process, so its counter outlives both.

Real PostgreSQL (``run_agentic_test``), real processes, real loopback HTTP. Nothing is injected.
The demo host is given free ports for its two test services.
"""

import contextlib
import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.live_server import LiveServer, free_port, http, server_environment
from support.orders_server import OrdersServer
from support.tools import ADD_INPUT, ADD_OUTPUT

ROOT = Path(__file__).resolve().parents[3]
API = "/api/v1"
DEMO_HOST = [str(ROOT / "scripts" / "demo" / "m5_tool_host.py"), "--port", "{port}",
             "--backend", "postgresql-test"]  # fmt: skip
TOOL_HOST = [str(ROOT / "tests" / "support" / "pg_tool_host.py"), "{port}"]
ORDER_INPUT = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}},
    "required": ["order_id"],
    "additionalProperties": False,
}
ANY = {"type": "object"}


@pytest.fixture
def servers() -> Iterator[list[LiveServer]]:
    started: list[LiveServer] = []
    try:
        yield started
    finally:
        for server in started:  # only processes this test started
            server.kill()


class Client:
    def __init__(self, server: LiveServer) -> None:
        self.base = server.base

    def get(self, path: str) -> Any:
        status, body, _ = http("GET", self.base + path)
        assert status == 200, (path, status, body)
        return body

    def post(self, path: str, body: dict[str, Any], expected: int = 200) -> Any:
        status, answer, _ = http("POST", self.base + path, body)
        assert status == expected, (path, status, answer)
        return answer

    def publish(self, kind: str, body: dict[str, Any]) -> str:
        """Register and publish version 1; returns the object's id."""
        created = self.post(f"{API}/{kind}", body, 201)
        item_id = str(created[kind.removesuffix("s")]["id"])
        self.post(
            f"{API}/{kind}/{item_id}/versions/1/publish",
            {"expected_revision": created["version"]["revision"]},
        )
        return item_id

    def agent(self, key: str, config: dict[str, Any], runtime: str = "python") -> str:
        base = {"display_name": key, "input_schema": ANY, "output_schema": ANY}
        body = {"key": key, "runtime_type": runtime, "config": base | config}
        return self.publish("agents", body)

    def execute(self, agent_id: str, data: dict[str, Any], expected: int = 200) -> Any:
        return self.post(f"{API}/agents/{agent_id}/execute", {"input": data}, expected)

    def only_execution(self, agent_id: str) -> str:
        (item,) = self.get(f"{API}/executions?agent_id={agent_id}")["items"]
        return str(item["execution_id"])


def rest_tool(timeout: float | None = None) -> dict[str, Any]:
    config: dict[str, Any] = {
        "display_name": "Order lookup",
        "description": "d",
        "input_schema": ORDER_INPUT,
        "output_schema": ANY,
        "side_effect": "read",
        "binding": {"connection": "orders-test", "method": "GET", "path": "/orders/{order_id}"},
    }
    if timeout is not None:
        config["timeout_seconds"] = timeout
    return {"key": "order-lookup", "kind": "rest", "config": config}


def calls(record: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [
        (c["tool_key"], c["tool_version"], c["outcome"], c["dispatched"], c["error_code"])
        for c in record["tool_calls"] or []
    ]


def test_definitions_pins_and_history_survive_a_restart_of_the_demo_host(
    clean_tables: None, tmp_path: Path, servers: list[LiveServer]
) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("RUN_AGENTIC_")}
    # Free ports, so that a host a developer has open is not disturbed.
    program = [*DEMO_HOST, "--orders-port", str(free_port()), "--mcp-port", str(free_port())]

    def start(name: str) -> Client:
        server = LiveServer(env, tmp_path, name, program).start()
        servers.append(server)
        server.wait_until_ready()
        return Client(server)

    host = start("first")
    prompt_id = host.publish(
        "prompts",
        {
            "key": "support-prompt",
            "config": {
                "display_name": "Support",
                "system": "Answer in a {{tone}} tone.",
                "variables": [{"name": "tone", "type": "string", "required": True}],
            },
        },
    )
    add_id = host.publish(
        "tools",
        {
            "key": "add-numbers",
            "kind": "python",
            "config": {
                "display_name": "Add",
                "description": "d",
                "input_schema": ADD_INPUT,
                "output_schema": ADD_OUTPUT,
                "side_effect": "none",
                "binding": {"handler": "add-numbers"},
            },
        },
    )
    lookup_id = host.publish("tools", rest_tool(timeout=1))
    model = {
        "llm_config_version": 1,
        "model": {"provider": "fake", "name": "echo-prompt"},
        "generation": {"max_output_tokens": 100},
        "prompt": {"key": "support-prompt", "version": 1, "variables": {"tone": "calm"}},
    }
    agents = {
        "prompt": host.agent("prompt-agent", {"runtime_config": model}, "llm"),
        "sum": host.agent(
            "sum-agent",
            {"runtime_config": {"handler": "sum-with-tool"},
             "tools": [{"key": "add-numbers", "version": 1}]},
        ),
        "lookup": host.agent(
            "lookup-agent",
            {"runtime_config": {"handler": "lookup-order"},
             "tools": [{"key": "order-lookup", "version": 1}]},
        ),
        "unpinned": host.agent("unpinned-agent", {"runtime_config": {"handler": "sum-with-tool"}}),
    }  # fmt: skip

    prompted = host.execute(agents["prompt"], {"question": "Where is my order?"})
    assert "calm" in json.dumps(prompted["output"])
    assert host.execute(agents["sum"], {"a": 2, "b": 3})["output"] == {"sum": 5}
    denied = host.execute(agents["unpinned"], {"a": 1, "b": 1}, 403)
    assert denied["error"]["code"] == "TOOL_NOT_PERMITTED", denied
    ambiguous = host.execute(agents["lookup"], {"order_id": "slow"}, 502)
    assert ambiguous["error"]["code"] == "TOOL_OUTCOME_UNKNOWN", ambiguous
    counters = host.get("/demo/counters")
    assert (counters["add_numbers_calls"], counters["orders_requests"]) == (1, 1)

    paths = {
        "prompt": f"{API}/prompts/{prompt_id}",
        "prompt v1": f"{API}/prompts/{prompt_id}/versions/1",
        "add tool": f"{API}/tools/{add_id}",
        "add tool v1": f"{API}/tools/{add_id}/versions/1",
        "lookup tool v1": f"{API}/tools/{lookup_id}/versions/1",
    }
    for name, agent_id in agents.items():
        paths[f"{name} agent v1"] = f"{API}/agents/{agent_id}/versions/1"
        paths[f"{name} execution"] = f"{API}/executions/{host.only_execution(agent_id)}"
    before = {name: host.get(path) for name, path in paths.items()}
    assert calls(before["sum execution"]) == [("add-numbers", 1, "succeeded", True, None)]
    assert calls(before["unpinned execution"]) == [
        ("add-numbers", None, "not_dispatched", False, "TOOL_NOT_PERMITTED")
    ]
    assert calls(before["lookup execution"]) == [
        ("order-lookup", 1, "outcome_unknown", True, "TOOL_OUTCOME_UNKNOWN")
    ]

    code, graceful = servers[0].stop()
    assert graceful, code

    again = start("second")
    assert {name: again.get(path) for name, path in paths.items()} == before
    counters = again.get("/demo/counters")  # a new process: recovery and reading sent nothing
    assert (counters["add_numbers_calls"], counters["orders_requests"]) == (0, 0)

    assert again.execute(agents["sum"], {"a": 4, "b": 5})["output"] == {"sum": 9}
    assert "calm" in json.dumps(again.execute(agents["prompt"], {"question": "Still?"})["output"])
    assert again.get("/demo/counters")["add_numbers_calls"] == 1
    again_code, again_graceful = servers[1].stop()
    assert again_graceful, again_code


def test_a_host_killed_during_a_call_leaves_outcome_unknown_and_nothing_is_replayed(
    clean_tables: None,
    pg_settings: IntegrationTestDatabaseSettings,
    owner_connection: Connection,
    tmp_path: Path,
    servers: list[LiveServer],
) -> None:
    orders = OrdersServer()
    connections = tmp_path / "connections.json"
    connections.write_text(
        json.dumps(
            {"connections": [{"name": "orders-test", "kind": "rest", "base_url": orders.url}]}
        ),
        encoding="utf-8",
    )
    env = server_environment(
        pg_settings,
        tools_enabled_kinds="rest",
        tools_connections_file=str(connections),
        execution_recovery_grace_seconds="0",
    )

    def stored_call() -> tuple[str, str | None, str]:
        row = owner_connection.execute(
            text(
                "SELECT t.state, t.outcome, e.status FROM run_core.tool_invocations t "
                "JOIN run_core.agent_executions e USING (execution_id)"
            )
        ).one()
        owner_connection.rollback()
        return tuple(row)

    try:
        host = LiveServer(env, tmp_path, "tool-host", TOOL_HOST).start()
        servers.append(host)
        host.wait_until_ready()
        client = Client(host)
        client.publish("tools", rest_tool())
        agent_id = client.agent(
            "lookup-agent",
            {
                "runtime_config": {"handler": "lookup-order"},
                "tools": [{"key": "order-lookup", "version": 1}],
                "execution": {"timeout_seconds": 6},
            },
        )

        def run() -> None:
            body = {"input": {"order_id": "slow"}}
            with contextlib.suppress(OSError):  # the host dies under the request
                http("POST", f"{host.base}{API}/agents/{agent_id}/execute", body)

        request = threading.Thread(target=run, daemon=True)
        request.start()
        deadline = time.monotonic() + 15
        while not orders.requests:
            assert time.monotonic() < deadline, "the tool was never called"
            time.sleep(0.02)
        # The announcement was committed before the request left.
        assert stored_call() == ("in_flight", None, "running")
        host.kill()  # no shutdown handler runs
        request.join(15)
        assert stored_call() == ("in_flight", None, "running")

        time.sleep(7)  # past the execution deadline (grace 0)
        launcher = LiveServer(env, tmp_path, "launcher").start()
        servers.append(launcher)
        launcher.wait_until_ready()  # startup recovery has run
        assert stored_call() == ("resolved", "outcome_unknown", "interrupted")
        record = Client(launcher).only_execution(agent_id)
        body = Client(launcher).get(f"{API}/executions/{record}")
        assert body["status"] == "interrupted"
        assert calls(body) == [("order-lookup", 1, "outcome_unknown", True, "TOOL_OUTCOME_UNKNOWN")]
        assert len(orders.requests) == 1  # one request ever: recovery replayed nothing
        code, graceful = launcher.stop()
        assert graceful, code
    finally:
        orders.close()
