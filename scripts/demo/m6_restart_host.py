"""The launcher for the M6 restart proof: the normal server on the disposable test database.

The workflows of the proof use built-in runtimes only (a ``workflow`` supervisor and a ``llm``
child on the offline ``fake`` model), so no demo handlers are registered: this is
``python -m run_agentic serve`` with the settings the walkthrough needs, so no password has to be
typed or exported in a shell.

    .venv\\Scripts\\python.exe scripts\\demo\\m6_restart_host.py --port 8000

* Storage is ``run_agentic_test`` (already at revision 0006; this host never migrates). The loader
  that reads the test credentials refuses a database name that does not end in ``_test``; the
  development database cannot be selected. Nothing secret is printed.
* ``execution_recovery_grace_seconds`` is 0, so a run is reconciled as soon as its own deadline
  has passed. Recovery runs at every start of this host (the normal startup recovery).
* The offline ``fake`` provider is enabled (model ``hang`` never answers). No live provider can be.
* One Python handler, ``nap`` (sleeps ``seconds`` and returns), is registered for the Phase 6
  walkthrough: a step that uses up a supervisor's time without failing. A step needs half a
  second of remaining time to start (instead of 0.1), so that the "no time left for the next
  step" case of the walkthrough is repeatable. Both exist only in this demo host.
* The process id is written to ``%TEMP%\\m6-restart-host.pid`` so that the walkthrough can end the
  process without a shutdown hook, which is what a crash is.
"""

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dataclasses import replace  # noqa: E402

import uvicorn  # noqa: E402

from run_agentic.application.python_handlers import HandlerRequest, HandlerResult  # noqa: E402
from run_agentic.core.config import Settings  # noqa: E402
from run_agentic.main import create_app  # noqa: E402

PID_FILE = Path(tempfile.gettempdir()) / "m6-restart-host.pid"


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


async def nap(request: HandlerRequest) -> HandlerResult:
    """Sleeps for ``seconds`` and returns; the Phase 6 walkthrough's slow first step."""
    await asyncio.sleep(float(request.input.get("seconds", 0)))  # type: ignore[arg-type]
    return HandlerResult({"napped": True})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_providers="fake",
        llm_allowed_models="fake:*",
        execution_recovery_grace_seconds=0,
        **test_database(),
    )
    PID_FILE.write_text(str(os.getpid()), encoding="ascii")
    print(f"storage: run_agentic_test; open http://127.0.0.1:{args.port}/docs", flush=True)
    app = create_app(settings, python_handlers={"nap": nap})
    executor = app.state.container.executor
    executor._delegation_policy = replace(executor._delegation_policy, min_slice_seconds=0.5)
    uvicorn.run(  # the same selector loop as the launcher (psycopg async needs it on Windows)
        app,
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
        loop="run_agentic.loops:selector_loop_factory",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
