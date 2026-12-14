"""Run the real launcher (``python -m run_agentic serve``) as a separate OS process.

The process gets its database settings from environment variables only (never printed), and runs
in an empty working directory so that no developer ``.env`` file can be picked up.
"""

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from support.database_settings import IntegrationTestDatabaseSettings


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def server_environment(
    pg: IntegrationTestDatabaseSettings, **overrides: str | None
) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("RUN_AGENTIC_")}
    env.update(
        PYTHONUNBUFFERED="1",
        RUN_AGENTIC_ENVIRONMENT="test",
        RUN_AGENTIC_REPOSITORY_BACKEND="postgresql",
        RUN_AGENTIC_DATABASE_HOST=pg.host,
        RUN_AGENTIC_DATABASE_PORT=str(pg.port),
        RUN_AGENTIC_DATABASE_NAME=pg.name,
        RUN_AGENTIC_DATABASE_USER=pg.app_user,
        RUN_AGENTIC_DATABASE_PASSWORD=pg.app_password.get_secret_value(),
        RUN_AGENTIC_DATABASE_CONNECT_TIMEOUT_SECONDS="3",
    )
    for name, value in overrides.items():
        key = f"RUN_AGENTIC_{name.upper()}"
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def _lower(headers: Any) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}


def http(
    method: str, url: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None
) -> tuple[int, Any, dict[str, str]]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(  # noqa: S310 - fixed http://127.0.0.1 URLs
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            return response.status, json.loads(response.read() or b"null"), _lower(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null"), _lower(error.headers)


class LiveServer:
    def __init__(
        self, env: dict[str, str], workdir: Path, name: str, program: list[str] | None = None
    ) -> None:
        """``program`` (arguments after the interpreter; ``{port}`` is replaced) runs another host
        instead of the launcher."""
        self._program = program
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log_path = workdir / f"{name}.log"
        self._env = env
        self._workdir = workdir
        self._log = self.log_path.open("wb")
        self.process: subprocess.Popen[bytes] | None = None

    def start(self) -> "LiveServer":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0  # type: ignore[attr-defined]
        program = self._program or [
            "-m",
            "run_agentic",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            "{port}",
        ]
        self.process = subprocess.Popen(  # noqa: S603 - fixed argument list
            [sys.executable, *(a.replace("{port}", str(self.port)) for a in program)],
            env=self._env,
            cwd=self._workdir,
            stdout=self._log,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
        return self

    def wait_until_ready(self, timeout: float = 40.0) -> None:
        assert self.process is not None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                msg = f"server exited early with code {self.process.returncode}"
                raise AssertionError(msg)
            with contextlib.suppress(OSError, urllib.error.URLError):
                if http("GET", f"{self.base}/api/v1/health/ready")[0] == 200:
                    return
            time.sleep(0.25)
        msg = "server did not become ready in time"
        raise AssertionError(msg)

    def wait_for_exit(self, timeout: float = 30.0) -> int:
        assert self.process is not None
        code = self.process.wait(timeout=timeout)
        self._log.close()
        return code

    def stop(self, timeout: float = 30.0) -> tuple[int, bool]:
        """Ask for a graceful shutdown (Ctrl+Break / SIGINT). Returns (exit code, was graceful)."""
        assert self.process is not None
        if self.process.poll() is None:
            self.process.send_signal(
                signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGINT  # type: ignore[attr-defined]
            )
        graceful = True
        try:
            code = self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            graceful = False
            self.process.kill()
            code = self.process.wait(timeout=10)
        self._log.close()
        return code, graceful

    def kill(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)
        if not self._log.closed:
            self._log.close()

    def log_text(self) -> str:
        return self.log_path.read_text(encoding="utf-8", errors="replace")
