"""Delegation over HTTP (M6 Phase 2, memory mode)."""

import asyncio
import logging
from collections.abc import Iterator
from typing import Any

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from support.delegation import (
    AGENTS,
    EXECUTIONS,
    SHORT_METRIC,
    Handlers,
    body,
    published,
    relay_supervisor,
    settings,
    workflow_supervisor,
)

from run_agentic.main import create_app


@pytest.fixture
def handlers() -> Handlers:
    return Handlers()


@pytest.fixture
def api(handlers: Handlers) -> Iterator[TestClient]:
    app = create_app(settings(), python_handlers=handlers.registry())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def execute(api: TestClient, agent_id: str, data: dict[str, Any], **extra: Any) -> Any:
    return api.post(f"{AGENTS}/{agent_id}/execute", json={"input": data, **extra})


def records(api: TestClient, **query: Any) -> list[dict[str, Any]]:
    return api.get(EXECUTIONS, params=query).json()["items"]


def record(api: TestClient, execution_id: str) -> dict[str, Any]:
    return api.get(f"{EXECUTIONS}/{execution_id}").json()


def only_record(api: TestClient, agent_id: str) -> dict[str, Any]:
    (item,) = records(api, agent_id=agent_id)
    return record(api, item["execution_id"])


# --- the user story ------------------------------------------------------------------------------


def test_a_workflow_supervisor_runs_its_specialist(api: TestClient) -> None:
    published(api, body("datapoint-lookup", input_schema=SHORT_METRIC))
    supervisor = published(api, workflow_supervisor())

    response = execute(api, supervisor, {"metric": "defect_rate"})

    assert response.status_code == 200, response.text
    run = response.json()
    assert run["output"] == {"answer": {"metric": "defect_rate"}}
    (made,) = run["delegations"]
    assert (made["sequence"], made["step"], made["agent_key"], made["version"]) == (
        1,
        "lookup",
        "datapoint-lookup",
        1,
    )
    assert (made["outcome"], made["dispatched"], made["error_code"]) == ("succeeded", True, None)

    parent = record(api, run["execution_id"])
    child = record(api, made["child_execution_id"])
    assert parent["delegations"] == run["delegations"]
    assert parent["parent"] is None
    assert child["parent"] == {"execution_id": parent["execution_id"], "sequence": 1, "depth": 1}
    assert child["delegations"] is None
    assert child["execution_id"] != parent["execution_id"]
    assert child["correlation_id"] == parent["correlation_id"]
    assert (child["agent_key"], child["version"], child["status"]) == (
        "datapoint-lookup",
        1,
        "completed",
    )

    (listed,) = records(api, parent_execution_id=parent["execution_id"])
    assert listed["execution_id"] == child["execution_id"]
    assert listed["delegations"] is None  # details only on the single-record endpoint
    assert len(records(api)) == 2  # one start record each
    assert records(api, parent_execution_id=child["execution_id"]) == []


def test_the_pin_holds_after_a_different_v2_is_published(api: TestClient) -> None:
    specialist = published(api, body("datapoint-lookup", "specialist", "python"))
    supervisor = published(
        api,
        body(
            "boss",
            "supervisor",
            "workflow",
            pins=(("datapoint-lookup", 1),),
            runtime_config={
                "steps": [{"id": "one", "delegate": "datapoint-lookup", "input": {}}],
                "output": {"ran": "/steps/one/output/version"},
            },
        ),
    )
    agent = api.get(f"{AGENTS}/{specialist}").json()
    draft = api.post(
        f"{AGENTS}/{specialist}/versions", json={"expected_agent_revision": agent["revision"]}
    )
    assert draft.status_code == 201, draft.text
    assert (
        api.post(
            f"{AGENTS}/{specialist}/versions/2/publish", json={"expected_revision": 1}
        ).status_code
        == 200
    )

    assert execute(api, specialist, {}).json()["output"]["version"] == 2  # v2 is the default
    run = execute(api, supervisor, {}).json()
    assert run["output"] == {"ran": 1}
    assert run["delegations"][0]["version"] == 1


# --- refusals: no child, no handler call --------------------------------------------------------


def assert_refused(
    api: TestClient, supervisor: str, response: Any, status: int, code: str
) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    parent = only_record(api, supervisor)
    assert (parent["status"], parent["error_code"]) == ("failed", code)
    assert parent["correlation_id"] == response.json()["error"]["correlation_id"]
    (refused,) = parent["delegations"]
    assert (refused["outcome"], refused["dispatched"], refused["error_code"]) == (
        "not_dispatched",
        False,
        code,
    )
    assert refused["child_execution_id"] is None
    assert records(api, parent_execution_id=parent["execution_id"]) == []
    assert len(records(api)) == 1
    return refused


def test_invalid_mapped_input_is_refused_before_a_child_exists(
    api: TestClient, handlers: Handlers
) -> None:
    published(api, body("datapoint-lookup", "specialist", "python", input_schema=SHORT_METRIC))
    supervisor = published(api, workflow_supervisor())

    response = execute(api, supervisor, {"metric": "x" * 60})

    assert_refused(api, supervisor, response, 422, "DELEGATE_INPUT_INVALID")
    (detail,) = response.json()["error"]["details"]
    assert (detail["loc"], detail["type"]) == (["metric"], "maxLength")
    assert "x" * 60 not in response.text
    assert handlers.calls == []


def test_a_missing_mapped_value_is_refused(api: TestClient, handlers: Handlers) -> None:
    published(api, body("datapoint-lookup", "specialist", "python"))
    supervisor = published(api, workflow_supervisor())

    response = execute(api, supervisor, {})

    assert_refused(api, supervisor, response, 422, "DELEGATE_INPUT_INVALID")
    assert response.json()["error"]["details"][0]["type"] == "missing"
    assert handlers.calls == []


def test_a_python_supervisor_may_only_use_its_pins(api: TestClient, handlers: Handlers) -> None:
    published(api, body("lookup", "specialist", "python"))
    published(api, body("other", "specialist", "python"))
    supervisor = published(api, relay_supervisor("boss", ("lookup", 1)))

    response = execute(api, supervisor, {"targets": ["other"], "arguments": {}})

    refused = assert_refused(api, supervisor, response, 403, "DELEGATE_NOT_PERMITTED")
    assert (refused["agent_key"], refused["version"], refused["step"]) == ("other", None, None)
    assert handlers.calls == []


def test_an_archived_target_is_refused(api: TestClient, handlers: Handlers) -> None:
    specialist = published(api, body("datapoint-lookup", "specialist", "python"))
    supervisor = published(api, workflow_supervisor())
    revision = api.get(f"{AGENTS}/{specialist}").json()["revision"]
    archived = api.post(
        f"{AGENTS}/{specialist}/archive", json={"expected_agent_revision": revision}
    )
    assert archived.status_code == 200, archived.text

    response = execute(api, supervisor, {"metric": "m"})

    assert_refused(api, supervisor, response, 409, "DELEGATE_NOT_EXECUTABLE")
    assert handlers.calls == []


def test_a_disabled_agent_runs_neither_directly_nor_as_a_delegate(handlers: Handlers) -> None:
    app = create_app(
        settings(disabled_agents="datapoint-lookup"), python_handlers=handlers.registry()
    )
    with TestClient(app, raise_server_exceptions=False) as api:
        specialist = published(api, body("datapoint-lookup", "specialist", "python"))
        supervisor = published(api, workflow_supervisor())  # publication is not blocked

        direct = execute(api, specialist, {})
        assert (direct.status_code, direct.json()["error"]["code"]) == (409, "AGENT_DISABLED")
        assert records(api) == []  # like an archived agent: nothing is recorded

        response = execute(api, supervisor, {"metric": "m"})
        assert_refused(api, supervisor, response, 409, "DELEGATE_DISABLED")
    assert handlers.calls == []


def test_a_disabled_supervisor_is_refused_without_a_record(handlers: Handlers) -> None:
    app = create_app(
        settings(disabled_agents="qsuite-supervisor"), python_handlers=handlers.registry()
    )
    with TestClient(app, raise_server_exceptions=False) as api:
        published(api, body("datapoint-lookup", "specialist", "python"))
        supervisor = published(api, workflow_supervisor())
        response = execute(api, supervisor, {"metric": "m"})
        assert response.json()["error"]["code"] == "AGENT_DISABLED"
        assert records(api) == []
    assert handlers.calls == []


# --- failures after dispatch ----------------------------------------------------------------------


def test_a_child_that_exceeds_its_time_is_recorded_as_timed_out(
    api: TestClient, handlers: Handlers
) -> None:
    published(api, body("sleeper", "specialist", "python", handler="slow", timeout=0.2))
    supervisor = published(api, relay_supervisor("boss", ("sleeper", 1)))

    response = execute(api, supervisor, {"targets": ["sleeper"], "arguments": {}})

    assert (response.status_code, response.json()["error"]["code"]) == (504, "AGENT_TIMEOUT")
    parent = only_record(api, supervisor)
    (made,) = parent["delegations"]
    child = record(api, made["child_execution_id"])
    assert (parent["status"], child["status"]) == ("timed_out", "timed_out")
    assert (made["outcome"], made["dispatched"]) == ("timed_out", True)
    assert handlers.calls == [("sleeper", 1)]


def test_the_parent_deadline_bounds_the_child(api: TestClient) -> None:
    published(api, body("sleeper", "specialist", "python", handler="slow", timeout=20))
    supervisor = published(api, relay_supervisor("boss", ("sleeper", 1), timeout=0.8))

    response = execute(api, supervisor, {"targets": ["sleeper"], "arguments": {}})

    assert response.status_code == 504
    parent = only_record(api, supervisor)
    (made,) = parent["delegations"]
    child = record(api, made["child_execution_id"])
    assert child["status"] == "timed_out"  # the child's slice ends before the parent's deadline
    assert child["duration_ms"] < 800


def test_an_invalid_child_output_fails_the_run(api: TestClient) -> None:
    published(
        api,
        body(
            "lookup", "specialist", "python", output_schema={"type": "object", "required": ["no"]}
        ),
    )
    supervisor = published(api, relay_supervisor("boss", ("lookup", 1)))

    response = execute(api, supervisor, {"targets": ["lookup"], "arguments": {}})

    assert response.json()["error"]["code"] == "AGENT_OUTPUT_INVALID"
    (made,) = only_record(api, supervisor)["delegations"]
    assert (made["outcome"], made["error_code"]) == ("failed", "AGENT_OUTPUT_INVALID")


def test_the_supervisor_output_is_validated_too(api: TestClient) -> None:
    published(api, body("datapoint-lookup"))
    payload = workflow_supervisor()
    payload["config"]["output_schema"] = {"type": "object", "required": ["absent"]}
    supervisor = published(api, payload)

    response = execute(api, supervisor, {"metric": "m"})

    assert response.json()["error"]["code"] == "AGENT_OUTPUT_INVALID"
    parent = only_record(api, supervisor)
    assert parent["status"] == "failed"
    assert parent["delegations"][0]["outcome"] == "succeeded"  # the child did succeed


async def test_cancelling_the_request_cancels_the_child(handlers: Handlers) -> None:
    app = create_app(settings(), python_handlers=handlers.registry())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def publish(payload: dict[str, Any]) -> str:
            agent_id: str = (await client.post(AGENTS, json=payload)).json()["agent"]["id"]
            done = await client.post(
                f"{AGENTS}/{agent_id}/versions/1/publish", json={"expected_revision": 1}
            )
            assert done.status_code == 200, done.text
            return agent_id

        await publish(body("sleeper", "specialist", "python", handler="slow"))
        supervisor = await publish(relay_supervisor("boss", ("sleeper", 1)))
        request = asyncio.create_task(
            client.post(
                f"{AGENTS}/{supervisor}/execute",
                json={"input": {"targets": ["sleeper"], "arguments": {}}},
            )
        )
        async with asyncio.timeout(5):
            await handlers.started.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        await app.state.container.executor.drain()

        items = (await client.get(EXECUTIONS)).json()["items"]
        by_key = {item["agent_key"]: item for item in items}
        assert {item["status"] for item in items} == {"cancelled"}
        parent = (await client.get(f"{EXECUTIONS}/{by_key['boss']['execution_id']}")).json()
        (made,) = parent["delegations"]
        assert (made["outcome"], made["dispatched"]) == ("cancelled", True)
    assert handlers.calls == [("sleeper", 1)]


def test_payloads_stay_out_of_history_and_logs(
    api: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    published(api, body("datapoint-lookup", input_schema=SHORT_METRIC))
    published(api, body("lookup", "specialist", "python"))
    workflow = published(api, workflow_supervisor())
    trusted = published(api, relay_supervisor("boss", ("lookup", 1)))
    sentinel = "SECRET-PAYLOAD-91c4"

    assert execute(api, workflow, {"metric": sentinel}).status_code == 200
    assert execute(api, workflow, {"metric": sentinel * 4}).status_code == 422
    arguments = {"targets": ["lookup"], "arguments": {"note": sentinel}}
    assert execute(api, trusted, arguments).status_code == 200
    refused = {"targets": [sentinel], "arguments": {}}
    assert execute(api, trusted, refused).status_code == 403

    stored = [record(api, item["execution_id"]) for item in records(api, limit=100)]
    assert len(stored) == 6
    assert sentinel not in str(stored)
    assert sentinel not in caplog.text
    assert "delegating" in caplog.text  # the delegation itself is logged, by identifiers only
