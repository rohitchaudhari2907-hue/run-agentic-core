"""Request idempotency, checkpoint and resume across real processes (M6 Phase 6).

Real processes, real PostgreSQL (``run_agentic_test``), real loopback HTTP:

* ``tests/support/pg_run_host.py`` hosts the Python handlers of the steps. Every handler appends a
  line to a log file before it does anything, so the log counts how often a step really started,
  across every host process.
* The remote service (``OrdersServer``) runs in this test process, so its receipts outlive every
  host. Its request list is the proof that nothing was delivered twice.
* Tests that kill a host kill it with no shutdown hook (a real process death). The two tests that
  produce a state the application cannot reach by itself say so: they are labelled INJECTION and
  the injection is a direct database write by the owner role.
"""

import contextlib
import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Connection, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.live_server import LiveServer, http, server_environment
from support.orders_server import OrdersServer
from test_pg_m5_restart import API, ROOT, Client, rest_tool
from test_pg_supervisors import settings_for

from run_agentic.cli import main

RUN_HOST = [str(ROOT / "tests" / "support" / "pg_run_host.py"), "{port}"]
ANY = {"type": "object"}
KEY = "idem-key-0001"
BASE = {"display_name": "x", "input_schema": ANY, "output_schema": ANY}
LOOKUP = {"key": "order-lookup", "version": 1}


@pytest.fixture
def servers() -> Iterator[list[LiveServer]]:
    started: list[LiveServer] = []
    try:
        yield started
    finally:
        for server in started:  # only processes this test started
            server.kill()


class Rig:
    def __init__(
        self, pg: IntegrationTestDatabaseSettings, tmp_path: Path, servers: list[LiveServer]
    ) -> None:
        self.pg, self.tmp_path, self.servers = pg, tmp_path, servers
        self.orders = OrdersServer()
        self.log = tmp_path / "steps.log"
        self.hold = tmp_path / "release.flag"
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
        ) | {"RUN_TEST_LOG": str(self.log), "RUN_TEST_HOLD": str(self.hold)}
        self.ids: dict[str, str] = {}

    def start(self, name: str, program: list[str] | None = None) -> LiveServer:
        server = LiveServer(self.env, self.tmp_path, name, program).start()
        self.servers.append(server)
        server.wait_until_ready()
        return server

    def host(self, name: str) -> LiveServer:
        return self.start(name, RUN_HOST)

    def steps(self) -> list[str]:
        """How often each step handler really started, in order."""
        return self.log.read_text(encoding="utf-8").split() if self.log.exists() else []

    def register(self, client: Client, *, second: str = "receipt", timeout: float = 1.5) -> str:
        """``first-step`` (naps) -> ``second-step``; the supervisor has ``timeout`` seconds."""
        client.publish("tools", rest_tool(timeout=2))
        for key, handler, tools in (
            ("first-step", "nap", []),
            ("second-step", second, [LOOKUP]),
        ):
            client.publish(
                "agents",
                {
                    "key": key,
                    "runtime_type": "python",
                    "role": "specialist",
                    "config": BASE
                    | {
                        "runtime_config": {"handler": handler},
                        "tools": tools,
                        "execution": {"timeout_seconds": 5},
                    },
                },
            )
        steps = [
            {"id": "first", "delegate": "first-step", "input": {"seconds": "/input/nap"}},
            {"id": "second", "delegate": "second-step", "input": {"order_id": "/input/order_id"}},
        ]
        self.ids["boss"] = client.publish(
            "agents",
            {
                "key": "two-step-boss",
                "runtime_type": "workflow",
                "role": "supervisor",
                "config": BASE
                | {
                    "delegates": [
                        {"key": "first-step", "version": 1},
                        {"key": "second-step", "version": 1},
                    ],
                    "runtime_config": {
                        "steps": steps,
                        "output": {"answer": "/steps/second/output"},
                    },
                    "execution": {"timeout_seconds": timeout},
                },
            },
        )
        return self.ids["boss"]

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


def execute(
    host: LiveServer, agent: str, data: dict[str, Any], key: str | None = None
) -> tuple[int, Any, dict[str, str]]:
    headers = {} if key is None else {"Idempotency-Key": key}
    return http("POST", f"{host.base}{API}/agents/{agent}/execute", {"input": data}, headers)


def resume(host: LiveServer, execution_id: str) -> tuple[int, Any, dict[str, str]]:
    return http("POST", f"{host.base}{API}/executions/{execution_id}/resume")


def run_state(owner: Connection, run_id: str) -> str:
    value = owner.execute(
        text("SELECT state FROM run_core.workflow_runs WHERE run_id = :r"), {"r": run_id}
    ).scalar_one()
    owner.rollback()
    return str(value)


def only_root(owner: Connection, agent: str) -> str:
    value = owner.execute(
        text("SELECT execution_id FROM run_core.agent_executions WHERE agent_id = :a"),
        {"a": agent},
    ).scalar_one()
    owner.rollback()
    return str(value)


def concurrently(calls: list[Any]) -> list[Any]:
    results: list[Any] = [None] * len(calls)

    def work(index: int) -> None:
        results[index] = calls[index]()

    threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(len(calls))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return results


def checkpoint_rows(owner: Connection) -> list[tuple[Any, ...]]:
    rows = [
        tuple(r)
        for r in owner.execute(
            text(
                "SELECT step_id, payload IS NULL, cleared_at IS NOT NULL "
                "FROM run_core.workflow_checkpoints ORDER BY step_id"
            )
        )
    ]
    owner.rollback()
    return rows


# --- request idempotency --------------------------------------------------------------------------


def test_simultaneous_requests_with_one_key_to_two_hosts_run_the_workflow_once(
    rig: Rig, owner_connection: Connection
) -> None:
    """Real concurrency: two host processes, one database, six requests with one key."""
    hosts = [rig.host("host-a"), rig.host("host-b")]
    boss = rig.register(Client(hosts[0]), timeout=6)
    data = {"nap": 0, "order_id": "1001"}

    answers = concurrently([lambda h=hosts[i % 2]: execute(h, boss, data, KEY) for i in range(6)])

    assert [a[0] for a in answers] == [200] * 6, answers[0]
    fresh = [a for a in answers if "idempotency-replayed" not in a[2]]
    replays = [a for a in answers if a[2].get("idempotency-replayed") == "true"]
    assert (len(fresh), len(replays)) == (1, 5)  # exactly one accepted request
    assert {a[1]["execution_id"] for a in answers} == {fresh[0][1]["execution_id"]}
    assert all(a[1]["duplicate"] is True for a in replays)
    assert all(set(a[1]) == {"execution_id", "status", "run", "duplicate"} for a in replays)
    assert rig.steps() == ["first-step", "second-step"]  # each step started once
    assert len(rig.orders.requests) == 1  # one receipt at the remote service
    root = only_root(owner_connection, boss)
    assert root == fresh[0][1]["execution_id"]

    # The same key with another request conflicts; nothing about the original is disclosed.
    status, body, _ = execute(hosts[1], boss, {"nap": 0, "order_id": "1002"}, KEY)
    assert (status, body["error"]["code"]) == (409, "IDEMPOTENCY_KEY_REUSED")
    assert "1001" not in json.dumps(body)
    # A host started later (a different process) still recognises the key.
    late = rig.host("host-c")
    status, body, headers = execute(late, boss, data, KEY)
    assert (status, body["execution_id"], headers["idempotency-replayed"]) == (200, root, "true")
    assert rig.steps() == ["first-step", "second-step"]
    assert len(rig.orders.requests) == 1


def key_rows(owner: Connection) -> list[tuple[str, str]]:
    rows = [
        (str(r[0]), str(r[1]))
        for r in owner.execute(
            text("SELECT key_hash, execution_id FROM run_core.execution_requests")
        )
    ]
    owner.rollback()
    return rows


def test_injected_a_key_can_be_used_again_once_it_has_expired_even_before_the_purge(
    rig: Rig, owner_connection: Connection
) -> None:
    """INJECTION (labelled): retention is at least a minute, so the test moves the key's creation
    and expiry back with a direct write by the owner role. Everything else is the real host. The
    old hash row is still present (no purge has run): the new request takes it over."""
    host = rig.host("host")
    boss = rig.register(Client(host), timeout=6)
    data = {"nap": 0, "order_id": "1001"}
    status, original, _ = execute(host, boss, data, KEY)
    assert status == 200, original
    assert rig.steps() == ["first-step", "second-step"]
    assert len(rig.orders.requests) == 1
    (row,) = key_rows(owner_connection)

    def expire() -> None:
        owner_connection.execute(
            text(
                "UPDATE run_core.execution_requests SET created_at = now() - interval '2 hours', "
                "expires_at = now() - interval '1 hour'"
            )
        )
        owner_connection.commit()

    expire()
    assert key_rows(owner_connection) == [row]  # the expired hash row is still there

    status, again, headers = execute(host, boss, data, KEY)  # same key, same request
    assert status == 200, again
    assert "idempotency-replayed" not in headers  # a new request, not a duplicate
    assert again["execution_id"] != original["execution_id"]
    assert rig.steps() == ["first-step", "second-step"] * 2  # it really ran again
    assert len(rig.orders.requests) == 2  # a second, deliberate receipt
    (taken,) = key_rows(owner_connection)  # the row was taken over, not duplicated
    assert taken == (row[0], again["execution_id"])

    status, third, headers = execute(host, boss, data, KEY)  # inside the new window: a duplicate
    assert (status, third["execution_id"], headers["idempotency-replayed"]) == (
        200,
        again["execution_id"],
        "true",
    )
    assert len(rig.orders.requests) == 2

    expire()  # an expired key is free for a different request too: no conflict
    status, other, headers = execute(host, boss, {"nap": 0, "order_id": "1002"}, KEY)
    assert status == 200, other
    assert "idempotency-replayed" not in headers
    assert other["execution_id"] not in {original["execution_id"], again["execution_id"]}
    assert Client(host).get(f"{API}/executions/{original['execution_id']}")["status"] == "completed"


# --- checkpoint and resume ------------------------------------------------------------------------


def suspended_run(
    rig: Rig, host: LiveServer, *, nap: float = 1.0, **register: Any
) -> tuple[str, str]:
    boss = rig.register(Client(host), **register)
    status, body, _ = execute(host, boss, {"nap": nap, "order_id": "1001"}, KEY)
    assert status == 504, body  # the first step left no time to start the second
    return boss, str(
        Client(host).get(f"{API}/executions?agent_id={boss}")["items"][0]["execution_id"]
    )


def test_a_run_resumes_in_another_process_and_the_finished_step_is_not_repeated(
    rig: Rig, owner_connection: Connection
) -> None:
    """Real process death between the first run and the resume (no injection)."""
    first = rig.host("first")
    # A wider deadline (and nap) than the default: the resume's fresh deadline also pays for the
    # cold start of the second process, which on a loaded machine used up a 1.5 second one.
    boss, parent = suspended_run(rig, first, nap=3.5, timeout=4.0)
    assert rig.steps() == ["first-step"]
    assert run_state(owner_connection, parent) == "suspended"
    assert [r[0] for r in checkpoint_rows(owner_connection)] == ["$input", "first"]
    first.kill()  # no shutdown hook

    second = rig.host("second")
    assert Client(second).get(f"{API}/executions/{parent}")["run"]["state"] == "suspended"
    status, body, _ = resume(second, parent)

    assert status == 200, body
    assert body["run"]["state"] == "completed"
    assert body["run"]["reused_steps"] == ["first"]
    assert (body["run"]["ordinal"], body["run"]["run_id"]) == (2, parent)
    assert body["output"] == {"answer": {"status": "shipped"}}
    assert rig.steps() == ["first-step", "second-step"]  # the first step ran once, in total
    assert len(rig.orders.requests) == 1
    assert {r[1:] for r in checkpoint_rows(owner_connection)} == {(True, True)}  # cleared at close
    assert resume(second, parent)[1]["error"]["code"] == "RUN_ALREADY_COMPLETED"
    # The idempotency key of the original request still names the original execution.
    replay = execute(second, boss, {"nap": 3.5, "order_id": "1001"}, KEY)
    assert replay[1]["execution_id"] == parent
    assert rig.steps() == ["first-step", "second-step"]


def test_simultaneous_resumes_across_two_processes_let_one_owner_continue(
    rig: Rig, owner_connection: Connection
) -> None:
    """Real concurrency. The remaining step waits for a release file, so the owner is provably
    still working while the others ask."""
    first = rig.host("first")
    _, parent = suspended_run(rig, first, second="hold")
    first.kill()
    hosts = [rig.host("host-a"), rig.host("host-b")]
    results: dict[int, tuple[int, Any, dict[str, str]]] = {}

    def attempt(index: int) -> None:
        results[index] = resume(hosts[index % 2], parent)

    threads = [threading.Thread(target=attempt, args=(i,), daemon=True) for i in range(4)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 20
    while "second-step" not in rig.steps():
        assert time.monotonic() < deadline, "no resume reached the second step"
        time.sleep(0.02)
    stop = time.monotonic() + 15
    while len(results) < 3 and time.monotonic() < stop:  # the refused resumes answer at once
        time.sleep(0.05)
    assert len(results) == 3, (
        json.dumps(
            {
                str(k): [v[0], v[1]["error"]["code"] if v[0] != 200 else ""]
                for k, v in results.items()
            }
        )
        + "|"
    )  # only the owner is still waiting for the release file
    rig.hold.write_text("go", encoding="utf-8")
    for thread in threads:
        thread.join(20)

    codes = sorted(r[0] for r in results.values())
    assert codes == [200, 409, 409, 409]
    refused = [r for r in results.values() if r[0] == 409]
    winner = next(r for r in results.values() if r[0] == 200)
    assert {r[1]["error"]["code"] for r in refused} == {"RESUME_IN_PROGRESS"}
    assert {r[2]["x-execution-id"] for r in refused} == {winner[1]["execution_id"]}
    assert rig.steps() == ["first-step", "second-step"]  # the step ran once, the nap step once
    assert run_state(owner_connection, parent) == "completed"
    count = owner_connection.execute(
        text("SELECT count(*) FROM run_core.workflow_run_executions WHERE run_id = :r"),
        {"r": parent},
    ).scalar_one()
    owner_connection.rollback()
    assert count == 2  # the original and one resume


def test_injected_a_lost_step_output_blocks_the_run_and_the_step_is_not_run_again(
    rig: Rig, owner_connection: Connection
) -> None:
    """INJECTION (labelled). The host is really killed, but the loss itself is a direct write by
    the owner role: the stored output of the finished step is cleared. The application never
    loses an output by itself; this proves what it does if one is ever lost."""
    first = rig.host("first")
    _, parent = suspended_run(rig, first)
    first.kill()
    owner_connection.execute(
        text(
            "UPDATE run_core.workflow_checkpoints SET payload = NULL, cleared_at = now() "
            "WHERE step_id = 'first'"
        )
    )
    owner_connection.commit()

    second = rig.host("second")
    status, body, _ = resume(second, parent)

    assert status == 409
    assert body["error"]["code"] == "RESUME_BLOCKED"
    assert [(d["loc"], d["type"]) for d in body["error"]["details"]] == [
        (["steps", "first"], "output_unavailable")
    ]
    assert run_state(owner_connection, parent) == "blocked"
    assert rig.steps() == ["first-step"]  # the step was not run again, nothing else started
    assert len(rig.orders.requests) == 0
    assert {r[1:] for r in checkpoint_rows(owner_connection)} == {(True, True)}  # evidence stays
    assert resume(second, parent)[1]["error"]["code"] == "RESUME_BLOCKED"  # final
    evidence = Client(second).get(f"{API}/executions/{parent}")  # the delegation record remains
    assert [(d["step"], d["outcome"]) for d in evidence["delegations"]] == [
        ("first", "succeeded"),
        ("second", "not_dispatched"),
    ]


def test_injected_an_expired_run_is_cleaned_up_and_cannot_be_resumed(
    rig: Rig,
    owner_connection: Connection,
    pg_settings: IntegrationTestDatabaseSettings,
) -> None:
    """INJECTION (labelled). Retention is at least a minute, so the test moves the run's creation
    and expiry back with a direct write by the owner role (its trigger is disabled for that one
    statement). The cleanup that follows is the real ``reconcile-executions`` command."""
    first = rig.host("first")
    _, parent = suspended_run(rig, first)
    first.kill()
    for statement in (
        "ALTER TABLE run_core.workflow_runs DISABLE TRIGGER guard_workflow_runs_update",
        "UPDATE run_core.workflow_runs SET created_at = now() - interval '2 hours', "
        "expires_at = now() - interval '1 hour'",
        "ALTER TABLE run_core.workflow_runs ENABLE TRIGGER guard_workflow_runs_update",
    ):
        owner_connection.execute(text(statement))
    owner_connection.commit()

    for _ in range(2):  # repeating the cleanup changes nothing
        assert (
            main(
                ["reconcile-executions", "--grace-seconds", "0"], settings=settings_for(pg_settings)
            )
            == 0
        )
        assert run_state(owner_connection, parent) == "expired"
        assert {r[1:] for r in checkpoint_rows(owner_connection)} == {(True, True)}
    second = rig.host("second")
    status, body, _ = resume(second, parent)
    assert (status, body["error"]["code"]) == (409, "RUN_NOT_RESUMABLE")
    assert rig.steps() == ["first-step"]


def test_a_failure_after_a_resume_in_a_new_process_undoes_the_step_the_first_process_finished(
    rig: Rig, owner_connection: Connection
) -> None:
    """Real process death between the owners. The first host completes ``first-step`` and dies;
    a second host resumes, ``second-step`` fails definitively, and ``first-step`` is undone from the
    forward record the first host stored: it ran once, its compensation ran once."""
    client_host = rig.host("first")
    client = Client(client_host)
    for key, handler in (("first-step", "hold"), ("second-step", "boom"), ("undo-first", "nap")):
        client.publish(
            "agents",
            {
                "key": key,
                "runtime_type": "python",
                "role": "specialist",
                "config": BASE
                | {"runtime_config": {"handler": handler}, "execution": {"timeout_seconds": 5}},
            },
        )
    boss = client.publish(
        "agents",
        {
            "key": "saga-boss",
            "runtime_type": "workflow",
            "role": "supervisor",
            "config": BASE
            | {
                "delegates": [
                    {"key": key, "version": 1}
                    for key in ("first-step", "second-step", "undo-first")
                ],
                "runtime_config": {
                    "steps": [
                        {
                            "id": "first",
                            "delegate": "first-step",
                            "input": {"seconds": "/input/nap"},
                            "compensate": {
                                "delegate": "undo-first",
                                "input": {"seconds": "/input/undo"},
                            },
                        },
                        {"id": "second", "delegate": "second-step", "input": {}},
                    ],
                    "output": {"answer": "/steps/first/output"},
                    "on_error": "compensate",
                },
                "execution": {"timeout_seconds": 3.0},
            },
        },
    )
    # Coordinated, not guessed: first-step holds until the test releases it, and the test releases
    # it 0.5 s before the supervisor's *recorded* deadline, leaving too little to start
    # second-step (a step needs 0.5 s plus the child reserve). The resume gets a fresh 3 s.
    answer: list[Any] = []
    worker = threading.Thread(
        target=lambda: answer.append(execute(client_host, boss, {"nap": 0, "undo": 0})), daemon=True
    )
    worker.start()
    for _ in range(400):
        if rig.steps():  # first-step has started
            break
        time.sleep(0.05)
    assert rig.steps() == ["first-step"]
    left = owner_connection.execute(
        text(
            "SELECT extract(epoch FROM deadline_at - now()) "
            "FROM run_core.agent_executions WHERE agent_id = :a"
        ),
        {"a": boss},
    ).scalar_one()
    owner_connection.rollback()
    time.sleep(max(0.0, float(left) - 0.5))
    rig.hold.write_text("release", encoding="utf-8")
    worker.join(30)
    status, body, _ = answer[0]
    assert status == 504, body  # first-step used the time: second-step was never started
    parent = only_root(owner_connection, boss)
    assert run_state(owner_connection, parent) == "suspended"
    client_host.kill()  # a real process death: nothing runs it again by itself

    second = rig.host("second")
    status, body, _ = resume(second, parent)

    assert status == 500, body  # the original failure of second-step, not anything an undo did
    assert body["error"]["code"] == "AGENT_EXECUTION_FAILED"
    assert rig.steps() == ["first-step", "second-step", "undo-first"]  # each exactly once
    assert run_state(owner_connection, parent) == "failed"
    rows = [
        tuple(r)
        for r in owner_connection.execute(
            text(
                "SELECT d.parent_execution_id::text = :p, d.step, d.mode, d.compensates, "
                "d.compensates_execution_id::text = :p, d.outcome "
                "FROM run_core.agent_delegations d ORDER BY d.created_at, d.sequence"
            ),
            {"p": parent},
        )
    ]
    owner_connection.rollback()
    assert rows == [  # the original owner's step, then the resumed owner's failure and its undo
        (True, "first", "forward", None, None, "succeeded"),
        (True, "second", "forward", None, None, "not_dispatched"),
        (False, "second", "forward", None, None, "failed"),
        (False, "first", "compensation", 1, True, "succeeded"),
    ]
    status, body, _ = resume(second, parent)  # a failed run is final: nothing can undo it twice
    assert (status, body["error"]["code"]) == (409, "RUN_NOT_RESUMABLE")
    for _ in range(2):
        assert main(["reconcile-executions", "--grace-seconds", "0"],
                    settings=settings_for(rig.pg)) == 0  # fmt: skip
    assert rig.steps() == ["first-step", "second-step", "undo-first"]


# --- the ambiguous external call ------------------------------------------------------------------


def test_a_host_killed_inside_an_external_call_is_never_resumed_or_replayed(
    rig: Rig, owner_connection: Connection, pg_settings: IntegrationTestDatabaseSettings
) -> None:
    """Real process kill, no injection. The receiver stays alive in this process: its request list
    is the count of actual receipts."""
    host = rig.host("host")
    boss = rig.register(Client(host), timeout=6)

    def call() -> None:
        with contextlib.suppress(OSError):  # the host dies under the request
            execute(host, boss, {"nap": 0, "order_id": "slow"}, KEY)

    request = threading.Thread(target=call, daemon=True)
    request.start()
    deadline = time.monotonic() + 20
    while not rig.orders.requests:
        assert time.monotonic() < deadline, "the tool was never called"
        time.sleep(0.02)
    host.kill()
    request.join(15)
    assert len(rig.orders.requests) == 1
    parent = only_root(owner_connection, boss)
    assert run_state(owner_connection, parent) == "running"  # nobody has closed it yet

    time.sleep(7)  # past the deadline (grace 0)
    launcher = rig.start("launcher")  # startup recovery runs before the host is ready
    assert run_state(owner_connection, parent) == "blocked"
    status, body, _ = resume(launcher, parent)
    assert status == 409
    assert body["error"]["code"] == "RESUME_BLOCKED"
    assert [(d["loc"], d["type"]) for d in body["error"]["details"]] == [
        (["steps", "second"], "outcome_unknown")
    ]
    record = Client(launcher).get(f"{API}/executions/{parent}")
    assert [(d["step"], d["outcome"], d["dispatched"]) for d in record["delegations"]] == [
        ("first", "succeeded", True),
        ("second", "outcome_unknown", True),
    ]  # the evidence is preserved
    assert {r[1:] for r in checkpoint_rows(owner_connection)} == {(True, True)}
    assert execute(launcher, boss, {"nap": 0, "order_id": "slow"}, KEY)[1]["duplicate"] is True

    code, graceful = launcher.stop()
    assert graceful, code
    for name in ("again", "third"):  # restarts and repeated reconciliation change nothing
        assert (
            main(
                ["reconcile-executions", "--grace-seconds", "0"], settings=settings_for(pg_settings)
            )
            == 0
        )
        server = rig.start(name)
        assert run_state(owner_connection, parent) == "blocked"
        assert resume(server, parent)[1]["error"]["code"] == "RESUME_BLOCKED"
        server.stop()
    assert len(rig.orders.requests) == 1  # one receipt, ever
    assert rig.steps() == ["first-step", "second-step"]
    assert UUID(parent)
    assert os.path.exists(rig.log)


# --- the walkthrough host -------------------------------------------------------------------------

DEMO_HOST = [str(ROOT / "scripts" / "demo" / "m6_restart_host.py"), "--port", "{port}"]


def test_the_walkthrough_host_proves_idempotency_and_resume_with_one_handler(
    clean_tables: None,
    pg_settings: IntegrationTestDatabaseSettings,
    tmp_path: Path,
    servers: list[LiveServer],
) -> None:
    """The steps of ``docs/testing/m6-phase6-resume-idempotency-walkthrough.md``, driven over HTTP
    against ``scripts/demo/m6_restart_host.py`` (the ``nap`` handler and a ``mock`` agent). No
    injection."""
    server = LiveServer(server_environment(pg_settings), tmp_path, "demo", DEMO_HOST).start()
    servers.append(server)
    server.wait_until_ready()
    client = Client(server)
    ids: dict[str, str] = {}
    for key, runtime, config in (
        ("slow-step", "python", {"runtime_config": {"handler": "nap"}}),
        ("quick-step", "mock", {}),
    ):
        ids[key] = client.publish(
            "agents",
            {
                "key": key,
                "runtime_type": runtime,
                "role": "specialist",
                "config": BASE | config | {"execution": {"timeout_seconds": 5}},
            },
        )
    steps = [
        {"id": "first", "delegate": "slow-step", "input": {"seconds": "/input/seconds"}},
        {"id": "second", "delegate": "quick-step", "input": {"after": "/steps/first/output"}},
    ]
    boss = client.publish(
        "agents",
        {
            "key": "two-step-boss",
            "runtime_type": "workflow",
            "role": "supervisor",
            "config": BASE
            | {
                "delegates": [
                    {"key": "slow-step", "version": 1},
                    {"key": "quick-step", "version": 1},
                ],
                "runtime_config": {"steps": steps, "output": {"answer": "/steps/second/output"}},
                "execution": {"timeout_seconds": 1.5},
            },
        },
    )

    status, body, _ = execute(server, boss, {"seconds": 1.0}, "walkthrough-key-1")
    assert status == 504, body  # the first step left no time for the second
    (listed,) = client.get(f"{API}/executions?agent_id={boss}")["items"]
    parent = str(listed["execution_id"])
    saved = client.get(f"{API}/executions/{parent}")
    assert saved["status"] == "timed_out"
    assert saved["run"]["state"] == "suspended"

    status, body, headers = execute(server, boss, {"seconds": 1.0}, "walkthrough-key-1")
    assert (status, body["execution_id"], headers["idempotency-replayed"]) == (200, parent, "true")
    assert execute(server, boss, {"seconds": 2.0}, "walkthrough-key-1")[0] == 409

    status, body, _ = resume(server, parent)
    assert status == 200, body
    assert body["run"]["state"] == "completed"
    assert body["run"]["reused_steps"] == ["first"]
    assert [d["step"] for d in body["delegations"]] == ["second"]  # only the remaining step ran
    slow = client.get(f"{API}/executions?agent_id={ids['slow-step']}")
    assert slow["total"] == 1  # the finished step has exactly one execution
    assert resume(server, parent)[1]["error"]["code"] == "RUN_ALREADY_COMPLETED"
