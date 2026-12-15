"""Delegation retries and compensation on PostgreSQL (M6 Phase 5), against ``run_agentic_test``.

Three kinds of evidence, each named by its test:

* **Injection** (``test_a_transient_failure_before_the_handler...``): a deterministic, labelled
  failure of the delegation store before the handler starts, in this process, on the real
  PostgreSQL store. It shows one handler run and linked attempt records, read back by a **fresh
  process**.
* **Real processes** (``test_a_lost_response...``, ``test_compensation...``): the host of
  ``tests/support/pg_tool_host.py`` calls a REST tool on an independent loopback receiver in this
  test process, so its request counter is the proof of how many times work was delivered.
* **A real kill** (``test_a_host_killed_during_a_compensation...``): the host dies inside a
  compensation; recovery and repeated reconciliation never send it again.

No live provider; nothing but ``run_agentic_test``.
"""

import contextlib
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Connection, text
from support.database_settings import IntegrationTestDatabaseSettings
from support.delegation import Handlers, body, make_flaky
from support.live_server import LiveServer, http, server_environment
from test_pg_delegation_restart import HOST, Rig
from test_pg_m5_restart import API, TOOL_HOST, Client, rest_tool
from test_pg_supervisors import settings_for

from run_agentic.application.agent_registry import AgentConfigInput, RegisterAgentCommand
from run_agentic.cli import main
from run_agentic.domain.agent_registry import AgentRef, AgentRole
from run_agentic.domain.errors import AgentExecutionError
from run_agentic.main import create_app

ANY = {"type": "object"}
ECHO = "/steps/{}/output/echo"
DELEGATIONS_SQL = (
    "SELECT d.sequence, d.step, d.mode, d.attempt, d.retry_of, d.compensates, d.state, d.outcome, "
    "d.error_code, (d.started_at IS NOT NULL), d.child_execution_id IS NOT NULL "
    "FROM run_core.agent_delegations d JOIN run_core.agent_executions e "
    "ON e.execution_id = d.parent_execution_id JOIN run_core.agents a ON a.agent_id = e.agent_id "
    "WHERE a.key = :key ORDER BY d.parent_execution_id, d.sequence"
)


@pytest.fixture
def servers() -> Iterator[list[LiveServer]]:
    started: list[LiveServer] = []
    try:
        yield started
    finally:
        for server in started:  # only processes this test started
            server.kill()


def chain(owner: Connection, key: str) -> list[tuple[Any, ...]]:
    found = [tuple(row) for row in owner.execute(text(DELEGATIONS_SQL), {"key": key})]
    owner.rollback()
    return found


# --- injection, in this process, on PostgreSQL ----------------------------------------------------


async def publish(container: Any, payload: dict[str, Any]) -> UUID:
    config = payload["config"]
    command = RegisterAgentCommand(
        payload["key"],
        payload["runtime_type"],
        AgentRole(payload["role"]),
        AgentConfigInput(
            display_name=config["display_name"],
            description="",
            input_schema=config["input_schema"],
            output_schema=config["output_schema"],
            runtime_config=config["runtime_config"],
            timeout_seconds=config.get("execution", {}).get("timeout_seconds"),
            delegates=tuple(AgentRef(**pin) for pin in config.get("delegates", [])),
        ),
    )
    agent_id = (await container.registry.register(command)).agent.agent_id
    await container.registry.publish(agent_id, 1, expected_revision=1)
    return UUID(str(agent_id))


def workflow(
    key: str,
    steps: list[dict[str, Any]],
    pins: list[str],
    timeout: float | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return body(
        key,
        "supervisor",
        "workflow",
        pins=tuple((pin, 1) for pin in pins),
        runtime_config={"steps": steps, "output": {"answer": ECHO.format(steps[0]["id"])}, **extra},
        timeout=timeout,
    )


@pytest.mark.parametrize("failure", ["fail_create", "fail_mark"])
async def test_a_transient_failure_before_the_handler_is_retried_and_read_by_a_fresh_process(
    failure: str,
    clean_tables: None,
    pg_settings: IntegrationTestDatabaseSettings,
    owner_connection: Connection,
    tmp_path: Path,
    servers: list[LiveServer],
) -> None:
    """INJECTION: the store fails once, before the handler starts (labelled; not a crash)."""
    handlers = Handlers()
    app = create_app(settings_for(pg_settings), python_handlers=handlers.registry())
    container = app.state.container
    try:
        await publish(container, body("datapoint-lookup", "specialist", "python", handler="echo"))
        boss = await publish(
            container,
            workflow(
                "retry-boss",
                [
                    {
                        "id": "lookup",
                        "delegate": "datapoint-lookup",
                        "input": {"n": "/input/n"},
                        "max_attempts": 3,
                    }
                ],
                ["datapoint-lookup"],
            ),
        )
        setattr(make_flaky(container), failure, 1)

        report = await container.executor.execute(
            boss, None, {"n": "7"}, correlation_id="retry-001"
        )
    finally:
        await container.aclose()

    assert report.output == {"answer": {"n": "7"}}
    assert handlers.calls == [("datapoint-lookup", 1)]  # the specialist ran exactly once
    expected = [
        (1, "lookup", "forward", 1, None, None, "resolved", "not_dispatched",
         "PERSISTENCE_UNAVAILABLE", False, failure == "fail_mark"),
        (2, "lookup", "forward", 2, 1, None, "resolved", "succeeded", None, True, True),
    ]  # fmt: skip
    assert chain(owner_connection, "retry-boss") == expected

    env = server_environment(pg_settings)
    fresh = LiveServer(env, tmp_path, "fresh").start()  # a different process reads the chain
    servers.append(fresh)
    fresh.wait_until_ready()
    detail = Client(fresh).get(f"{API}/executions/{report.report.context.execution_id}")
    first, second = detail["delegations"]
    assert (first["attempt"], first["retry_of"], first["outcome"], first["dispatched"]) == (
        1,
        None,
        "not_dispatched",
        False,
    )
    assert (second["attempt"], second["retry_of"], second["outcome"], second["mode"]) == (
        2,
        1,
        "succeeded",
        "forward",
    )
    assert (detail["status"], second["child_execution_id"] is not None) == ("completed", True)
    fresh.stop()


async def test_a_failed_attempt_that_cannot_be_recorded_is_never_followed_by_another(
    clean_tables: None, pg_settings: IntegrationTestDatabaseSettings, owner_connection: Connection
) -> None:
    """INJECTION: attempt 1 cannot be recorded, so no untraceable attempt 2 is started."""
    handlers = Handlers()
    app = create_app(settings_for(pg_settings), python_handlers=handlers.registry())
    container = app.state.container
    try:
        await publish(container, body("datapoint-lookup", "specialist", "python", handler="echo"))
        step = {"id": "lookup", "delegate": "datapoint-lookup", "input": {"n": "/input/n"}}
        boss = await publish(
            container, workflow("closed-boss", [step | {"max_attempts": 3}], ["datapoint-lookup"])
        )
        flaky = make_flaky(container)
        flaky.fail_create, flaky.fail_refusal = 99, 99

        with pytest.raises(Exception) as caught:  # noqa: PT011 - the storage error itself
            await container.executor.execute(boss, None, {"n": "7"}, correlation_id="closed-001")
    finally:
        await container.aclose()

    assert caught.value.code == "PERSISTENCE_UNAVAILABLE"  # type: ignore[attr-defined]
    assert (flaky.calls["create_child"], handlers.calls) == (1, [])
    assert chain(owner_connection, "closed-boss") == []


async def test_a_compensation_that_runs_out_of_time_leaves_the_original_failure_on_postgresql(
    clean_tables: None, pg_settings: IntegrationTestDatabaseSettings, owner_connection: Connection
) -> None:
    handlers = Handlers()
    app = create_app(settings_for(pg_settings), python_handlers=handlers.registry())
    container = app.state.container
    try:
        for key, handler in (("work-aa", "echo"), ("undo-aa", "slow"), ("work-bb", "boom")):
            await publish(container, body(key, "specialist", "python", handler=handler))
        undo = {"delegate": "undo-aa", "input": {"undo": ECHO.format("aa")}}
        steps = [
            {"id": "aa", "delegate": "work-aa", "input": {"n": "/input/n"}, "compensate": undo},
            {"id": "bb", "delegate": "work-bb", "input": {"n": "/input/n"}},
        ]
        boss = await publish(
            container,
            workflow(
                "late-boss", steps, ["work-aa", "undo-aa", "work-bb"], 1.0, on_error="compensate"
            )
            | {},
        )

        with pytest.raises(AgentExecutionError):  # the failure of the step, not a timeout
            await container.executor.execute(boss, None, {"n": "7"}, correlation_id="late-001")
    finally:
        await container.aclose()

    rows = chain(owner_connection, "late-boss")
    assert [(r[1], r[2], r[7]) for r in rows] == [
        ("aa", "forward", "succeeded"),
        ("bb", "forward", "failed"),
        ("aa", "compensation", "timed_out"),  # ran out of its slice; recorded, not replayed
    ]
    assert rows[2][5] == 1  # it names the forward delegation it undoes
    status = owner_connection.execute(
        text(
            "SELECT e.status FROM run_core.agent_executions e JOIN run_core.agents a "
            "USING (agent_id) WHERE a.key = 'late-boss'"
        )
    ).scalar_one()
    owner_connection.rollback()
    assert status == "failed"


# --- real processes: a loopback receiver counts what was delivered --------------------------------


def register_saga(client: Client) -> str:
    """Two agents on one REST tool and a supervisor that books, charges and can undo the booking."""
    client.publish("tools", rest_tool(timeout=1))
    base = {"display_name": "x", "input_schema": ANY, "output_schema": ANY}
    for key in ("step-agent", "undo-agent"):
        client.publish(
            "agents",
            {
                "key": key,
                "runtime_type": "python",
                "role": "specialist",
                "config": base
                | {
                    "runtime_config": {"handler": "lookup-order"},
                    "tools": [{"key": "order-lookup", "version": 1}],
                    "execution": {"timeout_seconds": 10},
                },
            },
        )
    undo = {"delegate": "undo-agent", "input": {"order_id": "/input/undo"}}
    steps = [
        {
            "id": "reserve",
            "delegate": "step-agent",
            "input": {"order_id": "/input/first"},
            "max_attempts": 3,
            "compensate": undo,
        },
        {
            "id": "charge",
            "delegate": "step-agent",
            "input": {"order_id": "/input/second"},
            "max_attempts": 3,
        },
    ]
    return client.publish(
        "agents",
        {
            "key": "saga-supervisor",
            "runtime_type": "workflow",
            "role": "supervisor",
            "config": base
            | {
                "delegates": [
                    {"key": "step-agent", "version": 1},
                    {"key": "undo-agent", "version": 1},
                ],
                "runtime_config": {
                    "steps": steps,
                    "output": {"answer": "/steps/charge/output"},
                    "on_error": "compensate",
                },
                "execution": {"timeout_seconds": 20},
            },
        },
    )


def received(rig: Rig) -> list[str]:
    return [request.target.rsplit("/", 1)[-1] for request in rig.orders.requests]


def view(detail: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [
        (d["sequence"], d["step"], d["mode"], d["attempt"], d["retry_of"], d["compensates"],
         d["outcome"], d["dispatched"], d["error_code"])
        for d in detail["delegations"]
    ]  # fmt: skip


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


def test_a_lost_response_is_one_receipt_and_zero_retries_and_compensation_is_recorded(
    rig: Rig, owner_connection: Connection, pg_settings: IntegrationTestDatabaseSettings
) -> None:
    host = rig.start("host", TOOL_HOST)
    client = Client(host)
    boss_id = register_saga(client)

    def run(first: str, second: str, undo: str, expected: int) -> str:
        body_ = {"input": {"first": first, "second": second, "undo": undo}}
        status, answer, _ = http("POST", f"{host.base}{API}/agents/{boss_id}/execute", body_)
        assert status == expected, (status, answer)
        return str(
            next(
                i["execution_id"]
                for i in client.get(f"{API}/executions?agent_id={boss_id}&limit=100")["items"]
                if i["execution_id"] not in seen
            )
        )

    seen: set[str] = set()

    # 1. The response to the second step is lost: the receiver HAS the request.
    lost = run("1001", "drop", "1002", 502)
    seen.add(lost)
    assert received(rig) == ["1001", "drop"]  # one receipt each; nothing re-sent
    lost_view = view(client.get(f"{API}/executions/{lost}"))
    assert lost_view == [
        (1, "reserve", "forward", 1, None, None, "succeeded", True, None),
        (2, "charge", "forward", 1, None, None, "outcome_unknown", True, "TOOL_OUTCOME_UNKNOWN"),
    ]  # attempts: ONE. No retry, and no compensation around an unknown outcome

    # 2. A definite failure after a success: the success is compensated, once.
    before = len(rig.orders.requests)
    undone = run("1001", "missing", "1002", 502)
    seen.add(undone)
    assert received(rig)[before:] == ["1001", "missing", "1002"]
    undone_view = view(client.get(f"{API}/executions/{undone}"))
    assert [(v[1], v[2], v[5], v[6]) for v in undone_view] == [
        ("reserve", "forward", None, "succeeded"),
        ("charge", "forward", None, "failed"),
        ("reserve", "compensation", 1, "succeeded"),
    ]
    assert [v[3] for v in undone_view] == [1, 1, 1]  # the failed step was not retried

    # 3. A compensation that fails does not replace the original failure.
    before = len(rig.orders.requests)
    broken = run("1001", "missing", "missing", 502)
    seen.add(broken)
    assert received(rig)[before:] == ["1001", "missing", "missing"]
    broken_view = view(client.get(f"{API}/executions/{broken}"))
    assert [(v[2], v[6]) for v in broken_view] == [
        ("forward", "succeeded"),
        ("forward", "failed"),
        ("compensation", "failed"),
    ]
    totals = len(rig.orders.requests)
    saved = {i: client.get(f"{API}/executions/{i}") for i in seen}

    # A different process reads the saved chains; recovery and reconciliation add nothing.
    host.stop()
    fresh = rig.start("fresh")
    assert (
        main(["reconcile-executions", "--grace-seconds", "0"], settings=settings_for(pg_settings))
        == 0
    )
    again = Client(fresh)
    assert {i: again.get(f"{API}/executions/{i}") for i in seen} == saved
    assert len(rig.orders.requests) == totals
    fresh.stop()


def test_a_host_killed_during_a_compensation_is_never_compensated_again(
    rig: Rig, owner_connection: Connection, pg_settings: IntegrationTestDatabaseSettings
) -> None:
    """REAL KILL: the host dies inside the compensation (the receiver holds the request)."""
    host = rig.start("host", TOOL_HOST)
    client = Client(host)
    boss_id = register_saga(client)

    def run() -> None:
        body_ = {"input": {"first": "1001", "second": "missing", "undo": "slow"}}
        with contextlib.suppress(OSError):  # the host dies under the request
            http("POST", f"{host.base}{API}/agents/{boss_id}/execute", body_)

    request = threading.Thread(target=run, daemon=True)
    request.start()
    deadline = time.monotonic() + 30
    while received(rig)[-1:] != ["slow"]:
        assert time.monotonic() < deadline, "the compensation was never delivered"
        time.sleep(0.02)
    assert received(rig) == ["1001", "missing", "slow"]
    host.kill()  # no shutdown handler runs
    request.join(15)

    time.sleep(21)  # past the supervisor's deadline (grace 0)
    launcher = rig.start("launcher")
    parent_id = next(
        i["execution_id"]
        for i in Client(launcher).get(f"{API}/executions?agent_id={boss_id}")["items"]
    )
    settled = Client(launcher).get(f"{API}/executions/{parent_id}")
    assert settled["status"] == "interrupted"
    assert [(v[1], v[2], v[6]) for v in view(settled)] == [
        ("reserve", "forward", "succeeded"),
        ("charge", "forward", "failed"),
        ("reserve", "compensation", "outcome_unknown"),  # may have been delivered: kept unknown
    ]
    assert len(rig.orders.requests) == 3
    launcher.stop()

    for name in ("again", "third"):  # restart and repeated reconciliation: nothing is replayed
        assert (
            main(
                ["reconcile-executions", "--grace-seconds", "0"], settings=settings_for(pg_settings)
            )
            == 0
        )
        server = rig.start(name)
        assert Client(server).get(f"{API}/executions/{parent_id}") == settled
        assert len(rig.orders.requests) == 3
        server.stop()


def test_the_walkthrough_host_compensates_with_built_in_runtimes_only(
    clean_tables: None,
    pg_settings: IntegrationTestDatabaseSettings,
    tmp_path: Path,
    servers: list[LiveServer],
) -> None:
    """The steps of ``docs/testing/m6-phase5-retry-compensation-walkthrough.md`` (part B).

    The host is ``scripts/demo/m6_restart_host.py``: the normal server, built-in runtimes only. The
    first step is a ``mock`` agent (succeeds), the second an ``llm`` agent on the offline ``bad``
    model (a definite rejection). No injection; the saved chain is read from a second process."""
    env = server_environment(pg_settings)
    host = LiveServer(env, tmp_path, "first", HOST).start()
    servers.append(host)
    host.wait_until_ready()
    client = Client(host)
    base = {"display_name": "x", "input_schema": ANY, "output_schema": ANY}
    for key in ("book-step", "undo-step"):
        client.publish(
            "agents",
            {"key": key, "runtime_type": "mock", "role": "specialist", "config": base},
        )
    bad = {
        "llm_config_version": 1,
        "instructions": "Rejected.",
        "model": {"provider": "fake", "name": "bad"},
        "generation": {"max_output_tokens": 100},
    }
    client.publish(
        "agents",
        {
            "key": "charge-step",
            "runtime_type": "llm",
            "role": "specialist",
            "config": base | {"runtime_config": bad},
        },
    )
    pins = [{"key": key, "version": 1} for key in ("book-step", "undo-step", "charge-step")]
    boss = client.publish(
        "agents",
        {
            "key": "saga-demo",
            "runtime_type": "workflow",
            "role": "supervisor",
            "config": base
            | {
                "delegates": pins,
                "runtime_config": {
                    "on_error": "compensate",
                    "steps": [
                        {
                            "id": "book",
                            "delegate": "book-step",
                            "input": {"q": "/input/q"},
                            "compensate": {
                                "delegate": "undo-step",
                                "input": {"booked": "/steps/book/output/echo/q"},
                            },
                        },
                        {"id": "charge", "delegate": "charge-step", "input": {"q": "/input/q"}},
                    ],
                    "output": {"answer": "/steps/charge/output"},
                },
                "execution": {"timeout_seconds": 20},
            },
        },
    )
    status, _, _ = http("POST", f"{host.base}{API}/agents/{boss}/execute", {"input": {"q": "x"}})
    assert status >= 400  # the original failure of the charge step is what the caller gets
    execution = client.get(f"{API}/executions?agent_id={boss}")["items"][0]["execution_id"]
    host.stop()

    second = LiveServer(env, tmp_path, "second", HOST).start()
    servers.append(second)
    second.wait_until_ready()
    detail = Client(second).get(f"{API}/executions/{execution}")
    assert detail["status"] == "failed"
    assert [
        (d["step"], d["mode"], d["attempt"], d["retry_of"], d["compensates"], d["outcome"])
        for d in detail["delegations"]
    ] == [
        ("book", "forward", 1, None, None, "succeeded"),
        ("charge", "forward", 1, None, None, "failed"),
        ("book", "compensation", 1, None, 1, "succeeded"),
    ]
    second.stop()
