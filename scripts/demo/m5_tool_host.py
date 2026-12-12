"""Local host for trying agent tool calls (M5 Phases 4 and 5).

It registers one trusted Python tool, ``add-numbers``, and one agent handler, ``sum-with-tool``,
which calls that tool with the execution's ``{"a", "b"}`` input. ``python -m run_agentic serve``
registers neither. Python tools are enabled **in this host only**; the server default stays off.

    .venv\\Scripts\\python.exe scripts\\demo\\m5_tool_host.py --port 8000

Storage is in memory and ``.env`` is not read, so everything is lost when the host stops. Two
demo-only routes exist outside ``/api/v1``:

    GET  /demo/counters       how often the add-numbers function was actually called
    POST /demo/tool-policy    {"python_enabled": false} switches Python tools off without a
                              restart (a real server reads RUN_AGENTIC_TOOLS_ENABLED_KINDS)
"""

import argparse
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from run_agentic.application.python_handlers import HandlerRequest, HandlerResult  # noqa: E402
from run_agentic.core.config import Settings  # noqa: E402
from run_agentic.domain.json_types import JsonObject  # noqa: E402
from run_agentic.domain.tools import ToolKind  # noqa: E402
from run_agentic.main import create_app  # noqa: E402


class ToolPolicyRequest(BaseModel):
    python_enabled: bool


async def sum_with_tool(request: HandlerRequest) -> HandlerResult:
    assert request.tools is not None  # noqa: S101 - provided to every registered-agent execution
    result = await request.tools.invoke(
        "add-numbers", {"a": request.input["a"], "b": request.input["b"]}
    )
    data = result.data  # untrusted: schema-checked, and used only as data
    return HandlerResult({"sum": data["sum"]})  # type: ignore[call-overload,index]


def build(settings: Settings) -> FastAPI:
    calls = {"add_numbers_calls": 0}

    async def add_numbers(arguments: JsonObject) -> object:
        calls["add_numbers_calls"] += 1
        return {"sum": arguments["a"] + arguments["b"]}  # type: ignore[operator]

    app = create_app(
        settings,
        python_handlers={"sum-with-tool": sum_with_tool},
        python_tools={"add-numbers": add_numbers},
    )

    async def counters() -> dict[str, int]:
        return dict(calls)

    async def tool_policy(request: ToolPolicyRequest) -> dict[str, bool]:
        factory = app.state.container.tool_invokers
        kinds = frozenset({ToolKind.PYTHON}) if request.python_enabled else frozenset()
        factory.policy = replace(factory.policy, enabled_kinds=kinds)
        return {"python_enabled": request.python_enabled}

    app.add_api_route("/demo/counters", counters, methods=["GET"], tags=["Demo only"])
    app.add_api_route("/demo/tool-policy", tool_policy, methods=["POST"], tags=["Demo only"])
    return app


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        repository_backend="memory",
        tools_enabled_kinds="python",
    )
    uvicorn.run(  # the same selector loop as the launcher (psycopg async needs it on Windows)
        build(settings),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
        loop="run_agentic.loops:selector_loop_factory",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
