"""Local host that registers one trusted Python tool, ``add-numbers`` (M5 Phase 4).

``python -m run_agentic serve`` registers no Python tools, so a Python tool version cannot be
published there. This host embeds the same application with one function, so the registry can be
tried in Swagger. Nothing over HTTP runs the function: there is no invoke endpoint, and agents do
not call tools until Phase 5.

    .venv\\Scripts\\python.exe scripts\\demo\\m5_tool_host.py --port 8000

Storage is in memory and ``.env`` is not read, so everything is lost when the host stops.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import uvicorn  # noqa: E402

from run_agentic.core.config import Settings  # noqa: E402
from run_agentic.domain.json_types import JsonObject  # noqa: E402
from run_agentic.main import create_app  # noqa: E402


async def add_numbers(arguments: JsonObject) -> object:
    return {"sum": arguments["a"] + arguments["b"]}  # type: ignore[operator]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        repository_backend="memory",
    )
    uvicorn.run(  # the same selector loop as the launcher (psycopg async needs it on Windows)
        create_app(settings, python_tools={"add-numbers": add_numbers}),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
        loop="run_agentic.loops:selector_loop_factory",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
