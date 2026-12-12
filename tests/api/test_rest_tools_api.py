"""REST tools end to end over **real loopback sockets** (M5 Phase 6).

The application runs on the selector loop the launcher uses. Each test publishes a tool and an
agent through the API, executes through the normal execute endpoint and counts what the service
actually received.
"""

import asyncio
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.orders_server import OrdersServer

from run_agentic.api.container import PersistenceBundle, build_memory_persistence
from run_agentic.application.ports import ToolNotDelivered
from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.core.config import Settings
from run_agentic.domain.errors import PersistenceUnavailableError
from run_agentic.domain.json_types import freeze_json_object, thaw_json
from run_agentic.domain.tool_connections import ToolConnection
from run_agentic.domain.tools import SideEffect, ToolConfig, ToolInvocationRecord, ToolKind
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory
from run_agentic.infrastructure.rest_tool_executor import HttpRestExecutor
from run_agentic.loops import selector_loop_factory
from run_agentic.main import create_app

AGENTS = "/api/v1/agents"
TOOLS = "/api/v1/tools"
EXECUTIONS = "/api/v1/executions"
SECRET = "test-token-5e0c"

INPUT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "order_id": {"type": "string"},
        "verbose": {"type": "boolean"},
    },
    "required": ["order_id"],
    "additionalProperties": False,
}
OUTPUT: dict[str, Any] = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}, "status": {"type": "string"}},
    "required": ["status"],
    "additionalProperties": False,
}


async def lookup(request: HandlerRequest) -> HandlerResult:
    assert request.tools is not None
    result = await request.tools.invoke("order-lookup", thaw_json(request.input))  # type: ignore[arg-type]
    return HandlerResult({"status": result.data["status"]})  # type: ignore[call-overload,index]


def connections_file(path: Path, url: str, *, secret_env: str = "ORDERS_TEST_TOKEN") -> Path:  # noqa: S107
    auth = {"header": "Authorization", "secret_env": secret_env, "prefix": "Bearer "}
    entry = {"name": "orders-test", "kind": "rest", "base_url": url, "auth": auth}
    path.write_text(json.dumps({"connections": [entry]}), encoding="utf-8")
    return path


class World:
    def __init__(
        self, connections: Path | None, persistence: PersistenceBundle | None = None, **extra: Any
    ) -> None:
        values: dict[str, Any] = {
            "environment": "test",
            "log_format": "console",
            "tools_enabled_kinds": "rest",
            "tools_min_invocation_seconds": 0.05,
            "tools_max_result_bytes": 2000,
            "tools_connections_file": connections,
        }
        settings = Settings(_env_file=None, **(values | extra))
        self.persistence = persistence or build_memory_persistence(settings)
        self.app = create_app(
            settings, persistence=self.persistence, python_handlers={"lookup": lookup}
        )
        self.api = TestClient(
            self.app,
            raise_server_exceptions=False,
            backend_options={"loop_factory": selector_loop_factory},
        )

    def tool(self, **overrides: Any) -> Any:
        config: dict[str, Any] = {
            "display_name": "Order lookup",
            "description": "Reads one order.",
            "input_schema": INPUT,
            "output_schema": OUTPUT,
            "side_effect": "read",
            "timeout_seconds": 5,
            "binding": {
                "connection": "orders-test",
                "method": "GET",
                "path": "/orders/{order_id}",
            },
        }
        config.update(overrides)
        return self.api.post(TOOLS, json={"key": "order-lookup", "kind": "rest", "config": config})

    def publish(self, base: str, item_id: str) -> Any:
        return self.api.post(f"{base}/{item_id}/versions/1/publish", json={"expected_revision": 1})

    def agent(self, **tool: Any) -> str:
        """Publish the tool and an agent pinned to it."""
        created = self.tool(**tool)
        assert created.status_code == 201, created.text
        published = self.publish(TOOLS, created.json()["tool"]["id"])
        assert published.status_code == 200, published.text
        config = {
            "display_name": "Order agent",
            "input_schema": INPUT,
            "output_schema": {"type": "object"},
            "runtime_config": {"handler": "lookup"},
            "tools": [{"key": "order-lookup", "version": 1}],
        }
        body = {"key": "order-agent", "runtime_type": "python", "config": config}
        agent_id = str(self.api.post(AGENTS, json=body).json()["agent"]["id"])
        assert self.publish(AGENTS, agent_id).status_code == 200
        return agent_id

    def run(self, agent_id: str, order_id: str = "1001", **extra: Any) -> Any:
        body = {"input": {"order_id": order_id, **extra}}
        return self.api.post(f"{AGENTS}/{agent_id}/execute", json=body)

    def calls(self, agent_id: str) -> list[dict[str, Any]]:
        """Tool calls of the newest run of the agent."""
        newest = self.api.get(EXECUTIONS, params={"agent_id": agent_id}).json()["items"][0]
        record = self.api.get(f"{EXECUTIONS}/{newest['execution_id']}").json()
        return list(record["tool_calls"] or [])


def outcome(calls: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [(c["outcome"], c["dispatched"], c["error_code"]) for c in calls]


def failed(response: Any) -> tuple[int, str]:
    return response.status_code, str(response.json()["error"]["code"])


@pytest.fixture(autouse=True)
def secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORDERS_TEST_TOKEN", SECRET)


@pytest.fixture
def server() -> Iterator[OrdersServer]:
    value = OrdersServer()
    yield value
    value.close()


@pytest.fixture
def world(server: OrdersServer, tmp_path: Path) -> Iterator[World]:
    value = World(connections_file(tmp_path / "c.json", server.url))
    with value.api:
        yield value


# --- success and mapping -------------------------------------------------------------------


def test_one_request_validated_output_and_one_succeeded_record(
    world: World, server: OrdersServer
) -> None:
    agent = world.agent()
    response = world.run(agent)
    assert response.status_code == 200, response.text
    assert response.json()["output"] == {"status": "shipped"}
    (request,) = server.requests
    assert (request.method, request.target) == ("GET", "/orders/1001")
    assert request.headers["authorization"] == f"Bearer {SECRET}"
    (call,) = world.calls(agent)
    assert (call["kind"], call["outcome"], call["dispatched"]) == ("rest", "succeeded", True)


def test_get_sends_other_arguments_as_a_query(world: World, server: OrdersServer) -> None:
    assert world.run(world.agent(), verbose=True).status_code == 200
    assert server.requests[0].target == "/orders/1001?verbose=true"


def test_post_sends_other_arguments_as_json(world: World, server: OrdersServer) -> None:
    binding = {"connection": "orders-test", "method": "POST", "path": "/orders/{order_id}/notes"}
    agent = world.agent(binding=binding, side_effect="write")
    assert world.run(agent, verbose=False).status_code == 200
    (request,) = server.requests
    assert (request.method, request.target) == ("POST", "/orders/1001/notes")
    assert json.loads(request.body) == {"verbose": False}


def test_a_path_value_cannot_leave_its_segment(world: World, server: OrdersServer) -> None:
    agent = world.agent()
    world.run(agent, "a/../b?x=1#y")
    assert server.requests[0].target == "/orders/a%2F..%2Fb%3Fx%3D1%23y"
    for value in ("..", ".", ""):
        assert failed(world.run(agent, value)) == (422, "TOOL_INPUT_INVALID")
    assert len(server.requests) == 1


# --- not delivered versus unknown ----------------------------------------------------------


def test_a_refused_connection_is_not_delivered(tmp_path: Path) -> None:
    server = OrdersServer(serve=False)  # the port is taken but nothing is listening
    try:
        world = World(connections_file(tmp_path / "c.json", server.url))
        with world.api:
            agent = world.agent()
            assert failed(world.run(agent)) == (503, "TOOL_UNAVAILABLE")
            assert outcome(world.calls(agent)) == [("not_dispatched", False, "TOOL_UNAVAILABLE")]
        server.start()  # nothing was queued for the service either
        server.release.wait(0.3)
        assert server.requests == []
    finally:
        server.close()


@pytest.mark.parametrize("order_id", ["slow", "drop"], ids=["no-answer-in-time", "hung-up"])
def test_a_received_request_without_an_answer_is_unknown_and_not_retried(
    world: World, server: OrdersServer, order_id: str
) -> None:
    agent = world.agent(timeout_seconds=1.5)
    assert failed(world.run(agent, order_id)) == (502, "TOOL_OUTCOME_UNKNOWN")
    assert len(server.requests) == 1
    assert outcome(world.calls(agent)) == [("outcome_unknown", True, "TOOL_OUTCOME_UNKNOWN")]
    server.release.set()
    server.release.wait(0.3)
    assert len(server.requests) == 1


# --- answers -------------------------------------------------------------------------------


@pytest.mark.parametrize("order_id", ["redirect", "missing", "boom"])
def test_an_error_status_is_a_rejection_and_redirects_are_not_followed(
    world: World, server: OrdersServer, order_id: str
) -> None:
    agent = world.agent()
    assert failed(world.run(agent, order_id)) == (502, "TOOL_REJECTED")
    assert [r.target for r in server.requests] == [f"/orders/{order_id}"]
    assert outcome(world.calls(agent)) == [("rejected", True, "TOOL_REJECTED")]


@pytest.mark.parametrize(
    ("order_id", "expected"),
    [
        ("missing", (502, "TOOL_REJECTED")),
        ("boom", (502, "TOOL_OUTCOME_UNKNOWN")),
        ("redirect", (502, "TOOL_OUTCOME_UNKNOWN")),
    ],
)
def test_a_write_is_rejected_only_when_it_surely_did_not_happen(
    world: World, order_id: str, expected: tuple[int, str]
) -> None:
    assert failed(world.run(world.agent(side_effect="write"), order_id)) == expected


@pytest.mark.parametrize("order_id", ["big", "big-unsized", "bad-json", "bad-output", "compressed"])
def test_an_unusable_answer_is_output_invalid_after_one_request(
    world: World, server: OrdersServer, order_id: str
) -> None:
    agent = world.agent()
    response = world.run(agent, order_id)
    assert failed(response) == (502, "TOOL_OUTPUT_INVALID")
    assert "RESPONSE-SECRET" not in response.text
    assert len(server.requests) == 1
    assert outcome(world.calls(agent)) == [("output_invalid", True, "TOOL_OUTPUT_INVALID")]


def test_cookies_are_not_kept_and_environment_proxies_are_ignored(
    server: OrdersServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    world = World(connections_file(tmp_path / "c.json", server.url))
    with world.api:
        agent = world.agent()
        for _ in range(2):
            assert world.run(agent, "cookie").status_code == 200
    assert all("cookie" not in r.headers for r in server.requests)


# --- operator control ----------------------------------------------------------------------


def test_an_unknown_connection_is_refused_at_publication(world: World) -> None:
    binding = {"connection": "somewhere-else", "method": "GET", "path": "/orders/{order_id}"}
    created = world.tool(binding=binding)
    assert created.status_code == 201, created.text
    response = world.publish(TOOLS, created.json()["tool"]["id"])
    assert failed(response) == (422, "INVALID_TOOL_CONFIGURATION")
    (detail,) = response.json()["error"]["details"]
    assert (detail["loc"], detail["type"]) == (["binding", "connection"], "not_configured")


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("connection-removed", (503, "TOOL_CONNECTION_UNAVAILABLE")),
        ("secret-missing", (503, "TOOL_CONNECTION_UNAVAILABLE")),
        ("kind-disabled", (409, "TOOL_KIND_DISABLED")),
    ],
)
def test_current_operator_settings_apply_to_a_published_agent(
    server: OrdersServer, tmp_path: Path, change: str, expected: tuple[int, str]
) -> None:
    first = World(connections_file(tmp_path / "c.json", server.url))
    with first.api:
        agent = first.agent()
    path: Path | None = tmp_path / "c.json"
    extra: dict[str, Any] = {}
    if change == "connection-removed":
        path = None
    elif change == "secret-missing":
        path = connections_file(tmp_path / "d.json", server.url, secret_env="NOT_SET_ANYWHERE")
    else:
        extra["tools_enabled_kinds"] = ""
    second = World(path, first.persistence, **extra)
    with second.api:
        assert failed(second.run(agent)) == expected
        assert outcome(second.calls(agent)) == [("not_dispatched", False, expected[1])]
    assert server.requests == []


class CannotRecordCalls(InMemoryExecutionHistory):
    async def record_call_started(self, record: ToolInvocationRecord) -> bool:
        raise PersistenceUnavailableError


def test_nothing_is_sent_if_the_call_cannot_be_recorded(
    server: OrdersServer, tmp_path: Path
) -> None:
    history = CannotRecordCalls()
    memory = build_memory_persistence(Settings(_env_file=None, environment="test"))
    bundle = PersistenceBundle(
        memory.repository, history, memory.readiness, tools=memory.tools, tool_invocations=history
    )
    world = World(connections_file(tmp_path / "c.json", server.url), bundle)
    with world.api:
        assert failed(world.run(world.agent())) == (503, "PERSISTENCE_UNAVAILABLE")
    assert server.requests == []


def test_the_connection_is_checked_again_just_before_writing(server: OrdersServer) -> None:
    """A scope that closes while connecting sends nothing (the real transport's last check)."""
    executor = HttpRestExecutor(
        {"orders-test": ToolConnection("orders-test", ToolKind.REST, server.url)}
    )
    config = ToolConfig(
        display_name="t",
        description="d",
        input_schema=INPUT,
        output_schema=OUTPUT,
        side_effect=SideEffect.READ,
        binding={"connection": "orders-test", "method": "GET", "path": "/orders/{order_id}"},
    )
    answers = iter([True, False])  # still open before connecting, closed once connected

    async def send() -> None:
        call = executor.prepare(config, freeze_json_object({"order_id": "1001"}))
        try:
            with pytest.raises(ToolNotDelivered):
                await call.send(
                    timeout_seconds=5, max_result_bytes=100, may_send=lambda: next(answers)
                )
        finally:
            await executor.aclose()

    with asyncio.Runner(loop_factory=selector_loop_factory) as runner:
        runner.run(send())
    assert server.requests == []


# --- privacy and shutdown ------------------------------------------------------------------


def test_no_secret_address_argument_or_response_in_logs_errors_or_history(
    world: World, server: OrdersServer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    agent = world.agent()
    order = "ORDER-SECRET-77aa"
    seen = [world.run(agent, order).text, world.run(agent, "missing").text]
    seen.append(str(world.calls(agent)))
    seen.append(world.api.get(f"{TOOLS}/kinds").text)
    logged = "\n".join(r.getMessage() + str(r.__dict__) for r in caplog.records)
    for text in (*seen, logged):
        for forbidden in (SECRET, server.url, "RESPONSE-SECRET", order):
            assert forbidden not in text
    assert not [r for r in caplog.records if r.name.startswith("httpcore2")]


def test_the_client_is_closed_at_shutdown(server: OrdersServer, tmp_path: Path) -> None:
    world = World(connections_file(tmp_path / "c.json", server.url))
    executor = world.app.state.container.tool_executor
    with world.api:
        assert not executor.is_closed
    assert executor.is_closed


def test_names_but_no_addresses_are_listed(world: World, server: OrdersServer) -> None:
    body = world.api.get(f"{TOOLS}/kinds").json()
    assert body["connections"] == ["orders-test"]
    assert body["implemented_kinds"] == ["python", "rest", "mcp"]
    assert server.url not in str(body)
