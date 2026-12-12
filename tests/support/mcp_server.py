"""A real loopback Streamable HTTP MCP server for tests, built on the SDK's low-level server.

It runs uvicorn in a thread on a selector loop and counts every request it receives by JSON-RPC
method (``server/discover``, ``initialize``, ``tools/list``, ``tools/call``; ``GET``/``DELETE`` by
HTTP method). The advertised contract and the failures are set through attributes; the ``message``
argument of a call selects what the tool does.

``serve=False`` binds the port without listening, so connections are refused.
"""

import asyncio
import json
import socket
import threading
import time
from collections import Counter
from typing import Any

import mcp_types as types
import uvicorn
from mcp import MCPError
from mcp.server.lowlevel import Server

from run_agentic.loops import selector_loop_factory

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
    "additionalProperties": False,
}
OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
}


class McpTestServer:
    def __init__(self, *, serve: bool = True) -> None:
        self.counts: Counter[str] = Counter()
        self.call_headers: dict[str, str] = {}
        self.release = threading.Event()  # ends the "slow" behaviour
        self.cancelled = threading.Event()  # the server saw a slow call abandoned
        # --- what is advertised ---
        self.input_schema = INPUT_SCHEMA
        self.output_schema: dict[str, Any] | None = OUTPUT_SCHEMA
        self.description = "Echoes a message."
        self.tool_name = "echo"
        # --- how HTTP misbehaves ---
        self.legacy_only = False  # reject server/discover, as an older server does
        self.on_call: str | None = None  # "redirect" | "500" | "404" | "gzip"
        self.on_list: str | None = None  # "slow"
        self.slow_close = False  # hold the DELETE that ends a legacy session
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._socket.getsockname()[1]}/mcp"
        self._uvicorn: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        if serve:
            self.start()

    @property
    def calls(self) -> int:
        return self.counts["tools/call"]

    def start(self) -> None:
        sdk: Server[Any] = Server("test", on_list_tools=self._list, on_call_tool=self._call)
        inner = sdk.streamable_http_app()
        config = uvicorn.Config(self._app(inner), log_config=None, timeout_graceful_shutdown=1)
        server = self._uvicorn = uvicorn.Server(config)
        self._socket.listen()

        def run() -> None:
            asyncio.run(server.serve(sockets=[self._socket]), loop_factory=selector_loop_factory)

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "MCP test server did not start"
            time.sleep(0.01)

    def close(self) -> None:
        self.release.set()
        if self._uvicorn is not None and self._thread is not None:
            self._uvicorn.should_exit = True
            self._thread.join(10)
            assert not self._thread.is_alive(), "MCP test server did not stop"
        self._socket.close()

    # --- MCP handlers -----------------------------------------------------------------------

    async def _list(self, context: Any, params: Any) -> types.ListToolsResult:
        if self.on_list == "slow":
            await self._wait()
        tool = types.Tool(
            name=self.tool_name,
            description=self.description,
            input_schema=self.input_schema,
            output_schema=self.output_schema,
        )
        return types.ListToolsResult(tools=[tool])

    async def _wait(self) -> None:
        try:
            while not self.release.is_set():  # noqa: ASYNC110 - set from the test thread
                await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise

    async def _call(self, context: Any, params: Any) -> types.CallToolResult:
        message = str((params.arguments or {}).get("message", ""))
        if message == "slow":
            await self._wait()
        if message == "rpc-invalid":
            raise MCPError(code=types.INVALID_PARAMS, message="SERVER-SECRET-TEXT")
        if message == "rpc-internal":
            raise MCPError(code=types.INTERNAL_ERROR, message="SERVER-SECRET-TEXT")
        block: Any = types.TextContent(type="text", text=message)
        structured: Any = {"message": message}
        if message in ("text", "tool-error", "image"):
            structured = None
        if message == "image":
            block = types.ImageContent(type="image", data="aGk=", mime_type="image/png")
        if message == "big":
            structured = {"message": "x" * 5000}
        if message == "huge":
            structured = {"message": "x" * 2_000_000}
        if message == "bad-output":
            structured = {"message": 5}
        return types.CallToolResult(
            content=[block], structured_content=structured, is_error=message == "tool-error"
        )

    # --- HTTP -------------------------------------------------------------------------------

    def _app(self, inner: Any) -> Any:
        async def respond(send: Any, status: int, body: bytes, **headers: str) -> None:
            raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
            await send({"type": "http.response.start", "status": status, "headers": raw})
            await send({"type": "http.response.body", "body": body})

        async def app(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] != "http":
                return await inner(scope, receive, send)
            body = b""
            while True:
                event = await receive()
                body += event.get("body", b"")
                if not event.get("more_body"):
                    break
            request = json.loads(body) if body else {}
            method = request.get("method") or scope["method"]
            self.counts[method] += 1
            if method == "DELETE" and self.slow_close:
                await self._wait()
            if scope["path"] == "/elsewhere":
                return await respond(send, 500, b"")
            if method == "tools/call":
                self.call_headers = {k.decode(): v.decode() for k, v in scope["headers"]}
                if self.on_call == "redirect":
                    return await respond(send, 307, b"", location="/elsewhere")
                if self.on_call in ("500", "404"):
                    return await respond(send, int(self.on_call), b"")
                if self.on_call == "gzip":
                    return await respond(
                        send, 200, b"x", content_type="application/json", content_encoding="gzip"
                    )
            if self.legacy_only and method == "server/discover":
                error = {"code": types.METHOD_NOT_FOUND, "message": "no"}
                reply = {"jsonrpc": "2.0", "id": request["id"], "error": error}
                return await respond(
                    send, 200, json.dumps(reply).encode(), content_type="application/json"
                )
            replayed = False

            async def again() -> Any:
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await inner(scope, again, send)

        return app
