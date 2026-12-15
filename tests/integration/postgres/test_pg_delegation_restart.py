"""A supervisor's delegation across a real process death (M6 Phase 4).

Real processes, real PostgreSQL (``run_agentic_test``), real loopback HTTP:

* ``tests/support/pg_tool_host.py`` hosts the Python handler of the child agent (a tool-calling
  agent) and the built-in workflow runtime of the supervisor. It is killed with no shutdown hook.
* The remote service (``OrdersServer``) runs in this test process, so its request counter outlives
  the host. Its count is the proof that recovery never delivered anything twice.
* Recovery is the plain launcher (``python -m run_agentic serve``) and the reconcile command.

``test_a_host_killed_while_the_child_runs...`` injects nothing. The next test labels its injection:
a process crash cannot leave a finished child beside an open link (the child's terminal write
resolves the link in the same transaction), so that window is produced by a direct SQL write.
"""

import asyncio
import contextlib
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Connection, Engine, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.executions import S, failed
from support.live_server import LiveServer, http, server_environment
from support.orders_server import OrdersServer
from test_pg_m5_restart import API, TOOL_HOST, Client, rest_tool
from test_pg_supervisors import settings_for

from run_agentic.api.database_config import postgres_config_from_settings
from run_agentic.cli import main
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.execution_history import (
    PostgresExecutionHistoryRepository,
)
from run_agentic.loops import selector_loop_factory

ANY = {"type": "object"}
STATE_SQL = (
    "SELECT a.key, e.status, e.error_code, e.completed_at, "
    "d.state, d.outcome, d.error_code, d.completed_at "
    "FROM run_core.agent_executions e LEFT JOIN run_core.agent_delegations d "
    "ON d.child_execution_id = e.execution_id "
    "JOIN run_core.agents a ON a.agent_id = e.agent_id ORDER BY a.key"
)


@pytest.fixture
def servers() -> Iterator[list[LiveServer]]:
    started: list[LiveServer] = []
    try:
        yield started
    finally:
        for server in started:  # only processes this test started
            server.kill()


class Rig:
    """The remote service, the environment and the registered supervisor and child."""

    def __init__(
        self, pg: IntegrationTestDatabaseSettings, tmp_path: Path, servers: list[LiveServer]
    ) -> None:
        self.pg, self.tmp_path, self.servers = pg, tmp_path, servers
        self.orders = OrdersServer()
        connections = tmp_path / "connections.json"
        connections.write_text(
            json.dumps(
                {
                    "connections": [
                        {"name": "orders-test", "kind": "rest", "base_url": self.orders.url}
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.env = server_environment(
            pg,
            tools_enabled_kinds="rest",
            tools_connections_file=str(connections),
            execution_recovery_grace_seconds="0",
        )
        self.boss_id = ""

    def start(self, name: str, program: list[str] | None = None) -> LiveServer:
        server = LiveServer(self.env, self.tmp_path, name, program).start()
        self.servers.append(server)
        server.wait_until_ready()
        return server

    def register(self, client: Client) -> None:
        client.publish("tools", rest_tool())
        base = {"display_name": "x", "input_schema": ANY, "output_schema": ANY}
        child = {
            "key": "lookup-agent",
            "runtime_type": "python",
            "role": "specialist",
            "config": base
            | {
                "runtime_config": {"handler": "lookup-order"},
                "tools": [{"key": "order-lookup", "version": 1}],
                "execution": {"timeout_seconds": 6},
            },
        }
        client.publish("agents", child)
        boss = {
            "key": "order-supervisor",
            "runtime_type": "workflow",
            "role": "supervisor",
            "config": base
            | {
                "delegates": [{"key": "lookup-agent", "version": 1}],
                "runtime_config": {
                    "steps": [
                        {
                            "id": "lookup",
                            "delegate": "lookup-agent",
                            "input": {"order_id": "/input/order_id"},
                        }
                    ],
                    "output": {"answer": "/steps/lookup/output"},
                },
                "execution": {"timeout_seconds": 6},
            },
        }
        self.boss_id = client.publish("agents", boss)

    def run_until_the_service_is_called(self, host: LiveServer) -> None:
        def run() -> None:
            body = {"input": {"order_id": "slow"}}
            with contextlib.suppress(OSError):  # the host dies under the request
                http("POST", f"{host.base}{API}/agents/{self.boss_id}/execute", body)

        request = threading.Thread(target=run, daemon=True)
        request.start()
        deadline = time.monotonic() + 20
        while not self.orders.requests:
            assert time.monotonic() < deadline, "the tool was never called"
            time.sleep(0.02)
        self.request = request

    def close(self) -> None:
        self.orders.close()


@pytest.fixture
def rig(
    clean_tables: None,
    pg_settings: IntegrationTestDatabaseSettings,
    tmp_path: Path,
    servers: list[LiveServer],
) -> Iterator[Rig]:
    rig = Rig(pg_settings, tmp_path, servers)
    try:
        yield rig
    finally:
        rig.close()


def rows(owner: Connection) -> list[tuple[Any, ...]]:
    found = [tuple(row) for row in owner.execute(text(STATE_SQL))]
    owner.rollback()
    return found


def states(owner: Connection) -> dict[str, tuple[Any, ...]]:
    return {row[0]: row[1:] for row in rows(owner)}


def test_a_host_killed_while_the_child_runs_leaves_the_outcome_unknown_and_nothing_is_replayed(
    rig: Rig, owner_connection: Connection, pg_settings: IntegrationTestDatabaseSettings
) -> None:
    """Real process kill. No injection: the child had announced a call and the host died inside it."""
    host = rig.start("host", TOOL_HOST)
    rig.register(Client(host))
    rig.run_until_the_service_is_called(host)

    before = states(owner_connection)  # what was committed before the request left
    assert before["order-supervisor"][0] == "running"
    assert before["lookup-agent"][0] == "running"
    assert before["lookup-agent"][3:5] == ("started", None)  # linked, started, not resolved
    host.kill()  # no shutdown handler runs
    rig.request.join(15)
    assert states(owner_connection) == before  # the death changed nothing by itself

    time.sleep(7)  # past both deadlines (grace 0)
    launcher = rig.start("launcher")  # startup recovery has run once the server is ready
    after = states(owner_connection)
    assert after["lookup-agent"][0] == "interrupted"
    assert after["order-supervisor"][0] == "interrupted"
    # The delegation is resolved, but only as UNKNOWN: the service may have processed the call.
    assert after["lookup-agent"][3:6] == ("resolved", "outcome_unknown", "EXECUTION_INTERRUPTED")
    parent = Client(launcher).get(f"{API}/executions/{_only(owner_connection, 'order-supervisor')}")
    (made,) = parent["delegations"]
    assert (made["outcome"], made["dispatched"]) == ("outcome_unknown", True)
    child = Client(launcher).get(f"{API}/executions/{made['child_execution_id']}")
    assert child["parent"]["execution_id"] == parent["execution_id"]
    assert [c["outcome"] for c in child["tool_calls"]] == ["outcome_unknown"]
    assert len(rig.orders.requests) == 1  # recovery sent nothing

    code, graceful = launcher.stop()
    assert graceful, code
    for name in ("again", "third"):  # a restart and repeated reconciliation change nothing
        assert (
            main(
                ["reconcile-executions", "--grace-seconds", "0"],
                settings=settings_for(pg_settings),
            )
            == 0
        )
        server = rig.start(name)
        assert states(owner_connection) == after
        assert len(rig.orders.requests) == 1
        server.stop()
    assert len(rig.orders.requests) == 1


def _only(owner: Connection, key: str) -> UUID:
    value = owner.execute(
        text(
            "SELECT e.execution_id FROM run_core.agent_executions e "
            "JOIN run_core.agents a USING (agent_id) WHERE a.key = :k"
        ),
        {"k": key},
    ).scalar_one()
    owner.rollback()
    return UUID(str(value))


def test_injected_a_finished_child_beside_an_open_link_is_resolved_from_the_child(
    rig: Rig,
    owner_connection: Connection,
    app_engine: Engine,
    pg_settings: IntegrationTestDatabaseSettings,
) -> None:
    """INJECTION (labelled). The host is really killed, but the failure window itself is produced
    by a direct SQL write: the child's execution record is finished WITHOUT resolving its link.
    The application cannot reach that state (one transaction does both); this proves that if it
    were ever reached, reconciliation resolves the link from the recorded outcome."""
    host = rig.start("host", TOOL_HOST)
    rig.register(Client(host))
    rig.run_until_the_service_is_called(host)
    host.kill()
    rig.request.join(15)
    child_id = _only(owner_connection, "lookup-agent")

    with app_engine.begin() as connection:  # INJECTION: the half-write
        connection.execute(
            text(
                "UPDATE run_core.agent_executions SET status = 'completed', "
                "completed_at = now(), duration_ms = 1.0 WHERE execution_id = :id"
            ),
            {"id": child_id},
        )
    injected = states(owner_connection)
    assert injected["lookup-agent"][0] == "completed"
    assert injected["lookup-agent"][3:5] == ("started", None)  # finished child, open link

    time.sleep(7)
    launcher = rig.start("launcher")
    after = states(owner_connection)
    assert after["lookup-agent"][0] == "completed"  # the child's record is kept as it was
    assert (
        after["lookup-agent"][1:3] == injected["lookup-agent"][1:3]
    )  # status, error, completed_at
    assert after["lookup-agent"][3:6] == ("resolved", "succeeded", None)  # from the child
    assert after["order-supervisor"][0] == "interrupted"  # only the stale parent is interrupted
    assert len(rig.orders.requests) == 1

    # A late write from the dead process's twin cannot overwrite the reconciled terminal record.
    async def late_write() -> bool:
        database = PostgresDatabase(postgres_config_from_settings(settings_for(pg_settings)))
        try:
            history = PostgresExecutionHistoryRepository(database)
            outcome = failed(status=S.FAILED, code="AGENT_EXECUTION_FAILED")
            return await history.record_finished(child_id, outcome)
        finally:
            await database.aclose()

    assert asyncio.run(late_write(), loop_factory=selector_loop_factory) is False
    assert states(owner_connection) == after
    launcher.stop()
    assert len(rig.orders.requests) == 1


HOST = [str(Path(__file__).resolve().parents[3] / "scripts" / "demo" / "m6_restart_host.py"),
        "--port", "{port}"]  # fmt: skip
HANG = {
    "llm_config_version": 1,
    "instructions": "Never answers.",
    "model": {"provider": "fake", "name": "hang"},
    "generation": {"max_output_tokens": 100},
}


def test_the_walkthrough_host_proves_the_restart_with_built_in_runtimes_only(
    clean_tables: None,
    owner_connection: Connection,
    pg_settings: IntegrationTestDatabaseSettings,
    tmp_path: Path,
    servers: list[LiveServer],
) -> None:
    """The steps of ``docs/testing/m6-phase4-restart-walkthrough.md``, driven over HTTP.

    The host is ``scripts/demo/m6_restart_host.py`` (the normal server, built-in runtimes only, no
    Python handlers, so no service is called: the supervisor is a ``workflow`` and the child an
    ``llm`` agent on the offline ``hang`` model). It is killed, then started again. No injection."""
    env = server_environment(pg_settings)

    def start(name: str) -> tuple[LiveServer, Client]:
        server = LiveServer(env, tmp_path, name, HOST).start()
        servers.append(server)
        server.wait_until_ready()
        return server, Client(server)

    first, client = start("first")
    base = {"display_name": "x", "input_schema": ANY, "output_schema": ANY}
    client.publish(
        "agents",
        {
            "key": "hang-child",
            "runtime_type": "llm",
            "role": "specialist",
            "config": base | {"runtime_config": HANG, "execution": {"timeout_seconds": 6}},
        },
    )
    boss_id = client.publish(
        "agents",
        {
            "key": "proof-supervisor",
            "runtime_type": "workflow",
            "role": "supervisor",
            "config": base
            | {
                "delegates": [{"key": "hang-child", "version": 1}],
                "runtime_config": {
                    "steps": [{"id": "ask", "delegate": "hang-child", "input": {"q": "/input/q"}}],
                    "output": {"answer": "/steps/ask/output"},
                },
                "execution": {"timeout_seconds": 8},
            },
        },
    )

    def run() -> None:
        with contextlib.suppress(OSError):  # the host dies under the request
            http("POST", f"{first.base}{API}/agents/{boss_id}/execute", {"input": {"q": "x"}})

    request = threading.Thread(target=run, daemon=True)
    request.start()
    deadline = time.monotonic() + 20
    while states(owner_connection).get("hang-child", ("",) * 4)[3] != "started":
        assert time.monotonic() < deadline, "the child never started"
        time.sleep(0.1)
    before = states(owner_connection)
    assert (before["proof-supervisor"][0], before["hang-child"][0]) == ("running", "running")
    running = client.get(f"{API}/executions/{_only(owner_connection, 'proof-supervisor')}")
    (open_link,) = running["delegations"]  # step 2.3 of the walkthrough
    assert (open_link["dispatched"], open_link["outcome"]) == (True, None)
    live_child = client.get(f"{API}/executions/{open_link['child_execution_id']}")
    assert (live_child["status"], live_child["parent"]["sequence"]) == ("running", 1)
    first.kill()  # what Stop-Process -Force does in the walkthrough
    request.join(15)

    time.sleep(9)  # past the supervisor's deadline: grace is 0
    second, client = start("second")  # startup recovery runs before the host is ready
    parent_id = _only(owner_connection, "proof-supervisor")
    parent = client.get(f"{API}/executions/{parent_id}")
    assert parent["status"] == "interrupted"
    (made,) = parent["delegations"]
    assert (made["outcome"], made["dispatched"], made["error_code"]) == (
        "outcome_unknown",
        True,
        "EXECUTION_INTERRUPTED",
    )
    child = client.get(f"{API}/executions/{made['child_execution_id']}")
    assert (child["status"], child["parent"]["execution_id"]) == ("interrupted", str(parent_id))
    children = client.get(f"{API}/executions?parent_execution_id={parent_id}")["items"]
    assert [row["execution_id"] for row in children] == [made["child_execution_id"]]
    code, graceful = second.stop()
    assert graceful, code
