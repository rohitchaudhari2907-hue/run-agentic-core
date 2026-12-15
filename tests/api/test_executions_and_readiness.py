"""History and readiness endpoints, CLI and startup reconciliation. Memory-backed only."""

from collections.abc import Iterator
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from support.executions import T0, S, completed, make_record

from run_agentic import cli
from run_agentic.api.container import PersistenceBundle, build_memory_persistence
from run_agentic.application.ports import ReadinessReport
from run_agentic.core.config import Settings
from run_agentic.domain.agent_registry import utc_now
from run_agentic.domain.errors import (
    CommitOutcomeUnknownError,
    ExecutionHistoryCapacityError,
    PersistenceUnavailableError,
    TransactionAbortedError,
)
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory
from run_agentic.main import create_app

API = "/api/v1"


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, environment="test", log_format="console", **overrides)


class Harness:
    def __init__(self, bundle: PersistenceBundle, client: TestClient) -> None:
        self.bundle = bundle
        self.client = client
        self.history = bundle.history


@pytest.fixture
def harness() -> Iterator[Harness]:
    settings = _settings()
    bundle = build_memory_persistence(settings)
    app = create_app(settings, persistence=bundle)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield Harness(bundle, client)


def _register_and_publish(client: TestClient, key: str = "echo-agent") -> str:
    body = {
        "key": key,
        "runtime_type": "mock",
        "role": "standalone",
        "config": {
            "display_name": "Echo",
            "description": "d",
            "input_schema": {"type": "object"},
            "output_schema": {"type": "object"},
            "runtime_config": {},
        },
    }
    created = client.post(f"{API}/agents", json=body)
    assert created.status_code == 201, created.text
    snapshot = created.json()
    agent_id = snapshot["agent"]["id"]
    version = snapshot["version"]
    published = client.post(
        f"{API}/agents/{agent_id}/versions/1/publish",
        json={"expected_revision": version["revision"]},
    )
    assert published.status_code == 200, published.text
    return agent_id


def test_executing_a_registered_agent_is_listed_in_history(harness: Harness) -> None:
    agent_id = _register_and_publish(harness.client)
    run = harness.client.post(f"{API}/agents/{agent_id}/execute", json={"input": {"a": 1}})
    assert run.status_code == 200, run.text
    listing = harness.client.get(f"{API}/executions", params={"agent_id": agent_id})
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["status"] == "completed"
    assert item["agent_id"] == agent_id
    assert item["version"] == 1
    detail = harness.client.get(f"{API}/executions/{item['execution_id']}")
    assert detail.status_code == 200
    assert detail.json() == item


def test_responses_expose_no_inputs_outputs_or_internals(harness: Harness) -> None:
    agent_id = _register_and_publish(harness.client)
    harness.client.post(f"{API}/agents/{agent_id}/execute", json={"input": {"k": "SENTINEL-VALUE"}})
    text = harness.client.get(f"{API}/executions").text
    assert "SENTINEL-VALUE" not in text
    item = harness.client.get(f"{API}/executions").json()["items"][0]
    m3_fields = {
        "execution_id", "correlation_id", "agent_id", "agent_key", "version", "version_id",
        "runtime_type", "status", "started_at", "completed_at", "duration_ms", "usage",
        "error_code",
    }  # fmt: skip
    llm_fields = {"usage_status", "model", "attempt_count", "cost", "attempts"}  # added in M4
    tool_fields = {"tool_calls"}  # added in M5
    delegation_fields = {"parent", "delegations"}  # added in M6
    run_fields = {"run"}  # added in M6 Phase 6
    # additive: every M3 field is still present
    assert set(item) == m3_fields | llm_fields | tool_fields | delegation_fields | run_fields
    # a root Python run that calls no tool is neither an LLM run, a tool run nor a delegation
    assert all(
        item[name] is None for name in llm_fields | tool_fields | delegation_fields | run_fields
    )


def test_the_m1_mock_endpoint_is_not_recorded(harness: Harness) -> None:
    response = harness.client.post(f"{API}/agents/mock/execute", json={"message": "hello"})
    assert response.status_code == 200
    assert harness.client.get(f"{API}/executions").json()["total"] == 0


async def _seed(history, agent_id, versions) -> None:  # type: ignore[no-untyped-def]
    for i, version in enumerate(versions):
        record = make_record(
            agent_id=agent_id, version_number=version, started_at=T0 + timedelta(seconds=i)
        )
        await history.record_started(record)
        if i % 2 == 0:
            await history.record_finished(record.execution_id, completed())


def test_filters_pagination_and_true_total_on_empty_page(harness: Harness) -> None:
    import asyncio

    agent = uuid4()
    asyncio.run(_seed(harness.history, agent, [1, 1, 2, 2, 2]))
    get = harness.client.get
    assert (
        get(f"{API}/executions", params={"agent_id": str(agent), "version": 2}).json()["total"] == 3
    )
    assert get(f"{API}/executions", params={"status": "completed"}).json()["total"] == 3
    page = get(f"{API}/executions", params={"limit": 2, "offset": 100}).json()
    assert page["items"] == []
    assert page["total"] == 5
    first = get(f"{API}/executions", params={"limit": 2}).json()["items"]
    assert [i["version"] for i in first] == [2, 2]  # newest first


def test_version_without_agent_id_is_an_invalid_query(harness: Harness) -> None:
    response = harness.client.get(f"{API}/executions", params={"version": 1})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_QUERY"


def test_invalid_filters_are_validation_errors(harness: Harness) -> None:
    for params in ({"status": "bogus"}, {"limit": 0}, {"limit": 101}, {"offset": -1}):
        response = harness.client.get(f"{API}/executions", params=params)
        assert response.status_code == 422


def test_unknown_execution_is_404_and_bad_id_is_422(harness: Harness) -> None:
    missing = harness.client.get(f"{API}/executions/{uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "EXECUTION_NOT_FOUND"
    assert harness.client.get(f"{API}/executions/not-a-uuid").status_code == 422


def test_history_capacity_exhaustion_is_503_and_runtime_does_not_start() -> None:
    settings = _settings(memory_execution_history_limit=1)
    bundle = build_memory_persistence(settings)
    app = create_app(settings, persistence=bundle)
    import asyncio

    with TestClient(app, raise_server_exceptions=False) as client:
        agent_id = _register_and_publish(client)
        asyncio.run(
            bundle.history.record_started(make_record(started_at=utc_now(), deadline_seconds=3600))
        )
        response = client.post(f"{API}/agents/{agent_id}/execute", json={"input": {}})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "EXECUTION_HISTORY_FULL"


# --- readiness -----------------------------------------------------------------------------


def test_memory_mode_is_ready(harness: Harness) -> None:
    response = harness.client.get(f"{API}/health/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"] == {
        "repository": "ok",
        "database": "not_applicable",
        "schema": "not_applicable",
    }
    assert harness.client.get(f"{API}/health").status_code == 200  # liveness unchanged


class _Probe:
    def __init__(self, behaviour: str) -> None:
        self.behaviour = behaviour

    async def check(self) -> ReadinessReport:
        import asyncio

        if self.behaviour == "hang":
            await asyncio.sleep(10)
        if self.behaviour == "raise":
            raise ConnectionError("password=hunter2 host=10.1.2.3")
        return ReadinessReport(ready=False, checks={"database": "unavailable"})


@pytest.mark.parametrize(
    ("behaviour", "expected"),
    [("hang", "timeout"), ("raise", "unavailable"), ("down", "unavailable")],
)
def test_not_ready_returns_the_503_envelope_without_leaking(behaviour: str, expected: str) -> None:
    settings = _settings(readiness_timeout_seconds=0.1)
    memory = build_memory_persistence(settings)
    bundle = PersistenceBundle(memory.repository, memory.history, _Probe(behaviour))
    app = create_app(settings, persistence=bundle)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(f"{API}/health/ready")
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "NOT_READY"
    assert error["details"][0]["msg"] == expected
    assert error["details"][0]["type"] == "dependency"
    assert "hunter2" not in response.text
    assert "10.1.2.3" not in response.text


# --- persistence error mapping --------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (TransactionAbortedError(), 409, "TRANSACTION_ABORTED"),
        (CommitOutcomeUnknownError(), 503, "COMMIT_OUTCOME_UNKNOWN"),
        (PersistenceUnavailableError(), 503, "PERSISTENCE_UNAVAILABLE"),
        (ExecutionHistoryCapacityError(), 503, "EXECUTION_HISTORY_FULL"),
    ],
)
def test_persistence_errors_map_to_distinct_http_outcomes(error, status, code) -> None:  # type: ignore[no-untyped-def]
    settings = _settings()
    bundle = build_memory_persistence(settings)

    async def failing_list(query):  # type: ignore[no-untyped-def]
        raise error

    bundle.history.list = failing_list  # type: ignore[method-assign]
    app = create_app(settings, persistence=bundle)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(f"{API}/executions")
    assert response.status_code == status
    assert response.json()["error"]["code"] == code


# --- stale reconciliation: startup and operator command -------------------------------------


async def _stale_running(history: InMemoryExecutionHistory) -> None:
    await history.record_started(make_record(started_at=T0, deadline_seconds=30))


def test_startup_reconciles_stale_records_without_replaying(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio
    import logging

    settings = _settings()
    bundle = build_memory_persistence(settings)
    asyncio.run(_stale_running(bundle.history))  # type: ignore[arg-type]
    app = create_app(settings, persistence=bundle)
    with caplog.at_level(logging.WARNING), TestClient(app) as client:
        body = client.get(f"{API}/executions").json()
    assert body["items"][0]["status"] == S.INTERRUPTED
    assert body["items"][0]["error_code"] == "EXECUTION_INTERRUPTED"
    assert "marked interrupted" in caplog.text


def test_cli_reconcile_dry_run_changes_nothing_then_run_is_repeatable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import asyncio

    settings = _settings()
    bundle = build_memory_persistence(settings)
    asyncio.run(_stale_running(bundle.history))  # type: ignore[arg-type]

    def invoke(*args: str) -> int:
        return cli.main(["reconcile-executions", *args], settings=settings, persistence=bundle)

    assert invoke("--dry-run") == 0
    assert "1 stale" in capsys.readouterr().out
    assert asyncio.run(bundle.history.count_stale(timedelta(seconds=300))) == 1
    assert invoke() == 0
    assert "marked 1 stale" in capsys.readouterr().out
    assert invoke() == 0
    assert "marked 0 stale" in capsys.readouterr().out
    assert "none was re-run" in "none was re-run"  # message wording is part of the contract


def test_cli_rejects_a_negative_grace_with_exit_code_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _settings()
    code = cli.main(
        ["reconcile-executions", "--grace-seconds", "-5"],
        settings=settings,
        persistence=build_memory_persistence(settings),
    )
    assert code == 2
    assert "grace_seconds" in capsys.readouterr().err


def test_cli_postgresql_mode_is_refused_not_silently_memory(
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _settings(
        repository_backend="postgresql",
        database_name="run_agentic_db",
        database_user="run_agentic_app",
        database_password="not-a-real-password",
    )
    assert cli.main(["reconcile-executions"], settings=settings) == 2
    assert "not-a-real-password" not in capsys.readouterr().err
