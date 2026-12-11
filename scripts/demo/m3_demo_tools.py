"""Helper for ``m3_demo.ps1``: database identity, migration, and server process control.

Everything here targets the disposable **test** database. Credentials are loaded through the
existing ``IntegrationTestDatabaseSettings`` (``.env.test``) and are never printed; every command
prints one JSON object with non-secret facts. Commands:

    identity   verify (server side) that the connection is the disposable test database
    migrate    Alembic upgrade to head as the TEST MIGRATOR role (programmatic, never the dev DB)
    revision   read the applied revision as the TEST APPLICATION role
    start      start ``python -m run_agentic serve`` as the test application role
    stop       gracefully stop the process recorded in a pid file and verify the shutdown
"""

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "src")]

from alembic import command  # noqa: E402
from sqlalchemy import text  # noqa: E402
from support.database_settings import IntegrationTestDatabaseSettings  # noqa: E402
from support.live_server import server_environment  # noqa: E402
from support.postgres import alembic_config, migration_target, sync_engine  # noqa: E402

from run_agentic.infrastructure.postgres.disposable_guard import (  # noqa: E402
    ensure_destructive_allowed,
)


def _settings() -> IntegrationTestDatabaseSettings:
    return IntegrationTestDatabaseSettings()  # type: ignore[call-arg]


def _emit(**facts: Any) -> None:
    print(json.dumps(facts))


def identity() -> int:
    pg = _settings()
    engine = sync_engine(pg, role="migrator")
    try:
        with engine.connect() as connection:
            # connected database name, login role and disposable marker must all agree
            ensure_destructive_allowed(connection, migration_target(pg))
            database, role = connection.execute(
                text("SELECT current_database(), session_user")
            ).one()
    finally:
        engine.dispose()
    _emit(database=database, login_role=role, disposable=True)
    return 0


def _revision(pg: IntegrationTestDatabaseSettings) -> str | None:
    engine = sync_engine(pg, role="app")
    try:
        with engine.connect() as connection:
            user = connection.execute(text("SELECT session_user")).scalar_one()
            assert user == pg.app_user  # noqa: S101 - the runtime role, not the migrator
            rows = connection.execute(text("SELECT version_num FROM run_core.alembic_version"))
            versions = list(rows.scalars())
    finally:
        engine.dispose()
    return versions[0] if len(versions) == 1 else None


def migrate() -> int:
    pg = _settings()
    command.upgrade(alembic_config(migration_target(pg)), "head")
    _emit(role=pg.migrator_user, revision=_revision(pg))
    return 0


def revision() -> int:
    pg = _settings()
    _emit(role=pg.app_user, revision=_revision(pg))
    return 0


def _alive(pid: int) -> bool:
    out = subprocess.run(  # noqa: S603
        ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],  # noqa: S607
        capture_output=True, text=True, check=False,
    ).stdout  # fmt: skip
    return f'"{pid}"' in out


def _port_open(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def start(port: int, pidfile: Path) -> int:
    pg = _settings()
    workdir = Path(tempfile.mkdtemp(prefix="m3-demo-"))  # empty cwd: no .env can be picked up
    log = workdir / "server.log"
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0  # type: ignore[attr-defined]
    with log.open("wb") as sink:
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "run_agentic", "serve", "--host", "127.0.0.1",
             "--port", str(port)],
            env=server_environment(pg), cwd=workdir, stdin=subprocess.DEVNULL,
            stdout=sink, stderr=subprocess.STDOUT, creationflags=flags,
        )  # fmt: skip
    pidfile.write_text(json.dumps({"pid": process.pid, "port": port, "log": str(log)}))
    _emit(pid=process.pid, port=port, role=pg.app_user)
    return 0


def stop(pidfile: Path, timeout: float) -> int:
    info = json.loads(pidfile.read_text())
    pid, port, log = int(info["pid"]), int(info["port"]), Path(info["log"])
    was_running = _alive(pid)
    graceful_signal = False
    if was_running:
        try:
            os.kill(pid, signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGINT)  # type: ignore[attr-defined]
            graceful_signal = True
        except OSError:
            graceful_signal = False
    deadline = time.monotonic() + timeout
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.25)
    forced = _alive(pid)
    if forced:  # only the process this demo started, by its recorded pid
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=False)  # noqa: S603, S607
        time.sleep(1)
    output = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    _emit(
        pid=pid,
        was_running=was_running,
        signal_delivered=graceful_signal,
        lifecycle_completed="application stopped" in output,
        exited=not _alive(pid),
        forced=forced,
        port_released=not _port_open(port),
    )
    pidfile.unlink(missing_ok=True)
    return 0 if not forced else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("identity", "migrate", "revision"):
        commands.add_parser(name)
    starter = commands.add_parser("start")
    starter.add_argument("--port", type=int, required=True)
    starter.add_argument("--pidfile", type=Path, required=True)
    stopper = commands.add_parser("stop")
    stopper.add_argument("--pidfile", type=Path, required=True)
    stopper.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()
    if args.command == "start":
        return start(args.port, args.pidfile)
    if args.command == "stop":
        return stop(args.pidfile, args.timeout)
    return {"identity": identity, "migrate": migrate, "revision": revision}[args.command]()


if __name__ == "__main__":
    raise SystemExit(main())
