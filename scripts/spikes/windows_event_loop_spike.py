"""Windows event-loop compatibility spike for async PostgreSQL (M3 decision D1).

Runs the same probe (psycopg + SQLAlchemy async connection) through every way this project is
started on Windows and prints one line per path:

  1. asyncio.run, default loop            4. uvicorn --reload (subprocess mode)
  2. Starlette TestClient, default loop   5. uvicorn --loop <selector factory>   (candidate fix)
  3. uvicorn, default flags               6. TestClient with a selector loop     (candidate fix)

Connection source (never printed):
  --source libpq-env   PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD (all optional but user/db)
  --source env-test    the *application* role from .env.test / RUN_AGENTIC_TEST_DB_* variables

Usage (from the repository root):
  uv run python scripts/spikes/windows_event_loop_spike.py --source env-test
"""

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests"))

import windows_event_loop_spike_app as spike_app  # noqa: E402


def connection_environment(source: str) -> dict[str, str]:
    if source == "env-test":
        from support.database_settings import IntegrationTestDatabaseSettings

        settings = IntegrationTestDatabaseSettings()  # type: ignore[call-arg]
        return {
            "SPIKE_HOST": settings.host,
            "SPIKE_PORT": str(settings.port),
            "SPIKE_DBNAME": settings.name,
            "SPIKE_USER": settings.app_user,
            "SPIKE_PASSWORD": settings.app_password.get_secret_value(),
        }
    return {
        "SPIKE_HOST": os.environ.get("PGHOST", "127.0.0.1"),
        "SPIKE_PORT": os.environ.get("PGPORT", "5432"),
        "SPIKE_DBNAME": os.environ["PGDATABASE"],
        "SPIKE_USER": os.environ["PGUSER"],
        "SPIKE_PASSWORD": os.environ.get("PGPASSWORD", ""),
    }


def run_asyncio(*, selector: bool) -> dict[str, str]:
    factory = asyncio.SelectorEventLoop if selector else None
    return asyncio.run(spike_app.probe(), loop_factory=factory)


def run_test_client(*, selector: bool) -> dict[str, str]:
    from fastapi.testclient import TestClient

    options = {"loop_factory": asyncio.SelectorEventLoop} if selector else {}
    with TestClient(spike_app.app, backend_options=options) as client:
        return client.get("/probe").json()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def run_uvicorn(extra_args: list[str]) -> dict[str, str]:
    port = _free_port()
    log = tempfile.TemporaryFile()  # noqa: SIM115 - closed in finally
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "--app-dir",
        str(HERE),
        "windows_event_loop_spike_app:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
        *extra_args,
    ]
    process = subprocess.Popen(command, stdout=log, stderr=log, cwd=HERE)  # noqa: S603
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.poll() is not None:
                return {"loop": "-", "psycopg": "server-exited", "sqlalchemy": "server-exited"}
            try:
                url = f"http://127.0.0.1:{port}/probe"
                with urllib.request.urlopen(url, timeout=10) as response:
                    return json.loads(response.read())
            except OSError:
                time.sleep(0.4)
        return {"loop": "-", "psycopg": "timeout", "sqlalchemy": "timeout"}
    finally:
        # Terminate only the process tree started here.
        subprocess.run(  # noqa: S603
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
            check=False,
        )
        log.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", choices=["libpq-env", "env-test"], default="libpq-env")
    args = parser.parse_args()
    os.environ.update(connection_environment(args.source))

    paths = [
        ("1 asyncio.run, default loop", lambda: run_asyncio(selector=False)),
        ("2 TestClient, default loop", lambda: run_test_client(selector=False)),
        ("3 uvicorn, default flags", lambda: run_uvicorn([])),
        ("4 uvicorn --reload", lambda: run_uvicorn(["--reload"])),
        (
            "5 uvicorn --loop <selector factory>",
            lambda: run_uvicorn(["--loop", "windows_event_loop_spike_app:selector_loop_factory"]),
        ),
        ("6 TestClient, selector loop", lambda: run_test_client(selector=True)),
    ]
    print(f"{'path':40} {'loop':28} {'psycopg':20} sqlalchemy")
    for label, run in paths:
        try:
            result = run()
        except Exception as exc:
            result = {"loop": "-", "psycopg": f"harness:{type(exc).__name__}", "sqlalchemy": "-"}
        print(f"{label:40} {result['loop']:28} {result['psycopg']:20} {result['sqlalchemy']}")


if __name__ == "__main__":
    main()
