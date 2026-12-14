"""Local host for trying agent tool calls (M5 Phases 4 to 9).

The demonstration entry point is ``m5_demo.ps1``, which starts this host.

It registers the trusted Python tool ``add-numbers`` and three agent handlers: ``sum-with-tool``
calls that tool with ``{"a", "b"}``; ``lookup-order`` calls the REST tool ``order-lookup`` with
``{"order_id"}``; ``echo-via-mcp`` calls the MCP tool ``mcp-echo`` with ``{"message"}``.
``tool-runner`` takes ``{"tool", "arguments"}`` and calls that key, so a demonstration can use new
tool keys on every run; the agent version's pins still decide what it may call. You
register the REST and MCP tools through the API. It also starts an orders **test service** on
127.0.0.1:8801 and an **MCP test server** on 127.0.0.1:8802, reached through the connections of
``m5_connections.json``. ``python -m run_agentic serve`` does none of this. The three tool kinds
are enabled **in this host only**; the server default stays off. It needs the ``mcp`` extra.

    .venv\\Scripts\\python.exe scripts\\demo\\m5_tool_host.py --port 8000
    .venv\\Scripts\\python.exe scripts\\demo\\m5_tool_host.py --backend postgresql-test

``.env`` is never read. Storage is in memory by default, so everything is lost when the host stops.
With ``--backend postgresql-test`` it is the disposable database ``run_agentic_test`` (already at
the current revision; this host never migrates), with the test application role from
``.env.test``, loaded by the same settings class the tests use and never printed. Running the test
suite empties that database. The development database cannot be selected. The prompt-capable
offline ``fake`` model provider is enabled; no live provider can be. The
bearer tokens are ``ORDERS_TEST_TOKEN`` and ``MCP_TEST_TOKEN``; one that is not set is made at
random for this run and never shown. Three demo-only routes exist outside ``/api/v1``:

    GET  /demo/counters       calls of add-numbers, and requests each test server received
    POST /demo/mcp-contract   {"changed": true} makes the MCP server advertise a new schema
    POST /demo/tool-policy    {"python_enabled": false} switches Python tools off without a
                              restart (a real server reads RUN_AGENTIC_TOOLS_ENABLED_KINDS)

Orders: ``1001`` and ``1002`` exist, ``bad`` answers without a status (for output validation) and
any other id is a 404. The order ``slow`` and the message
``slow`` are received and not answered in time.
"""

import argparse
import json
import os
import secrets
import sys
import tempfile
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from m5_mcp_server import PORT as MCP_PORT  # noqa: E402 - beside this script
from m5_mcp_server import McpDemoServer  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from run_agentic.application.python_handlers import HandlerRequest, HandlerResult  # noqa: E402
from run_agentic.core.config import Settings  # noqa: E402
from run_agentic.domain.json_types import JsonObject, thaw_json  # noqa: E402
from run_agentic.domain.tools import ToolKind  # noqa: E402
from run_agentic.main import create_app  # noqa: E402

CONNECTIONS_FILE = Path(__file__).with_name("m5_connections.json")
ORDERS_PORT = 8801  # the port named in m5_connections.json
ORDERS = {
    "1001": {"order_id": "1001", "status": "shipped", "total": 42.5},
    "1002": {"order_id": "1002", "status": "processing", "total": 17},
    "bad": {"order_id": "bad"},
}


class OrdersService(ThreadingHTTPServer):
    """The demo's remote system: counts every request it receives."""

    daemon_threads = True
    allow_reuse_address = False  # on Windows, reuse would let two hosts share the port

    def __init__(self, token: str, port: int = ORDERS_PORT) -> None:
        super().__init__(("127.0.0.1", port), _OrdersHandler)
        self.token = token
        self.received = 0
        self.release = threading.Event()  # set on shutdown, to end "slow" requests

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a caller that gave up on "slow" is expected


class _OrdersHandler(BaseHTTPRequestHandler):
    server: OrdersService

    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        self.server.received += 1  # counted on receipt, before any answer
        order_id = self.path.rsplit("/", 1)[-1]
        if self.headers.get("Authorization") != f"Bearer {self.server.token}":
            return self._answer(401, {"error": "unauthorized"})
        if order_id == "slow":
            self.server.release.wait(30)
            return self._answer(200, {"order_id": "slow", "status": "shipped"})
        order = ORDERS.get(order_id)
        return self._answer(200 if order else 404, order or {"error": "not found"})

    def _answer(self, status: int, body: object) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class ToolPolicyRequest(BaseModel):
    python_enabled: bool


class McpContractRequest(BaseModel):
    changed: bool


async def sum_with_tool(request: HandlerRequest) -> HandlerResult:
    assert request.tools is not None  # noqa: S101 - provided to every registered-agent execution
    result = await request.tools.invoke(
        "add-numbers", {"a": request.input["a"], "b": request.input["b"]}
    )
    data = result.data  # untrusted: schema-checked, and used only as data
    return HandlerResult({"sum": data["sum"]})  # type: ignore[call-overload,index]


async def lookup_order(request: HandlerRequest) -> HandlerResult:
    assert request.tools is not None  # noqa: S101 - provided to every registered-agent execution
    result = await request.tools.invoke("order-lookup", {"order_id": request.input["order_id"]})
    return HandlerResult({"order": thaw_json(result.data)})  # untrusted, schema-checked data


async def echo_via_mcp(request: HandlerRequest) -> HandlerResult:
    assert request.tools is not None  # noqa: S101 - provided to every registered-agent execution
    result = await request.tools.invoke("mcp-echo", {"message": request.input["message"]})
    return HandlerResult({"echo": thaw_json(result.data)})  # untrusted, schema-checked data


async def tool_runner(request: HandlerRequest) -> HandlerResult:
    """Demonstration only: a real handler calls fixed, named tools."""
    assert request.tools is not None  # noqa: S101 - provided to every registered-agent execution
    result = await request.tools.invoke(
        str(request.input["tool"]),
        thaw_json(request.input["arguments"]),  # type: ignore[arg-type]
    )
    return HandlerResult({"result": thaw_json(result.data)})  # untrusted, schema-checked data


def build(settings: Settings, orders: OrdersService, mcp: McpDemoServer) -> FastAPI:
    calls = {"add_numbers_calls": 0}

    async def add_numbers(arguments: JsonObject) -> object:
        calls["add_numbers_calls"] += 1
        return {"sum": arguments["a"] + arguments["b"]}  # type: ignore[operator]

    app = create_app(
        settings,
        python_handlers={
            "sum-with-tool": sum_with_tool,
            "lookup-order": lookup_order,
            "echo-via-mcp": echo_via_mcp,
            "tool-runner": tool_runner,
        },
        python_tools={"add-numbers": add_numbers},
    )

    async def counters() -> dict[str, object]:
        return calls | {"orders_requests": orders.received, "mcp_requests": dict(mcp.counts)}

    async def mcp_contract(request: McpContractRequest) -> dict[str, bool]:
        mcp.changed = request.changed
        return {"changed": request.changed}

    async def tool_policy(request: ToolPolicyRequest) -> dict[str, bool]:
        factory = app.state.container.tool_invokers
        python = {ToolKind.PYTHON}
        enabled = factory.policy.enabled_kinds
        kinds = enabled | python if request.python_enabled else enabled - python
        factory.policy = replace(factory.policy, enabled_kinds=kinds)
        return {"python_enabled": request.python_enabled}

    app.add_api_route("/demo/counters", counters, methods=["GET"], tags=["Demo only"])
    app.add_api_route("/demo/mcp-contract", mcp_contract, methods=["POST"], tags=["Demo only"])
    app.add_api_route("/demo/tool-policy", tool_policy, methods=["POST"], tags=["Demo only"])
    return app


def test_database() -> dict[str, Any]:
    """Settings for ``run_agentic_test`` only: the loader refuses a name not ending in _test."""
    sys.path.insert(0, str(ROOT / "tests"))
    from support.database_settings import IntegrationTestDatabaseSettings

    pg = IntegrationTestDatabaseSettings()  # type: ignore[call-arg]
    return {
        "repository_backend": "postgresql",
        "database_host": pg.host,
        "database_port": pg.port,
        "database_name": pg.name,
        "database_user": pg.app_user,
        "database_password": pg.app_password.get_secret_value(),
    }


def connections_for(orders_port: int, mcp_port: int) -> Path:
    """``m5_connections.json`` with other loopback ports (automated tests, a second host)."""
    document = json.loads(CONNECTIONS_FILE.read_text(encoding="utf-8"))
    rest, mcp = document["connections"]
    rest["base_url"] = f"http://127.0.0.1:{orders_port}"
    mcp["url"] = f"http://127.0.0.1:{mcp_port}/mcp"
    path = Path(tempfile.mkdtemp(prefix="m5-host-")) / "connections.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--backend", choices=["memory", "postgresql-test"], default="memory")
    parser.add_argument("--orders-port", type=int, default=ORDERS_PORT)
    parser.add_argument("--mcp-port", type=int, default=MCP_PORT)
    args = parser.parse_args(argv)
    connections = CONNECTIONS_FILE
    if (args.orders_port, args.mcp_port) != (ORDERS_PORT, MCP_PORT):
        connections = connections_for(args.orders_port, args.mcp_port)
    storage: dict[str, Any] = {"repository_backend": "memory"}
    if args.backend == "postgresql-test":
        storage = test_database()
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        tools_enabled_kinds="python,rest,mcp",
        tools_connections_file=connections,
        llm_providers="fake",
        llm_allowed_models="fake:*",
        **storage,
    )
    print(f"storage: {args.backend}; open http://127.0.0.1:{args.port}/docs", flush=True)
    token = os.environ.setdefault("ORDERS_TEST_TOKEN", secrets.token_urlsafe(16))
    orders = OrdersService(token, args.orders_port)
    mcp = McpDemoServer(
        os.environ.setdefault("MCP_TEST_TOKEN", secrets.token_urlsafe(16)), args.mcp_port
    )
    threading.Thread(target=orders.serve_forever, daemon=True).start()
    try:
        uvicorn.run(  # the same selector loop as the launcher (psycopg async needs it on Windows)
            build(settings, orders, mcp),
            host="127.0.0.1",
            port=args.port,
            log_level="warning",
            loop="run_agentic.loops:selector_loop_factory",
        )
    finally:
        orders.release.set()
        orders.shutdown()
        orders.server_close()
        mcp.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
