"""Agents calling pinned tools through the normal execute endpoint (M5 Phase 5).

One trusted handler serves every agent here; only the version's pins decide what it may call.
The ``add-numbers`` function counts its calls, so "not called" is measured, not assumed.
"""

import asyncio
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from support.tools import ARGUMENT_SENTINEL, RESULT_SENTINEL, config_body, start_execution

from run_agentic.api.container import PersistenceBundle, build_memory_persistence
from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.core.config import Settings
from run_agentic.domain.errors import PersistenceUnavailableError, ToolNotPermittedError
from run_agentic.domain.executions import ExecutionRecord, ExecutionRecordStatus
from run_agentic.domain.json_types import thaw_json
from run_agentic.domain.lifecycle import utc_now
from run_agentic.domain.tools import (
    SideEffect,
    ToolInvocationRecord,
    ToolKind,
)
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory
from run_agentic.main import create_app

AGENTS = "/api/v1/agents"
TOOLS = "/api/v1/tools"
EXECUTIONS = "/api/v1/executions"

NUMBERS: dict[str, Any] = {
    "type": "object",
    "properties": {"a": {"type": "number"}, "b": {"type": "number"}, "note": {"type": "string"}},
    "required": ["a", "b"],
    "additionalProperties": False,
}
ANSWER: dict[str, Any] = {
    "type": "object",
    "properties": {"sum": {"type": "number"}, "note": {"type": "string"}},
    "required": ["sum"],
}


class AddNumbers:
    def __init__(self) -> None:
        self.calls = 0
        self.gate: asyncio.Event | None = None
        self.gate_at = 0
        self.entered: asyncio.Event | None = None

    async def __call__(self, arguments: Any) -> object:
        self.calls += 1
        if self.entered is not None:
            self.entered.set()
        if self.gate is not None:  # hold every call until all expected ones have arrived
            if self.calls >= self.gate_at:
                self.gate.set()
            await self.gate.wait()
        result: dict[str, Any] = {"sum": arguments["a"] + arguments["b"]}
        if "note" in arguments:
            result["note"] = f"{RESULT_SENTINEL} {arguments['note']}"
        return result


class Handlers:
    def __init__(self) -> None:
        self.kept: list[Any] = []
        self.late: list[asyncio.Task[Any]] = []
        self.reached = asyncio.Event()

    async def sum_with_tool(self, request: HandlerRequest) -> HandlerResult:
        assert request.tools is not None
        self.kept.append(request.tools)
        result = await request.tools.invoke("add-numbers", thaw_json(request.input))  # type: ignore[arg-type]
        return HandlerResult({"sum": result.data["sum"]})  # type: ignore[call-overload,index]

    async def leaves_a_task_behind(self, request: HandlerRequest) -> HandlerResult:
        tools = request.tools
        assert tools is not None
        release = asyncio.Event()

        async def late() -> object:
            await release.wait()
            return await tools.invoke("add-numbers", {"a": 1, "b": 1})

        self.late.append(asyncio.create_task(late()))
        asyncio.get_running_loop().call_later(0.01, release.set)
        return HandlerResult({"sum": 0})

    async def returns_while_calling(self, request: HandlerRequest) -> HandlerResult:
        """Start a call, wait until it reaches ``self.reached``, and return without it."""
        assert request.tools is not None
        call = request.tools.invoke("add-numbers", {"a": 1, "b": 1})
        self.late.append(asyncio.create_task(call))
        await self.reached.wait()
        return HandlerResult({"sum": 0})


class Gate:
    """Holds an async step until released, and tells when the step was reached."""

    def __init__(self, reached: asyncio.Event) -> None:
        self.reached = reached
        self.release = asyncio.Event()

    def before(self, step: Any) -> Any:
        async def held(*args: Any) -> Any:
            self.reached.set()
            await self.release.wait()
            return await step(*args)

        return held


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "log_format": "console",
        "tools_enabled_kinds": "python",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


class World:
    def __init__(self, persistence: PersistenceBundle | None = None, **settings: Any) -> None:
        self.tool = AddNumbers()
        self.handlers = Handlers()
        self.persistence = persistence or build_memory_persistence(make_settings(**settings))
        self.app = create_app(
            make_settings(**settings),
            persistence=self.persistence,
            python_handlers={
                "sum-with-tool": self.handlers.sum_with_tool,
                "leaves-a-task": self.handlers.leaves_a_task_behind,
                "returns-while-calling": self.handlers.returns_while_calling,
            },
            python_tools={"add-numbers": self.tool},
        )
        self.api = TestClient(self.app, raise_server_exceptions=False)

    def restarted(self, **settings: Any) -> "World":
        """The same stored agents and tools under different operator settings."""
        return World(self.persistence, **settings)

    # --- set-up through the API ---------------------------------------------------------

    def publish_tool(self, key: str = "add-numbers", **config: Any) -> str:
        body = {"key": key, "kind": "python", "config": config_body(**config)}
        created = self.api.post(TOOLS, json=body)
        assert created.status_code == 201, created.text
        tool_id = str(created.json()["tool"]["id"])
        self.publish(TOOLS, tool_id, 1)
        return tool_id

    def publish(self, base: str, item_id: str, number: int, revision: int = 1) -> None:
        response = self.api.post(
            f"{base}/{item_id}/versions/{number}/publish", json={"expected_revision": revision}
        )
        assert response.status_code == 200, response.text

    def register(
        self,
        key: str,
        tools: list[tuple[str, int]] | None = None,
        *,
        handler: str = "sum-with-tool",
        runtime_type: str = "python",
    ) -> Any:
        config: dict[str, Any] = {
            "display_name": key,
            "input_schema": NUMBERS,
            "output_schema": ANSWER,
            "runtime_config": {"handler": handler} if runtime_type == "python" else {},
        }
        if tools is not None:
            config["tools"] = [{"key": k, "version": v} for k, v in tools]
        return self.api.post(
            AGENTS, json={"key": key, "runtime_type": runtime_type, "config": config}
        )

    def agent(self, key: str, tools: list[tuple[str, int]] | None = None, **kwargs: Any) -> str:
        created = self.register(key, tools, **kwargs)
        assert created.status_code == 201, created.text
        agent_id = str(created.json()["agent"]["id"])
        self.publish(AGENTS, agent_id, 1)
        return agent_id

    def run(self, agent_id: str, **extra: Any) -> Any:
        return self.api.post(
            f"{AGENTS}/{agent_id}/execute", json={"input": {"a": 2, "b": 3, **extra}}
        )

    def history_of(self, agent_id: str) -> list[dict[str, Any]]:
        """Full records, newest first: how to find a failed run, whose error has no ID."""
        listed = self.api.get(EXECUTIONS, params={"agent_id": agent_id}).json()["items"]
        return [self.api.get(f"{EXECUTIONS}/{item['execution_id']}").json() for item in listed]


def code(response: Any) -> str:
    return str(response.json()["error"]["code"])


def issues(response: Any) -> set[tuple[str, str]]:
    return {
        (".".join(str(p) for p in d["loc"]), d["type"]) for d in response.json()["error"]["details"]
    }


def outcomes(calls: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (c["tool_key"], c["tool_version"], c["outcome"], c["dispatched"], c["error_code"])
        for c in calls
    ]


@pytest.fixture
def world() -> Iterator[World]:
    value = World()
    with value.api:
        yield value


# --- the two agents -----------------------------------------------------------------------


def test_a_pinned_tool_is_called_once_and_recorded(world: World) -> None:
    world.publish_tool()
    agent_a = world.agent("agent-a", [("add-numbers", 1)])
    response = world.run(agent_a)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["output"] == {"sum": 5}
    assert world.tool.calls == 1
    expected = [("add-numbers", 1, "succeeded", True, None)]
    assert outcomes(body["tool_calls"]) == expected
    stored = world.api.get(f"{EXECUTIONS}/{body['execution_id']}").json()
    assert stored["status"] == "completed"
    assert outcomes(stored["tool_calls"]) == expected
    (call,) = stored["tool_calls"]
    assert (call["sequence"], call["kind"]) == (1, "python")
    assert call["argument_bytes"] > 0
    assert call["result_bytes"] > 0
    listed = world.api.get(EXECUTIONS).json()["items"]
    assert listed[0]["tool_calls"] is None  # details only on the single-record endpoint


def test_the_same_handler_without_a_pin_is_refused(world: World) -> None:
    world.publish_tool()
    agent_b = world.agent("agent-b")
    response = world.run(agent_b)
    assert (response.status_code, code(response)) == (403, "TOOL_NOT_PERMITTED")
    assert world.tool.calls == 0
    (stored,) = world.history_of(agent_b)
    assert stored["correlation_id"] == response.json()["error"]["correlation_id"]
    assert (stored["status"], stored["error_code"]) == ("failed", "TOOL_NOT_PERMITTED")
    assert outcomes(stored["tool_calls"]) == [
        ("add-numbers", None, "not_dispatched", False, "TOOL_NOT_PERMITTED")
    ]


def test_pins_stay_exact_and_archiving_blocks_only_new_ones(world: World) -> None:
    tool_id = world.publish_tool()
    agent_a = world.agent("agent-a", [("add-numbers", 1)])
    draft = world.api.post(f"{TOOLS}/{tool_id}/versions", json={"expected_tool_revision": 2})
    assert draft.status_code == 201, draft.text
    world.publish(TOOLS, tool_id, 2)
    assert world.run(agent_a).json()["tool_calls"][0]["tool_version"] == 1

    waiting = world.register("agent-waiting", [("add-numbers", 1)]).json()["agent"]["id"]
    archived = world.api.post(
        f"{TOOLS}/{tool_id}/versions/1/archive", json={"expected_revision": 2}
    )
    assert archived.status_code == 200, archived.text
    again = world.run(agent_a)
    assert again.json()["tool_calls"][0]["tool_version"] == 1
    refused = world.api.post(
        f"{AGENTS}/{waiting}/versions/1/publish", json={"expected_revision": 1}
    )
    assert (refused.status_code, code(refused)) == (422, "INVALID_AGENT_CONFIGURATION")
    assert ("tools.0.version", "archived") in issues(refused)
    assert world.tool.calls == 2


def test_current_operator_policy_applies_to_an_already_published_agent(world: World) -> None:
    world.publish_tool()
    agent_a = world.agent("agent-a", [("add-numbers", 1)])
    off = world.restarted(tools_enabled_kinds="")
    with off.api:
        response = off.run(agent_a)
        assert (response.status_code, code(response)) == (409, "TOOL_KIND_DISABLED")
        assert (world.tool.calls, off.tool.calls) == (0, 0)
        (stored,) = off.history_of(agent_a)
        assert outcomes(stored["tool_calls"]) == [
            ("add-numbers", 1, "not_dispatched", False, "TOOL_KIND_DISABLED")
        ]


def test_an_approval_required_pin_never_dispatches(world: World) -> None:
    world.publish_tool(requires_approval=True)
    agent_a = world.agent("agent-a", [("add-numbers", 1)])
    assert code(world.run(agent_a)) == "TOOL_APPROVAL_REQUIRED"
    assert world.tool.calls == 0


async def test_concurrent_executions_stay_isolated() -> None:
    world = World()
    with world.api:
        world.publish_tool()
        agent_a = UUID(world.agent("agent-a", [("add-numbers", 1)]))
        agent_b = UUID(world.agent("agent-b"))
        executor = world.app.state.container.executor
        world.tool.gate, world.tool.gate_at = asyncio.Event(), 5

        def run(agent_id: UUID, a: int) -> Any:
            data = {"a": a, "b": 100}
            return executor.execute(agent_id, None, data, correlation_id="concurrent-1")

        async with asyncio.timeout(5):
            results = await asyncio.gather(
                *(run(agent_a, n) for n in range(5)), run(agent_b, 9), return_exceptions=True
            )
    *reports, refused = results
    assert isinstance(refused, ToolNotPermittedError)
    assert [thaw_json(r.output) for r in reports] == [{"sum": n + 100} for n in range(5)]
    assert world.tool.calls == 5
    history = world.persistence.history
    for report in reports:
        records = await history.list_calls(report.report.context.execution_id)  # type: ignore[attr-defined]
        assert [(r.sequence, r.tool_version) for r in records] == [(1, 1)]
        assert records == report.tool_calls


# --- the interface ends with the execution -----------------------------------------------


async def test_a_retained_or_background_interface_cannot_call_afterwards() -> None:
    world = World()
    with world.api:
        world.publish_tool()
        agent_a = UUID(world.agent("agent-a", [("add-numbers", 1)]))
        lazy = UUID(world.agent("agent-lazy", [("add-numbers", 1)], handler="leaves-a-task"))
        executor = world.app.state.container.executor
        data = {"a": 2, "b": 3}
        first = await executor.execute(agent_a, None, data, correlation_id="retained-1")
        second = await executor.execute(lazy, None, data, correlation_id="retained-2")
        with pytest.raises(ToolNotPermittedError, match="execution has ended"):
            await world.handlers.kept[0].invoke("add-numbers", {"a": 1, "b": 1})
        async with asyncio.timeout(5):
            with pytest.raises(ToolNotPermittedError, match="execution has ended"):
                await world.handlers.late[0]
    assert world.tool.calls == 1
    history = world.persistence.history
    for report, count in ((first, 1), (second, 0)):
        records = await history.list_calls(report.report.context.execution_id)  # type: ignore[attr-defined]
        assert len(records) == count  # history of a finished execution does not change


@pytest.mark.parametrize("waiting_in", ["lookup", "record"])
@pytest.mark.parametrize("released", ["while-output-is-validated", "after-the-execution"])
async def test_a_call_not_yet_dispatched_when_the_handler_returns_is_never_sent(
    waiting_in: str, released: str
) -> None:
    world = World()
    with world.api:
        world.publish_tool()
        agent = UUID(world.agent("agent-a", [("add-numbers", 1)], handler="returns-while-calling"))
        gate = Gate(world.handlers.reached)
        if waiting_in == "lookup":
            tools: Any = world.persistence.tools
            tools.find_version = gate.before(tools.find_version)
        else:
            history: Any = world.persistence.history
            history.record_call_started = gate.before(history.record_call_started)
        executor: Any = world.app.state.container.executor
        refused: list[BaseException] = []

        async def let_the_call_go() -> None:
            gate.release.set()
            (result,) = await asyncio.gather(world.handlers.late[0], return_exceptions=True)
            assert isinstance(result, BaseException)
            refused.append(result)

        validate, seen = executor._validate, []

        async def validating(*args: Any) -> Any:
            seen.append(None)
            if len(seen) == 2 and released == "while-output-is-validated":  # input was first
                await let_the_call_go()
            return await validate(*args)

        executor._validate = validating
        async with asyncio.timeout(5):
            report = await executor.execute(
                agent, None, {"a": 2, "b": 3}, correlation_id="gated-run-1"
            )
            if released == "after-the-execution":
                await let_the_call_go()
    assert world.tool.calls == 0
    assert isinstance(refused[0], ToolNotPermittedError)
    records = await world.persistence.history.list_calls(report.report.context.execution_id)  # type: ignore[attr-defined]
    assert not [r for r in records if r.dispatched]


async def test_a_call_already_dispatched_may_finish_after_the_handler_returns() -> None:
    world = World()
    with world.api:
        world.publish_tool()
        agent = UUID(world.agent("agent-a", [("add-numbers", 1)], handler="returns-while-calling"))
        executor = world.app.state.container.executor
        finish = world.tool.gate = asyncio.Event()  # the function holds until released
        world.tool.gate_at, world.tool.entered = 99, world.handlers.reached
        async with asyncio.timeout(5):
            report = await executor.execute(
                agent, None, {"a": 2, "b": 3}, correlation_id="sent-run-1"
            )
            finish.set()
            (result,) = await asyncio.gather(world.handlers.late[0], return_exceptions=True)
    assert world.tool.calls == 1  # sent once, and it ran to completion
    # The execution ended without knowing the outcome, and history is never rewritten.
    assert isinstance(result, PersistenceUnavailableError)
    (record,) = await world.persistence.history.list_calls(report.report.context.execution_id)  # type: ignore[attr-defined]
    assert (record.dispatched, record.outcome, record.error_code) == (
        True,
        "outcome_unknown",
        "TOOL_OUTCOME_UNKNOWN",
    )


# --- fail closed ---------------------------------------------------------------------------


class CannotRecordCalls(InMemoryExecutionHistory):
    async def record_call_started(self, record: ToolInvocationRecord) -> bool:
        raise PersistenceUnavailableError


def test_if_the_call_cannot_be_recorded_it_is_not_made_and_other_runs_work() -> None:
    history = CannotRecordCalls()
    memory = build_memory_persistence(make_settings())
    bundle = PersistenceBundle(
        memory.repository,
        history,
        memory.readiness,
        tools=memory.tools,
        tool_invocations=history,
    )
    world = World(bundle)
    with world.api:
        world.publish_tool()
        agent_a = world.agent("agent-a", [("add-numbers", 1)])
        response = world.run(agent_a)
        assert (response.status_code, code(response)) == (503, "PERSISTENCE_UNAVAILABLE")
        assert world.tool.calls == 0
        (stored,) = world.history_of(agent_a)
        assert outcomes(stored["tool_calls"]) == [
            ("add-numbers", 1, "not_dispatched", False, "PERSISTENCE_UNAVAILABLE")
        ]
        plain = world.api.post("/api/v1/agents/mock/execute", json={"message": "hi"})
        assert plain.status_code == 200, plain.text


async def test_a_full_history_stops_the_run_before_any_call() -> None:
    world = World(memory_execution_history_limit=1)
    with world.api:
        world.publish_tool()
        agent_a = world.agent("agent-a", [("add-numbers", 1)])
    await start_execution(world.persistence.history, str(uuid4()))  # the only slot is busy
    with world.api:
        response = world.run(agent_a)
    assert (response.status_code, code(response)) == (503, "EXECUTION_HISTORY_FULL")
    assert world.tool.calls == 0


async def test_reconciliation_closes_a_stale_call_without_replaying_it() -> None:
    world = World()
    history = world.persistence.history
    execution_id, started_at = uuid4(), utc_now() - timedelta(hours=1)
    await history.record_started(
        ExecutionRecord(
            execution_id=execution_id,
            correlation_id="crashed-run-1",
            agent_id=uuid4(),
            agent_key="agent-a",
            version_id=uuid4(),
            version_number=1,
            runtime_type="python",
            status=ExecutionRecordStatus.RUNNING,
            started_at=started_at,
            deadline_at=started_at + timedelta(seconds=30),
        )
    )
    assert await history.record_call_started(  # type: ignore[attr-defined]
        ToolInvocationRecord(
            execution_id=str(execution_id),
            sequence=1,
            tool_key="add-numbers",
            announced_at=started_at,
            tool_version=1,
            tool_version_id=uuid4(),
            kind=ToolKind.PYTHON,
            side_effect=SideEffect.NONE,
            dispatched=True,
        )
    )
    await world.app.state.container.reconciler.run()
    with world.api:
        stored = world.api.get(f"{EXECUTIONS}/{execution_id}").json()
    assert stored["status"] == "interrupted"
    assert outcomes(stored["tool_calls"]) == [
        ("add-numbers", 1, "outcome_unknown", True, "TOOL_OUTCOME_UNKNOWN")
    ]
    assert world.tool.calls == 0


def test_arguments_and_results_stay_out_of_history_and_logs(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    world.publish_tool()
    agent_a = world.agent("agent-a", [("add-numbers", 1)])
    assert world.run(agent_a, note=ARGUMENT_SENTINEL).status_code == 200
    (stored,) = world.history_of(agent_a)
    for text in (str(stored), caplog.text):
        assert ARGUMENT_SENTINEL not in text
        assert RESULT_SENTINEL not in text


# --- the configuration ---------------------------------------------------------------------


def test_agents_without_tools_are_unchanged(world: World) -> None:
    for tools in (None, []):
        created = world.register(f"plain-{'none' if tools is None else 'empty'}", tools)
        config = created.json()["version"]["config"]
        assert (config["config_schema_version"], config["tools"]) == (1, [])


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        ([("add-numbers", 1), ("add-numbers", 1)], ("tools.1.key", "duplicate")),
        ([("add-numbers", 1), ("add-numbers", 2)], ("tools.1.key", "duplicate")),
        ([("add-numbers", 0)], ("tools.0.version", "value_error")),
        ([("Not A Key", 1)], ("tools.0.key", "pattern")),
    ],
    ids=["same-twice", "two-versions", "version-zero", "bad-key"],
)
def test_pin_shape_is_checked_when_a_draft_is_saved(
    world: World, tools: list[tuple[str, int]], expected: tuple[str, str]
) -> None:
    response = world.register("agent-a", tools)
    assert (response.status_code, code(response)) == (422, "INVALID_AGENT_CONFIGURATION")
    assert expected in issues(response)


def test_the_number_of_pins_is_bounded(world: World) -> None:
    response = world.register("agent-a", [(f"tool-{n}", 1) for n in range(17)])
    assert response.status_code == 422


def test_only_python_agents_may_pin_tools(world: World) -> None:
    response = world.register("agent-m", [("add-numbers", 1)], runtime_type="mock")
    assert (response.status_code, ("tools", "unsupported") in issues(response)) == (422, True)


def test_unresolved_pins_save_as_drafts_and_are_refused_at_publication(world: World) -> None:
    tool_id = world.publish_tool()
    world.api.post(f"{TOOLS}/{tool_id}/versions", json={"expected_tool_revision": 2})  # draft 2
    for index, (pin, expected) in enumerate(
        [
            (("missing-tool", 1), ("tools.0.key", "not_found")),
            (("add-numbers", 9), ("tools.0.version", "not_found")),
            (("add-numbers", 2), ("tools.0.version", "not_published")),
        ]
    ):
        created = world.register(f"agent-{index}", [pin])
        assert created.status_code == 201, created.text
        agent_id = created.json()["agent"]["id"]
        response = world.api.post(
            f"{AGENTS}/{agent_id}/versions/1/publish", json={"expected_revision": 1}
        )
        assert (response.status_code, code(response)) == (422, "INVALID_AGENT_CONFIGURATION")
        assert expected in issues(response)


def test_drafts_copy_pins_and_pinned_configurations_use_schema_version_two(world: World) -> None:
    world.publish_tool()
    agent_a = world.agent("agent-a", [("add-numbers", 1)])
    revision = world.api.get(f"{AGENTS}/{agent_a}").json()["revision"]
    draft = world.api.post(
        f"{AGENTS}/{agent_a}/versions", json={"expected_agent_revision": revision}
    ).json()
    assert draft["config"]["tools"] == [{"key": "add-numbers", "version": 1}]
    assert draft["config"]["config_schema_version"] == 2


def test_without_tool_storage_tool_free_runs_work_and_pins_report_unavailability() -> None:
    memory = build_memory_persistence(make_settings())
    bundle = PersistenceBundle(memory.repository, memory.history, memory.readiness)
    world = World(bundle)
    with world.api:
        created = world.register("agent-a", [("add-numbers", 1)])
        assert created.status_code == 201, created.text  # shape only, no registry needed
        agent_id = created.json()["agent"]["id"]
        response = world.api.post(
            f"{AGENTS}/{agent_id}/versions/1/publish", json={"expected_revision": 1}
        )
        assert (response.status_code, code(response)) == (503, "TOOL_REGISTRY_UNAVAILABLE")
        agent_b = world.agent("agent-b")
        assert code(world.run(agent_b)) == "TOOL_NOT_PERMITTED"
        plain = world.api.post("/api/v1/agents/mock/execute", json={"message": "hi"})
        assert plain.status_code == 200
    assert world.tool.calls == 0
