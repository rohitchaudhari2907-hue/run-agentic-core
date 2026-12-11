"""LIVE-PROCESS evidence for M4 attempts: real launcher, real HTTP, real PostgreSQL, offline fake LLM.

* Process A runs the five flows (measured zero usage, unavailable usage, fallback, a failed call with
  known usage, a timeout after dispatch with fallback enabled) and is stopped gracefully. A
  **different** process B then reads every record through the history API and must return exactly
  the same bodies, with the exact attempt order and totals.
* Process C is killed with ``kill`` while a provider call is outstanding. The attempt was durable
  *before* the call, so a fresh process D, which reconciles at startup, finds it, resolves it as
  ``outcome_unknown`` (possibly sent, usage unknown), and never calls the provider again.

The fake provider needs no credential and no network. ``run_agentic_test`` only.
"""

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support.database_settings import IntegrationTestDatabaseSettings
from support.live_server import LiveServer, http, server_environment

API = "/api/v1"
ECHO_OUTPUT = {
    "type": "object",
    "properties": {"echo": {"type": "object"}},
    "required": ["echo"],
}
INPUT = {
    "type": "object",
    "properties": {"question": {"type": "string"}},
    "required": ["question"],
    "additionalProperties": False,
}
LLM_ENV = {
    "llm_providers": "fake",
    "llm_allowed_models": "fake:*",
    "llm_fallback_enabled": "true",
    "llm_min_attempt_seconds": "0.1",
    "llm_validation_reserve_seconds": "0.1",
    "llm_retry_base_delay_seconds": "0",
    "llm_retry_max_delay_seconds": "0",
    "execution_timeout_seconds": "5",
    "execution_recovery_grace_seconds": "0",
}
SENTINEL = "LIVE-SECRET-PROMPT-3d91"


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    path = tmp_path / "cwd"
    path.mkdir()
    return path


@pytest.fixture
def servers() -> Iterator[list[LiveServer]]:
    started: list[LiveServer] = []
    yield started
    for server in started:
        server.kill()  # only processes this test started, and only if still running


def launch(
    servers: list[LiveServer],
    pg: IntegrationTestDatabaseSettings,
    workdir: Path,
    name: str,
) -> LiveServer:
    server = LiveServer(server_environment(pg, **LLM_ENV), workdir, name)
    servers.append(server)
    server.start()
    server.wait_until_ready()
    return server


def register(
    server: LiveServer,
    key: str,
    model: str,
    *,
    fallback: str | None = None,
    timeout: float | None = None,
) -> str:
    runtime_config: dict[str, Any] = {
        "llm_config_version": 1,
        "model": {"provider": "fake", "name": model},
        "instructions": f"Answer. {SENTINEL}",
        "generation": {"max_output_tokens": 100},
        "limits": {"max_attempts": 3},
    }
    if fallback is not None:
        runtime_config["fallbacks"] = [{"provider": "fake", "name": fallback}]
    status, created, _ = http(
        "POST",
        f"{server.base}{API}/agents",
        {
            "key": key,
            "runtime_type": "llm",
            "config": {
                "display_name": key,
                "description": "live",
                "input_schema": INPUT,
                "output_schema": ECHO_OUTPUT,
                "runtime_config": runtime_config,
                "execution": {} if timeout is None else {"timeout_seconds": timeout},
            },
        },
    )
    assert status == 201, created
    agent_id = created["agent"]["id"]
    status, published, _ = http(
        "POST",
        f"{server.base}{API}/agents/{agent_id}/versions/1/publish",
        {"expected_revision": created["version"]["revision"]},
    )
    assert status == 200, published
    return str(agent_id)


def execute(server: LiveServer, agent_id: str) -> tuple[int, Any]:
    status, body, _ = http(
        "POST", f"{server.base}{API}/agents/{agent_id}/execute", {"input": {"question": SENTINEL}}
    )
    return status, body


def execution_for(server: LiveServer, key: str) -> dict[str, Any]:
    """The newest execution record of an agent, with its attempts."""
    _, listing, _ = http("GET", f"{server.base}{API}/executions?limit=100")
    item = next(i for i in listing["items"] if i["agent_key"] == key)
    status, record, _ = http("GET", f"{server.base}{API}/executions/{item['execution_id']}")
    assert status == 200
    return dict(record)


def summary(record: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [(a["number"], a["model"], a["outcome"], a["dispatched"]) for a in record["attempts"]]


def test_five_flows_survive_a_process_change_with_exact_attempts_and_totals(
    pg_settings: IntegrationTestDatabaseSettings,
    clean_tables: None,
    workdir: Path,
    servers: list[LiveServer],
) -> None:
    first = launch(servers, pg_settings, workdir, "first")
    flows = {
        "zero-usage": execute(first, register(first, "zero-usage", "zero-usage")),
        "no-usage": execute(first, register(first, "no-usage", "no-usage")),
        "fallback": execute(first, register(first, "fallback", "quota", fallback="echo")),
        "refused": execute(first, register(first, "refused", "refuse")),
        "hung": execute(first, register(first, "hung", "hang", fallback="echo", timeout=2)),
    }
    assert {name: status for name, (status, _) in flows.items()} == {
        "zero-usage": 200,
        "no-usage": 200,
        "fallback": 200,
        "refused": 422,
        "hung": 504,
    }
    # The responses of the running process.
    assert flows["zero-usage"][1]["usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }
    assert flows["zero-usage"][1]["usage_status"] == "reported"
    assert flows["no-usage"][1]["usage"] is None
    assert flows["no-usage"][1]["usage_status"] == "unknown"
    assert flows["fallback"][1]["model"]["name"] == "echo"
    assert flows["fallback"][1]["model"]["fallback_used"] is True
    assert flows["fallback"][1]["attempt_count"] == 2
    assert flows["refused"][1]["error"]["code"] == "LLM_REFUSED"
    assert flows["hung"][1]["error"]["code"] == "AGENT_TIMEOUT"

    records = {name: execution_for(first, name) for name in flows}
    _, graceful = first.stop()
    assert graceful, "the first server had to be killed"

    # --- a different process reads everything back --------------------------------------------
    second = launch(servers, pg_settings, workdir, "second")
    assert second.process is not None
    assert second.process.pid != first.process.pid  # type: ignore[union-attr]
    for name, record in records.items():
        _, again, _ = http("GET", f"{second.base}{API}/executions/{record['execution_id']}")
        assert again == record, name  # identical, field for field, after a process change

    zero = records["zero-usage"]
    assert (zero["status"], zero["usage"], zero["usage_status"]) == (
        "completed",
        {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        "reported",
    )
    assert summary(zero) == [(1, "zero-usage", "succeeded", True)]
    assert zero["attempts"][0]["usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }

    unknown = records["no-usage"]
    assert (unknown["status"], unknown["usage"], unknown["usage_status"]) == (
        "completed",
        None,
        "unknown",
    )
    assert unknown["attempts"][0]["usage"] is None  # unknown, not zero
    assert unknown["cost"] is None

    fallback = records["fallback"]
    assert summary(fallback) == [
        (1, "quota", "quota_exhausted", True),
        (2, "echo", "succeeded", True),
    ]
    assert fallback["attempts"][0]["usage"] is None
    assert fallback["usage_status"] == "partial"  # the first call reported nothing
    assert fallback["usage"] == fallback["attempts"][1]["usage"]  # totals = what was reported
    assert fallback["model"]["name"] == "echo"
    assert fallback["model"]["fallback_used"] is True

    refused = records["refused"]
    assert (refused["status"], refused["error_code"]) == ("failed", "LLM_REFUSED")
    assert summary(refused) == [(1, "refuse", "refused", True)]
    assert refused["usage"] is not None
    assert refused["usage"] == refused["attempts"][0]["usage"]  # counted once, not doubled
    assert refused["usage"]["input_tokens"] > 0

    hung = records["hung"]
    assert (hung["status"], hung["error_code"], hung["usage"]) == (
        "timed_out",
        "AGENT_TIMEOUT",
        None,
    )
    assert summary(hung) == [(1, "hang", "timed_out", True)]  # one call; the fallback never ran
    assert hung["attempts"][0]["usage"] is None
    assert hung["attempt_count"] == 1
    assert SENTINEL not in str(records)  # no prompt or input anywhere in the history
    assert SENTINEL not in second.log_text()
    second.stop()


def test_a_killed_process_leaves_a_durable_attempt_that_is_resolved_without_replay(
    pg_settings: IntegrationTestDatabaseSettings,
    clean_tables: None,
    workdir: Path,
    servers: list[LiveServer],
) -> None:
    crashing = launch(servers, pg_settings, workdir, "crashing")
    agent_id = register(crashing, "crash-agent", "hang", fallback="echo")  # 5 s server deadline
    outcome: list[object] = []

    def call() -> None:
        try:
            outcome.append(execute(crashing, agent_id))
        except Exception as error:  # the connection dies with the process
            outcome.append(error)

    thread = threading.Thread(target=call, daemon=True)
    thread.start()

    record: dict[str, Any] | None = None
    for _ in range(100):  # wait for the attempt to be durable while the provider call is open
        time.sleep(0.1)
        _, listing, _ = http("GET", f"{crashing.base}{API}/executions")
        running = [i for i in listing["items"] if i["status"] == "running"]
        if running:
            _, candidate, _ = http(
                "GET", f"{crashing.base}{API}/executions/{running[0]['execution_id']}"
            )
            if candidate["attempts"]:
                record = candidate
                break
    assert record is not None, "the attempt never became durable"
    # Durable before the provider answered: running execution, one in-flight attempt.
    assert record["status"] == "running"
    assert [(a["number"], a["outcome"], a["dispatched"]) for a in record["attempts"]] == [
        (1, "in_flight", True)
    ]
    assert record["attempts"][0]["usage"] is None
    assert record["model"] is None  # totals exist only once the execution has ended

    crashing.kill()  # no shutdown, no finalisation, no terminal write
    thread.join(timeout=20)
    assert outcome  # the client lost its connection; nothing was returned
    time.sleep(5.5)  # let the execution deadline pass (the recovery grace is 0)

    fresh = launch(servers, pg_settings, workdir, "fresh")  # startup reconciliation runs here
    _, after, _ = http("GET", f"{fresh.base}{API}/executions/{record['execution_id']}")
    assert after["status"] == "interrupted"  # the outcome is unknown
    assert after["error_code"] == "EXECUTION_INTERRUPTED"
    assert after["usage"] is None  # unknown, never zero
    assert after["usage_status"] == "unknown"
    assert after["cost"] is None
    (attempt,) = after["attempts"]
    assert (attempt["number"], attempt["model"], attempt["outcome"]) == (
        1,
        "hang",
        "outcome_unknown",
    )
    assert attempt["dispatched"] is True  # never inferred "not dispatched" from a missing answer
    assert attempt["error_code"] == "EXECUTION_INTERRUPTED"
    assert attempt["usage"] is None
    assert attempt["duration_ms"] is None  # no duration is invented
    log = fresh.log_text()
    assert "model attempt" not in log  # the new process never called the provider
    assert "startup recovery marked executions interrupted" in log
    fresh.stop()
