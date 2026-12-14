"""The demo's MCP server: one tool, ``echo``, over Streamable HTTP on 127.0.0.1:8802.

It counts requests by JSON-RPC method. The message ``slow`` is received and not answered in time.
``changed = True`` alters the advertised input schema, to show that a published pin refuses it.
"""

import asyncio
import json
import socket
import threading
from collections import Counter
from typing import Any

import mcp_types as types
import uvicorn
from mcp.server.lowlevel import Server

from run_agentic.loops import selector_loop_factory

PORT = 8802  # the port named in m5_connections.json
_PROPERTIES = {"message": {"type": "string"}}


class McpDemoServer:
    def __init__(self, token: str, port: int = PORT) -> None:
        self.token = token
        self.counts: Counter[str] = Counter()
        self.changed = False
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", port))  # fails here, clearly, if the port is taken
        self._socket.listen()
        sdk: Server[Any] = Server("demo", on_list_tools=self._list, on_call_tool=self._call)
        config = uvicorn.Config(
            self._app(sdk.streamable_http_app()), log_config=None, timeout_graceful_shutdown=1
        )
        self._uvicorn = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        serving = self._uvicorn.serve(sockets=[self._socket])
        asyncio.run(serving, loop_factory=selector_loop_factory)

    def close(self) -> None:
        self._uvicorn.should_exit = True
        self._thread.join(5)
        self._socket.close()

    async def _list(self, context: Any, params: Any) -> types.ListToolsResult:
        properties = dict(_PROPERTIES)
        if self.changed:
            properties["shout"] = {"type": "boolean"}
        tool = types.Tool(
            name="echo",
            description="Echoes a message.",
            input_schema={"type": "object", "properties": properties, "required": ["message"]},
            output_schema={"type": "object", "properties": _PROPERTIES, "required": ["message"]},
        )
        return types.ListToolsResult(tools=[tool])

    async def _call(self, context: Any, params: Any) -> types.CallToolResult:
        message = str((params.arguments or {}).get("message", ""))
        if message == "slow":
            await asyncio.sleep(30)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=message)],
            structured_content={"message": message},
        )

    def _app(self, inner: Any) -> Any:
        """Count each request by method and require the bearer token."""

        async def app(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] != "http":
                return await inner(scope, receive, send)
            body = b""
            while True:
                event = await receive()
                body += event.get("body", b"")
                if not event.get("more_body"):
                    break
            method = json.loads(body).get("method") if body else None
            self.counts[method or scope["method"]] += 1
            headers = dict(scope["headers"])
            if headers.get(b"authorization") != f"Bearer {self.token}".encode():
                await send({"type": "http.response.start", "status": 401, "headers": []})
                return await send({"type": "http.response.body", "body": b""})
            replayed = False

            async def again() -> Any:
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await inner(scope, again, send)

        return app
