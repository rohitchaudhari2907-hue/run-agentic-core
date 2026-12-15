"""The real Anthropic adapter (mocked transport, dummy key) through the API into ``run_agentic_test``.

Adapter-to-database evidence: the execution API runs the registered agent through the gateway and
the real ``anthropic`` client; the attempt is stored in PostgreSQL; a *fresh* application reads it
back through the history API; and the tables themselves are inspected for stored values and for
anything that must never be stored. Offline: no credential, no network, no live provider.
"""

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, text
from support.anthropic_stack import anthropic_settings, anthropic_stack
from support.anthropic_wire import (
    DUMMY_KEY,
    MISSING,
    PRIVATE,
    ZERO_USAGE,
    Handler,
    answer,
    ok,
    raises,
)
from support.database_settings import IntegrationTestDatabaseSettings
from support.openai_stack import Stack

pytest.importorskip("anthropic")

import httpx2 as httpx

from run_agentic.loops import selector_loop_factory
from run_agentic.main import create_app


def pg_settings_for(pg: IntegrationTestDatabaseSettings) -> Any:
    return anthropic_settings(
        repository_backend="postgresql",
        database_host=pg.host,
        database_port=pg.port,
        database_name=pg.name,
        database_user=pg.app_user,
        database_password=pg.app_password.get_secret_value(),
        database_connect_timeout_seconds=2,
        database_pool_timeout_seconds=3,
    )


@pytest.fixture
def make_stack(pg_settings: IntegrationTestDatabaseSettings, clean_tables: None) -> Any:
    def build(handler: Handler, **kwargs: Any) -> Stack:
        return anthropic_stack(handler, pg_settings_for(pg_settings), **kwargs)

    return build


def client_for(app: Any) -> TestClient:
    return TestClient(
        app, raise_server_exceptions=False, backend_options={"loop_factory": selector_loop_factory}
    )


def serving(stack: Stack) -> TestClient:
    return client_for(create_app(stack.settings, llm_gateway=stack.gateway))


def fresh_application(pg: IntegrationTestDatabaseSettings) -> TestClient:
    """A second application object with its own engine: it knows nothing of the first."""
    config = pg_settings_for(pg).model_copy(update={"llm_providers": "fake"})
    return client_for(create_app(config))


def stored(connection: Connection) -> dict[str, Any]:
    """Every stored value of the run, as text, for 'nothing private is persisted' checks."""
    connection.rollback()
    executions = [
        json.loads(r[0])
        for r in connection.execute(
            text("SELECT row_to_json(t)::text FROM run_core.agent_executions t")
        )
    ]
    attempts = [
        json.loads(r[0])
        for r in connection.execute(
            text(
                "SELECT row_to_json(t)::text FROM run_core.agent_execution_attempts t "
                "ORDER BY attempt_number"
            )
        )
    ]
    connection.rollback()
    return {"executions": executions, "attempts": attempts}


def test_a_completed_run_is_stored_and_read_back_by_a_fresh_application(
    make_stack: Any, pg_settings: IntegrationTestDatabaseSettings, owner_connection: Connection
) -> None:
    stack: Stack = make_stack(ok())
    with serving(stack) as client:
        response = stack.run(client, stack.register(client), "PRIVATE-QUESTION-1")
        first = stack.latest(client)
    assert response.status_code == 200, response.text
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)

    with fresh_application(pg_settings) as other:  # a different engine, pool and application
        again = Stack.latest(other)
    assert again == first  # identical, field for field
    assert again["status"] == "completed"
    assert again["usage"] == {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}
    assert again["usage_status"] == "reported"
    assert again["model"] == {
        "provider": "anthropic",
        "name": "claude-test",
        "response_model": "claude-test-2026",
        "fallback_used": False,
    }
    assert again["cost"] == {"estimated_usd": "0.000010", "price_table": "anthropic-prices"}
    (attempt,) = again["attempts"]
    assert (attempt["number"], attempt["outcome"], attempt["dispatched"]) == (1, "succeeded", True)
    assert attempt["provider_request_id"] == "req_hdr"
    assert attempt["estimated_cost"] == again["cost"]

    rows = stored(owner_connection)
    (execution_row,) = rows["executions"]
    (attempt_row,) = rows["attempts"]
    assert (execution_row["provider"], execution_row["model"]) == ("anthropic", "claude-test")
    assert execution_row["response_model"] == "claude-test-2026"
    assert (execution_row["input_tokens"], execution_row["output_tokens"]) == (12, 3)
    assert (attempt_row["estimated_cost_micros"], attempt_row["price_table_id"]) == (
        10,
        "anthropic-prices",
    )
    blob = json.dumps(rows)
    for private in ("PRIVATE-QUESTION-1", "Answer the question.", DUMMY_KEY, '"answer"'):
        assert private not in blob  # no prompt, input, output or credential reaches PostgreSQL


@pytest.mark.parametrize("absent", [MISSING, None])
def test_known_zero_and_absent_usage_are_stored_differently(
    make_stack: Any, owner_connection: Connection, absent: Any
) -> None:
    zero: Stack = make_stack(ok(usage=ZERO_USAGE))
    with serving(zero) as client:
        zero.run(client, zero.register(client))
    zero_rows = stored(owner_connection)
    assert (
        zero_rows["attempts"][0]["input_tokens"],
        zero_rows["attempts"][0]["output_tokens"],
    ) == (0, 0)
    assert zero_rows["attempts"][0]["estimated_cost_micros"] == 0  # known and free
    assert zero_rows["executions"][0]["usage_status"] == "reported"

    with owner_connection.begin():
        owner_connection.execute(
            text(
                "TRUNCATE "
                "run_core.run_budget_reservations, run_core.workflow_checkpoints, "
                "run_core.workflow_run_executions, run_core.workflow_runs, "
                "run_core.execution_requests, run_core.agent_delegations, run_core.tool_invocations, "
                "run_core.agent_execution_attempts, run_core.agent_executions, "
                "run_core.agent_versions, run_core.agents"
            )
        )
    unknown: Stack = make_stack(ok(usage=absent))
    with serving(unknown) as client:
        unknown.run(client, unknown.register(client, "unknown-usage"))
    unknown_rows = stored(owner_connection)
    assert unknown_rows["attempts"][0]["input_tokens"] is None  # NULL, not 0
    assert unknown_rows["attempts"][0]["output_tokens"] is None
    assert unknown_rows["attempts"][0]["estimated_cost_micros"] is None
    assert unknown_rows["executions"][0]["usage_status"] == "unknown"
    assert unknown_rows["executions"][0]["input_tokens"] is None


def test_a_refusal_is_stored_as_a_failed_run_with_its_usage_and_never_its_explanation(
    make_stack: Any, pg_settings: IntegrationTestDatabaseSettings, owner_connection: Connection
) -> None:
    handler = answer(
        stop_reason="refusal",
        content=[],
        stop_details={"type": "refusal", "category": "cyber", "explanation": PRIVATE},
    )
    stack: Stack = make_stack(handler)
    with serving(stack) as client:
        response = stack.run(client, stack.register(client))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "LLM_REFUSED"
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)
    with fresh_application(pg_settings) as other:
        record = Stack.latest(other)
    assert (record["status"], record["error_code"]) == ("failed", "LLM_REFUSED")
    assert record["usage"] == {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}
    assert [a["outcome"] for a in record["attempts"]] == ["refused"]
    assert PRIVATE not in json.dumps(record) + json.dumps(stored(owner_connection))


def test_the_ambiguous_timeout_is_one_request_zero_fallback_and_one_persisted_attempt(
    make_stack: Any, pg_settings: IntegrationTestDatabaseSettings, owner_connection: Connection
) -> None:
    stack: Stack = make_stack(raises(httpx.ReadTimeout("no answer")), fallback_script=[])
    with serving(stack) as client:
        agent_id = stack.register(client)  # the fallback route is published and enabled
        response = stack.run(client, agent_id)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "LLM_OUTCOME_UNKNOWN"
    assert len(stack.wire.requests) == 1  # exactly one transport request
    assert stack.fallback.calls == 0  # zero fallback calls

    rows = stored(owner_connection)
    assert len(rows["attempts"]) == 1  # one persisted attempt
    (row,) = rows["attempts"]
    assert (row["attempt_number"], row["provider"], row["model"]) == (1, "anthropic", "claude-test")
    assert (row["outcome"], row["dispatched"]) == ("outcome_unknown", True)
    assert row["error_code"] == "LLM_OUTCOME_UNKNOWN"
    assert row["input_tokens"] is None  # unknown, not zero
    assert row["estimated_cost_micros"] is None
    (execution_row,) = rows["executions"]
    assert (execution_row["status"], execution_row["usage_status"]) == ("failed", "unknown")

    with fresh_application(pg_settings) as other:  # read back by a fresh application
        record = Stack.latest(other)
    assert record["status"] == "failed"
    assert [(a["outcome"], a["dispatched"], a["usage"]) for a in record["attempts"]] == [
        ("outcome_unknown", True, None)
    ]
    assert record["usage"] is None
    assert record["usage_status"] == "unknown"


def test_a_fallback_after_a_provider_outage_stores_both_attempts_in_order(
    make_stack: Any, pg_settings: IntegrationTestDatabaseSettings
) -> None:
    from support.anthropic_wire import http_status

    stack: Stack = make_stack(http_status(529, error_type="overloaded_error"))
    with serving(stack) as client:
        stack.run(client, stack.register(client))
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 1)
    with fresh_application(pg_settings) as other:
        record = Stack.latest(other)
    assert [(a["number"], a["provider"], a["outcome"]) for a in record["attempts"]] == [
        (1, "anthropic", "unavailable"),
        (2, "fake", "succeeded"),
    ]
    assert record["model"]["fallback_used"] is True
    assert record["usage_status"] == "partial"


def test_the_deadline_during_the_call_is_one_persisted_timed_out_attempt(
    make_stack: Any, owner_connection: Connection
) -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError  # pragma: no cover

    stack: Stack = make_stack(slow, fallback_script=[])
    with serving(stack) as client:
        response = stack.run(client, stack.register(client, version_timeout=1.5))
    assert response.status_code == 504
    assert (len(stack.wire.requests), stack.fallback.calls) == (1, 0)
    rows = stored(owner_connection)
    assert [(a["outcome"], a["dispatched"]) for a in rows["attempts"]] == [("timed_out", True)]
    assert rows["executions"][0]["status"] == "timed_out"
