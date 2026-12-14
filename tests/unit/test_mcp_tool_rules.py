"""MCP binding rules, the guard's single-send rule and the missing extra. No sockets."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from run_agentic.api.container import build_tool_connections
from run_agentic.core.config import Settings
from run_agentic.domain.tools import ToolKind, binding_issues
from run_agentic.infrastructure.tool_connections_file import ToolConnectionsError


@pytest.mark.parametrize("tool", ["echo", "a.b-c_d/e", "x" * 128])
def test_acceptable_mcp_bindings(tool: str) -> None:
    assert not binding_issues(ToolKind.MCP, {"connection": "svc", "tool": tool})


@pytest.mark.parametrize(
    ("binding", "location"),
    [
        ({"connection": "svc"}, ("binding",)),
        ({"connection": "svc", "tool": "t", "url": "http://x"}, ("binding",)),
        ({"connection": "svc", "tool": "t", "command": "run"}, ("binding",)),
        ({"connection": "http://x", "tool": "t"}, ("binding", "connection")),
        ({"connection": "svc", "tool": ""}, ("binding", "tool")),
        ({"connection": "svc", "tool": "a b"}, ("binding", "tool")),
        ({"connection": "svc", "tool": "x" * 129}, ("binding", "tool")),
        ({"connection": "svc", "tool": 1}, ("binding", "tool")),
    ],
)
def test_refused_mcp_bindings(binding: dict[str, Any], location: tuple[str, ...]) -> None:
    assert location in [i.loc for i in binding_issues(ToolKind.MCP, binding)]


async def test_the_guard_never_sends_a_second_tools_call() -> None:
    pytest.importorskip("mcp")
    import httpx2

    from run_agentic.infrastructure.mcp_tool_executor import _Guard, _Stopped

    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, stream=httpx2.ByteStream(b"{}"))

    guard = _Guard(httpx2.MockTransport(answer), max_bytes=100, may_call=lambda: True)

    def request(method: str) -> httpx2.Request:
        return httpx2.Request("POST", "http://127.0.0.1/mcp", json={"method": method})

    await guard.handle_async_request(request("tools/list"))
    await guard.handle_async_request(request("tools/call"))
    with pytest.raises(_Stopped):
        await guard.handle_async_request(request("tools/call"))
    assert len(sent) == 2


def test_mcp_connections_without_the_extra_stop_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "connections.json"
    entry = {"name": "svc", "kind": "mcp", "url": "http://127.0.0.1:8802/mcp"}
    path.write_text(json.dumps({"connections": [entry]}), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "run_agentic.infrastructure.mcp_tool_executor", None)
    settings = Settings(_env_file=None, environment="test", tools_connections_file=path)
    with pytest.raises(ToolConnectionsError, match=r"run-agentic-core\[mcp\]"):
        build_tool_connections(settings)
