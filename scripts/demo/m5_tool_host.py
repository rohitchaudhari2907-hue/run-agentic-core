"""Local host for trying agent tool calls (M5 Phases 4 to 7).

It registers the trusted Python tool ``add-numbers`` and three agent handlers: ``sum-with-tool``
calls that tool with ``{"a", "b"}``; ``lookup-order`` calls the REST tool ``order-lookup`` with
``{"order_id"}``; ``echo-via-mcp`` calls the MCP tool ``mcp-echo`` with ``{"message"}``. You
register the REST and MCP tools through the API. It also starts an orders **test service** on
127.0.0.1:8801 and an **MCP test server** on 127.0.0.1:8802, reached through the connections of
``m5_connections.json``. ``python -m run_agentic serve`` does none of this. The three tool kinds
are enabled **in this host only**; the server default stays off. It needs the ``mcp`` extra.

    .venv\\Scripts\\python.exe scripts\\demo\\m5_tool_host.py --port 8000

Storage is in memory and ``.env`` is not read, so everything is lost when the host stops. The
bearer tokens are ``ORDERS_TEST_TOKEN`` and ``MCP_TEST_TOKEN``; one that is not set is made at
random for this run and never shown. Three demo-only routes exist outside ``/api/v1``:

    GET  /demo/counters       calls of add-numbers, and requests each test server received
    POST /demo/mcp-contract   {"changed": true} makes the MCP server advertise a new schema
    POST /demo/tool-policy    {"python_enabled": false} switches Python tools off without a
                              restart (a real server reads RUN_AGENTIC_TOOLS_ENABLED_KINDS)

Orders: ``1001`` and ``1002`` exist and any other id is a 404. The order ``slow`` and the message
``slow`` are received and not answered in time.
"""

import argparse
import json
import os
import secrets
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from m5_mcp_server import McpDemoServer  # noqa: E402 - beside this script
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
}


class OrdersService(ThreadingHTTPServer):
    """The demo's remote system: counts every request it receives."""

    daemon_threads = True
    allow_reuse_address = False  # on Windows, reuse would let two hosts share the port

    def __init__(self, token: str) -> None:
        super().__init__(("127.0.0.1", ORDERS_PORT), _OrdersHandler)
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        repository_backend="memory",
        tools_enabled_kinds="python,rest,mcp",
        tools_connections_file=CONNECTIONS_FILE,
    )
    token = os.environ.setdefault("ORDERS_TEST_TOKEN", secrets.token_urlsafe(16))
    orders = OrdersService(token)
    mcp = McpDemoServer(os.environ.setdefault("MCP_TEST_TOKEN", secrets.token_urlsafe(16)))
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
