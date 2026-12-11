"""The M3 18-step demonstration, automated (live launcher process, real HTTP, real PostgreSQL).

Each run registers an agent with a unique key, so it can be repeated without clearing records; the
fixtures that truncate tables are deliberately *not* used. Steps print as ``STEP nn PASS ...`` (run
with ``-s`` to see them). A second test runs the PowerShell script ``scripts/demo/m3_demo.ps1``
itself and checks that it reports all 18 steps.
"""

import shutil
import socket
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.live_server import LiveServer, http, server_environment

from run_agentic.infrastructure.postgres.disposable_guard import ensure_destructive_allowed
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[3]
GRACEFUL_EXIT_CODE = 3 if sys.platform == "win32" else 0  # uvicorn re-raises the stop signal


class Narrator:
    def __init__(self) -> None:
        self.steps: list[int] = []

    def __call__(self, number: int, title: str, detail: str) -> None:
        assert number == len(self.steps) + 1, "steps must run in order"
        self.steps.append(number)
        print(f"STEP {number:02d} PASS  {title} - {detail}")


def port_is_free(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        refused = probe.connect_ex(("127.0.0.1", port)) != 0
    with socket.socket() as binder:
        try:
            binder.bind(("127.0.0.1", port))  # it can be bound again: really released
        except OSError:
            return False
    return refused


def stop_gracefully(server: LiveServer) -> None:
    """Graceful stop judged by lifecycle completion, process exit and a released port."""
    code, graceful = server.stop()
    assert graceful, "the process did not exit on its own"
    assert server.process is not None
    assert server.process.poll() is not None  # exited
    assert "application stopped" in server.log_text()  # the lifespan shutdown completed
    assert code == GRACEFUL_EXIT_CODE  # necessary but not sufficient on its own (see above)
    assert port_is_free(server.port)


def test_the_eighteen_step_demonstration(
    pg_settings: IntegrationTestDatabaseSettings,
    target: MigrationTarget,
    alembic_cfg: Config,
    migrator_engine: Engine,
    app_engine: Engine,
    tmp_path: Path,
) -> None:
    step = Narrator()
    key = f"m3-demo-{uuid.uuid4().hex[:10]}"
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    servers: list[LiveServer] = []
    try:
        # 1 - verify the identity first, then migrate as the migrator
        with migrator_engine.connect() as connection:
            ensure_destructive_allowed(connection, target)
            database = connection.execute(text("SELECT current_database()")).scalar_one()
        assert database.endswith("_test")
        command.upgrade(alembic_cfg, "head")
        with app_engine.connect() as connection:  # read back as the application role
            assert (
                connection.execute(text("SELECT session_user")).scalar_one() == pg_settings.app_user
            )
            revision = connection.execute(
                text("SELECT version_num FROM run_core.alembic_version")
            ).scalar_one()
        assert revision == "0002"
        step(
            1,
            "Alembic upgrade head",
            f"database={database} migrator={target.user} revision={revision}",
        )

        # 2, 3 - launcher and readiness
        first = LiveServer(server_environment(pg_settings), workdir, "first")
        servers.append(first)
        first.start()
        step(2, "python -m run_agentic serve", f"pid={first.process.pid} {first.base}")  # type: ignore[union-attr]
        first.wait_until_ready()
        status, ready, _ = http("GET", f"{first.base}{API}/health/ready")
        assert (status, ready["checks"]["database"], ready["checks"]["schema"]) == (200, "ok", "ok")
        step(3, "readiness over HTTP", f"status={ready['status']} checks={ready['checks']}")

        # 4 - register
        schema = {"type": "object"}
        status, created, _ = http("POST", f"{first.base}{API}/agents", {
            "key": key, "runtime_type": "mock", "role": "standalone",
            "config": {"display_name": "M3 demo", "description": "M3 demonstration",
                       "input_schema": schema, "output_schema": schema,
                       "runtime_config": {}, "execution": {}},
        })  # fmt: skip
        assert status == 201, created
        agent_id, v1_id = created["agent"]["id"], created["version"]["version_id"]
        step(4, "register mock agent", f"agent_id={agent_id} key={key}")

        # 5 - publish v1
        status, published, _ = http("POST", f"{first.base}{API}/agents/{agent_id}/versions/1/publish",
                                    {"expected_revision": created["version"]["revision"]})  # fmt: skip
        assert (status, published["status"]) == (200, "published")
        step(5, "publish version 1", f"status={published['status']} version_id={v1_id}")

        # 6 - execute v1
        status, run1, _ = http("POST", f"{first.base}{API}/agents/{agent_id}/execute",
                               {"input": {"step": 6}}, {"X-Correlation-ID": "m3-demo-step-06"})  # fmt: skip
        assert status == 200, run1
        assert (run1["version"], run1["version_id"], run1["output"]) == (
            1,
            v1_id,
            {"echo": {"step": 6}},
        )
        exec1 = run1["execution_id"]
        step(6, "execute version 1", f"execution_id={exec1} version=1 version_id={v1_id}")

        # 7 - history record
        status, record1, _ = http("GET", f"{first.base}{API}/executions/{exec1}")
        assert (status, record1["status"], record1["version"], record1["version_id"]) == (
            200,
            "completed",
            1,
            v1_id,
        )
        step(
            7,
            "history record",
            f"status={record1['status']} version={record1['version']} version_id={record1['version_id']}",
        )

        # 8 - draft v2, publish
        _, agent_now, _ = http("GET", f"{first.base}{API}/agents/{agent_id}")
        status, draft, _ = http("POST", f"{first.base}{API}/agents/{agent_id}/versions",
                                {"expected_agent_revision": agent_now["revision"]})  # fmt: skip
        assert (status, draft["number"]) == (201, 2)
        v2_id = draft["version_id"]
        status, published2, _ = http("POST", f"{first.base}{API}/agents/{agent_id}/versions/2/publish",
                                     {"expected_revision": draft["revision"]})  # fmt: skip
        assert (status, published2["status"]) == (200, "published")
        step(8, "create and publish version 2", f"version_id={v2_id}")

        # 9 - graceful stop
        stop_gracefully(first)
        step(
            9,
            "stop server gracefully",
            f"pid={first.process.pid} exited lifecycle_completed port_released",
        )  # type: ignore[union-attr]

        # 10 - fresh process
        second = LiveServer(server_environment(pg_settings), workdir, "second")
        servers.append(second)
        second.start()
        second.wait_until_ready()
        assert second.process.pid != first.process.pid  # type: ignore[union-attr]
        step(10, "fresh server process", f"pid={second.process.pid} ready")  # type: ignore[union-attr]

        # 11 - both versions
        status, listing, _ = http("GET", f"{second.base}{API}/agents/{agent_id}/versions")
        by_number = {v["number"]: v for v in listing["items"]}
        assert (status, sorted(by_number)) == (200, [1, 2])
        assert (by_number[1]["version_id"], by_number[2]["version_id"]) == (v1_id, v2_id)
        step(
            11,
            "both versions retrieved",
            f"v1={by_number[1]['status']} v2={by_number[2]['status']}",
        )

        # 12 - original execution still references v1
        status, again, _ = http("GET", f"{second.base}{API}/executions/{exec1}")
        assert (status, again["version"], again["version_id"], again["status"]) == (
            200,
            1,
            v1_id,
            "completed",
        )
        assert again == record1
        step(
            12,
            "original execution after restart",
            f"execution_id={exec1} version=1 version_id={v1_id}",
        )

        # 13 - default execution is v2
        status, run2, _ = http(
            "POST", f"{second.base}{API}/agents/{agent_id}/execute", {"input": {"step": 13}}
        )
        assert (status, run2["version"], run2["version_id"], run2["output"]) == (
            200,
            2,
            v2_id,
            {"echo": {"step": 13}},
        )
        exec2 = run2["execution_id"]
        _, record2, _ = http("GET", f"{second.base}{API}/executions/{exec2}")
        assert (record2["version"], record2["version_id"]) == (2, v2_id)
        step(13, "execute default version", f"execution_id={exec2} version=2 version_id={v2_id}")

        # 14 - archive v2
        _, v2_now, _ = http("GET", f"{second.base}{API}/agents/{agent_id}/versions/2")
        status, archived2, _ = http("POST", f"{second.base}{API}/agents/{agent_id}/versions/2/archive",
                                    {"expected_revision": v2_now["revision"]})  # fmt: skip
        assert (status, archived2["status"]) == (200, "archived")
        step(14, "archive version 2", f"status={archived2['status']}")

        # 15 - default falls back to v1
        status, run3, _ = http(
            "POST", f"{second.base}{API}/agents/{agent_id}/execute", {"input": {"step": 15}}
        )
        assert (status, run3["version"], run3["version_id"]) == (200, 1, v1_id)
        exec3 = run3["execution_id"]
        _, record3, _ = http("GET", f"{second.base}{API}/executions/{exec3}")
        assert (record3["version"], record3["version_id"]) == (1, v1_id)
        step(15, "execute default again", f"execution_id={exec3} version=1 version_id={v1_id}")

        # 16 - archive the agent
        _, agent_latest, _ = http("GET", f"{second.base}{API}/agents/{agent_id}")
        status, archived_agent, _ = http("POST", f"{second.base}{API}/agents/{agent_id}/archive",
                                         {"expected_agent_revision": agent_latest["revision"]})  # fmt: skip
        assert (status, archived_agent["agent"]["status"]) == (200, "archived")
        step(16, "archive the agent", f"status={archived_agent['agent']['status']}")

        # 17 - rejected
        status, rejected, _ = http(
            "POST", f"{second.base}{API}/agents/{agent_id}/execute", {"input": {"step": 17}}
        )
        assert (status, rejected["error"]["code"]) == (409, "AGENT_NOT_EXECUTABLE")
        step(17, "execute archived agent", f"status={status} code={rejected['error']['code']}")

        # 18 - history intact
        seen = []
        for execution_id, version in ((exec1, 1), (exec2, 2), (exec3, 1)):
            status, record, _ = http("GET", f"{second.base}{API}/executions/{execution_id}")
            assert (status, record["status"], record["version"]) == (200, "completed", version)
            seen.append(record["version"])
        _, history, _ = http("GET", f"{second.base}{API}/executions?agent_id={agent_id}&limit=100")
        assert history["total"] == 3  # the rejected request added no run
        chronological = [
            i["version"] for i in sorted(history["items"], key=lambda i: i["started_at"])
        ]
        assert seen == chronological == [1, 2, 1]
        step(
            18,
            "history intact",
            f"versions={seen} total={history['total']} (rejected request recorded no run)",
        )

        stop_gracefully(second)
    finally:
        for server in servers:  # only processes this test started
            server.kill()
    assert step.steps == list(range(1, 19))
    with app_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT version_num FROM run_core.alembic_version")
            ).scalar_one()
            == "0002"
        )
    assert all(
        server.process is not None and server.process.poll() is not None for server in servers
    )
    print("RESULT 18/18 steps passed; run_agentic_test at revision 0002; no server left running")


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("powershell") is None, reason="Windows PowerShell only"
)
def test_the_powershell_script_runs_all_eighteen_steps(
    pg_settings: IntegrationTestDatabaseSettings,
) -> None:
    done = subprocess.run(  # noqa: S603
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts" / "demo" / "m3_demo.ps1")],  # noqa: S607
        capture_output=True, text=True, timeout=300, check=False, cwd=ROOT,
    )  # fmt: skip
    output = done.stdout
    for line in output.splitlines():
        print(line)
    assert done.returncode == 0, output[-500:]
    steps = [line for line in output.splitlines() if line.startswith("STEP ")]
    assert [line.split()[1] for line in steps] == [f"{n:02d}" for n in range(1, 19)]
    assert all(" PASS " in line for line in steps)
    assert "RESULT 18/18 steps passed" in output
    for secret in (
        pg_settings.app_password.get_secret_value(),
        pg_settings.migrator_password.get_secret_value(),
    ):
        assert secret not in output + done.stderr
