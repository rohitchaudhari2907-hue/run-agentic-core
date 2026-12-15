"""Request idempotency, checkpoints and resume as an API client sees them (M6 Phase 6, memory
mode). The same behaviours run on PostgreSQL in ``test_pg_runs_resume.py``."""

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from support.delegation import AGENTS, EXECUTIONS, Handlers, body, published, settings

from run_agentic.domain.errors import ResumeInProgressError
from run_agentic.main import create_app

SECRET = "SECRET-PAYLOAD-12345"
KEY = "request-key-0001"


@pytest.fixture
def handlers() -> Handlers:
    return Handlers()


@pytest.fixture
def api(handlers: Handlers) -> Iterator[TestClient]:
    app = create_app(settings(), python_handlers=handlers.registry())
    with TestClient(app, raise_server_exceptions=False) as client:
        executor = app.state.container.executor
        # a supervisor with under half a second left starts no further child (deterministic)
        executor._delegation_policy = replace(
            executor._delegation_policy,
            min_slice_seconds=0.5,
        )
        yield client


def two_steps(api: TestClient, *, second: str = "echo", timeout: float = 1.5) -> str:
    """first (naps) -> second; the supervisor has ``timeout`` seconds."""
    published(api, body("first-step", "specialist", "python", handler="nap"))
    published(api, body("second-step", "specialist", "python", handler=second))
    steps = [
        {
            "id": "first",
            "delegate": "first-step",
            "input": {"seconds": "/input/nap", "n": "/input/n"},
        },
        {"id": "second", "delegate": "second-step", "input": {"from_first": "/steps/first/output"}},
    ]
    return published(
        api,
        body(
            "two-step-boss",
            "supervisor",
            "workflow",
            pins=(("first-step", 1), ("second-step", 1)),
            runtime_config={"steps": steps, "output": {"answer": "/steps/second/output/echo"}},
            timeout=timeout,
        ),
    )


def run_out_of_time(api: TestClient, boss: str, **extra: Any) -> str:
    """The first step succeeds and leaves too little time to start the second."""

    response = api.post(
        f"{AGENTS}/{boss}/execute", json={"input": {"nap": 1.0, "n": SECRET} | extra}
    )
    assert response.status_code == 504, response.text
    (item,) = api.get(EXECUTIONS, params={"agent_id": boss}).json()["items"]
    return str(item["execution_id"])


# --- request idempotency -------------------------------------------------------------------------


def test_a_repeated_key_returns_the_original_execution_and_runs_nothing(
    api: TestClient, handlers: Handlers
) -> None:
    agent = published(api, body("echo-agent", "specialist", "python", handler="echo"))
    headers = {"Idempotency-Key": KEY}
    first = api.post(f"{AGENTS}/{agent}/execute", json={"input": {"q": SECRET}}, headers=headers)
    again = api.post(f"{AGENTS}/{agent}/execute", json={"input": {"q": SECRET}}, headers=headers)

    assert first.status_code == 200
    assert "Idempotency-Replayed" not in first.headers
    assert again.status_code == 200
    assert again.headers["Idempotency-Replayed"] == "true"
    assert again.json() == {
        "execution_id": first.json()["execution_id"],
        "status": "completed",
        "run": None,
        "duplicate": True,
    }
    assert SECRET not in again.text  # history holds no output, so a duplicate returns none
    assert handlers.calls == [("echo-agent", 1)]  # the handler ran once
    assert api.get(EXECUTIONS).json()["total"] == 1


def test_an_unkeyed_execute_keeps_its_established_shape(api: TestClient) -> None:
    """Idempotency is opt-in: without the header the response is the one clients already know
    (the `run` field is the only addition, and it is null for anything but a workflow)."""
    agent = published(api, body("echo-agent", "specialist", "python", handler="echo"))
    response = api.post(f"{AGENTS}/{agent}/execute", json={"input": {"q": 1}})

    assert response.status_code == 200
    assert "Idempotency-Replayed" not in response.headers
    shape = response.json()
    assert "duplicate" not in shape  # that field exists only on a duplicate answer
    assert set(shape) == {
        "execution_id",
        "correlation_id",
        "agent_id",
        "agent_key",
        "version",
        "version_id",
        "status",
        "output",
        "duration_ms",
        "usage",
        "usage_status",
        "model",
        "attempt_count",
        "cost",
        "prompt",
        "tool_calls",
        "delegations",
        "run",
    }
    assert (shape["status"], shape["run"], shape["delegations"]) == ("completed", None, None)
    twice = api.post(f"{AGENTS}/{agent}/execute", json={"input": {"q": 1}})
    assert twice.json()["execution_id"] != shape["execution_id"]  # no key: always a new execution


def test_the_same_key_with_another_request_conflicts_and_discloses_nothing(
    api: TestClient, handlers: Handlers
) -> None:
    agent = published(api, body("echo-agent", "specialist", "python", handler="echo"))
    headers = {"Idempotency-Key": KEY}
    first = api.post(f"{AGENTS}/{agent}/execute", json={"input": {"q": "a"}}, headers=headers)
    clash = api.post(f"{AGENTS}/{agent}/execute", json={"input": {"q": "b"}}, headers=headers)
    version = api.post(
        f"{AGENTS}/{agent}/execute", json={"input": {"q": "a"}, "version": 1}, headers=headers
    )

    assert clash.status_code == 409
    assert clash.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert first.json()["execution_id"] not in clash.text
    assert version.status_code == 409  # the version as sent is part of the fingerprint
    assert handlers.calls == [("echo-agent", 1)]


def test_a_malformed_key_is_rejected_and_no_key_runs_every_time(
    api: TestClient, handlers: Handlers
) -> None:
    agent = published(api, body("echo-agent", "specialist", "python", handler="echo"))
    for bad in ("short", "has spaces in it", "x" * 129):
        response = api.post(
            f"{AGENTS}/{agent}/execute", json={"input": {}}, headers={"Idempotency-Key": bad}
        )
        assert response.status_code == 422
    for _ in range(2):
        assert api.post(f"{AGENTS}/{agent}/execute", json={"input": {}}).status_code == 200
    assert len(handlers.calls) == 2


def test_a_request_refused_before_it_starts_does_not_consume_the_key(
    api: TestClient, handlers: Handlers
) -> None:
    agent = published(api, body("echo-agent", "specialist", "python", handler="echo"))
    headers = {"Idempotency-Key": KEY}
    missing = api.post(
        f"{AGENTS}/{agent}/execute", json={"input": {}, "version": 9}, headers=headers
    )
    assert missing.status_code == 404
    ran = api.post(f"{AGENTS}/{agent}/execute", json={"input": {}}, headers=headers)
    assert ran.status_code == 200  # the key was free


# --- checkpoint and resume ------------------------------------------------------------------------


def test_a_suspended_run_resumes_without_running_a_finished_step_again(
    api: TestClient, handlers: Handlers
) -> None:
    boss = two_steps(api)
    parent = run_out_of_time(api, boss)
    saved = api.get(f"{EXECUTIONS}/{parent}").json()
    assert saved["status"] == "timed_out"
    assert saved["run"]["state"] == "suspended"
    assert handlers.calls == [("first-step", 1)]

    resumed = api.post(f"{EXECUTIONS}/{parent}/resume")

    assert resumed.status_code == 200, resumed.text
    result = resumed.json()
    assert result["execution_id"] != parent
    assert result["output"] == {  # the reused output is the one the first run stored
        "answer": {"from_first": {"version": 1, "echo": {"seconds": 1.0, "n": SECRET}}}
    }
    assert result["run"]["state"] == "completed"
    assert result["run"]["reused_steps"] == ["first"]
    assert (result["run"]["ordinal"], result["run"]["resumed_from"]) == (2, parent)
    assert result["run"]["run_id"] == parent
    assert handlers.calls == [("first-step", 1), ("second-step", 1)]  # the first ran once
    assert [d["step"] for d in result["delegations"]] == ["second"]
    # the run is reachable from either execution, and nothing returned an input or a payload
    assert api.get(f"{EXECUTIONS}/{result['execution_id']}").json()["run"]["state"] == "completed"
    texts = [api.get(f"{EXECUTIONS}/{i}").text for i in (parent, result["execution_id"])]
    texts.append(api.get(EXECUTIONS).text)
    assert all(SECRET not in text for text in texts)
    again = api.post(f"{EXECUTIONS}/{result['execution_id']}/resume")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "RUN_ALREADY_COMPLETED"
    assert handlers.calls == [("first-step", 1), ("second-step", 1)]


def test_a_blocked_run_cannot_be_resumed_and_names_the_step(
    api: TestClient, handlers: Handlers
) -> None:
    boss = two_steps(api, second="slow", timeout=1.5)
    response = api.post(f"{AGENTS}/{boss}/execute", json={"input": {"nap": 0, "n": SECRET}})
    assert response.status_code == 504
    (item,) = api.get(EXECUTIONS, params={"agent_id": boss}).json()["items"]
    parent = item["execution_id"]
    assert api.get(f"{EXECUTIONS}/{parent}").json()["run"]["state"] == "blocked"

    refused = api.post(f"{EXECUTIONS}/{parent}/resume")

    assert refused.status_code == 409
    error = refused.json()["error"]
    assert error["code"] == "RESUME_BLOCKED"
    assert [(d["loc"], d["type"]) for d in error["details"]] == [
        (["steps", "second"], "outcome_unknown")
    ]
    assert handlers.calls == [("first-step", 1), ("second-step", 1)]  # nothing was replayed
    assert api.get(EXECUTIONS, params={"agent_id": boss}).json()["total"] == 1  # no new execution


def test_a_finished_step_whose_output_is_lost_blocks_the_run_instead_of_running_again(
    api: TestClient, handlers: Handlers
) -> None:
    """INJECTION (labelled): the stored output of a succeeded step is removed behind the
    application's back. Resuming must not run the step again."""
    boss = two_steps(api)
    parent = run_out_of_time(api, boss)
    history = api.app.state.container.persistence.runs
    history._payloads[UUID(parent)]["first"] = None  # the injected loss

    refused = api.post(f"{EXECUTIONS}/{parent}/resume")

    assert refused.status_code == 409
    error = refused.json()["error"]
    assert error["code"] == "RESUME_BLOCKED"
    assert [(d["loc"], d["type"]) for d in error["details"]] == [
        (["steps", "first"], "output_unavailable")
    ]
    assert api.get(f"{EXECUTIONS}/{parent}").json()["run"]["state"] == "blocked"
    assert handlers.calls == [("first-step", 1)]  # the step was not run again
    again = api.post(f"{EXECUTIONS}/{parent}/resume")
    assert again.json()["error"]["code"] == "RESUME_BLOCKED"
    assert api.get(EXECUTIONS, params={"agent_id": boss}).json()["total"] == 1


def test_a_definitive_failure_is_not_resumable(api: TestClient, handlers: Handlers) -> None:
    boss = two_steps(api, second="boom")
    response = api.post(f"{AGENTS}/{boss}/execute", json={"input": {"nap": 0, "n": 1}})
    assert response.status_code == 500
    (item,) = api.get(EXECUTIONS, params={"agent_id": boss}).json()["items"]
    assert api.get(f"{EXECUTIONS}/{item['execution_id']}").json()["run"]["state"] == "failed"
    refused = api.post(f"{EXECUTIONS}/{item['execution_id']}/resume")
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "RUN_NOT_RESUMABLE")


def test_a_python_supervisor_is_outside_resumable_scope(api: TestClient) -> None:
    published(api, body("echo-agent", "specialist", "python", handler="echo"))
    boss = published(
        api, body("py-boss", "supervisor", "python", pins=(("echo-agent", 1),), handler="relay")
    )
    ran = api.post(
        f"{AGENTS}/{boss}/execute", json={"input": {"targets": ["echo-agent"], "arguments": {}}}
    )
    assert ran.status_code == 200
    assert ran.json()["run"] is None
    refused = api.post(f"{EXECUTIONS}/{ran.json()['execution_id']}/resume")
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "RUN_NOT_RESUMABLE")
    unknown = api.post(f"{EXECUTIONS}/{UUID(int=1)}/resume")
    assert unknown.status_code == 404


def test_the_operators_current_restrictions_are_rechecked_on_resume(
    api: TestClient, handlers: Handlers
) -> None:
    boss = two_steps(api)
    parent = run_out_of_time(api, boss)
    executor = api.app.state.container.executor
    policy = executor._delegation_policy
    executor._delegation_policy = replace(policy, disabled_agents=frozenset({"two-step-boss"}))

    refused = api.post(f"{EXECUTIONS}/{parent}/resume")

    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "AGENT_DISABLED")
    assert api.get(f"{EXECUTIONS}/{parent}").json()["run"]["state"] == "suspended"  # not consumed
    executor._delegation_policy = replace(policy, disabled_agents=frozenset({"second-step"}))
    blocked_delegate = api.post(f"{EXECUTIONS}/{parent}/resume")
    assert blocked_delegate.status_code == 409  # a disabled delegate is refused as in any run
    assert blocked_delegate.json()["error"]["code"] == "DELEGATE_DISABLED"
    assert handlers.calls == [("first-step", 1)]  # the finished step was never repeated
    executor._delegation_policy = policy


def test_a_resume_keeps_the_reservations_and_the_stricter_budget(
    api: TestClient, handlers: Handlers
) -> None:
    """The resumed tree starts with what earlier owners still hold; the cap is the stricter of
    the stored one and today's. (The reservation is placed directly in the memory store: a priced
    model attempt cannot be produced with the plain handlers.)"""
    executor = api.app.state.container.executor
    policy = executor._delegation_policy
    executor._delegation_policy = replace(policy, max_run_cost_micros=5000)
    boss = two_steps(api)
    parent = run_out_of_time(api, boss)
    history = api.app.state.container.persistence.runs
    held = {(parent, 1): 700, (parent, 2): 50}
    history._reserved[UUID(parent)] = dict(held)
    executor._delegation_policy = replace(policy, max_run_cost_micros=3000)  # stricter today
    seen: list[Any] = []
    real = executor._execute

    async def capture(*args: Any, **kwargs: Any) -> Any:
        tree = kwargs["tree"]  # as it is when the resumed run starts
        seen.append((tree.budget.limit_micros, dict(tree.budget.entries)))
        return await real(*args, **kwargs)

    executor._execute = capture

    resumed = api.post(f"{EXECUTIONS}/{parent}/resume")

    assert resumed.status_code == 200, resumed.text
    assert seen[0] == (3000, held)  # the stricter cap, and what earlier owners still hold


def test_two_simultaneous_resumes_run_the_remaining_step_once(
    api: TestClient, handlers: Handlers
) -> None:
    boss = two_steps(api, second="gated")
    parent = run_out_of_time(api, boss)
    executor = api.app.state.container.executor

    async def race() -> tuple[Any, ResumeInProgressError]:
        winner = asyncio.create_task(executor.resume(UUID(parent), correlation_id="corr-000001"))
        await handlers.entry("second-step").wait()  # the winner is inside its second step
        with pytest.raises(ResumeInProgressError) as lost:
            await executor.resume(UUID(parent), correlation_id="corr-000002")
        handlers.gate("second-step").set()
        return await winner, lost.value

    report, error = asyncio.run(race())

    assert error.execution_id == report.report.context.execution_id  # the loser is told the owner
    assert handlers.calls == [("first-step", 1), ("second-step", 1)]
    assert api.get(EXECUTIONS, params={"agent_id": boss}).json()["total"] == 2
