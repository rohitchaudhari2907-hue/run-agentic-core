"""Agents, handlers and request bodies for delegation tests (M6 Phase 2; offline)."""

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from uuid import UUID

from support.executions import make_record

from run_agentic.api.container import Container
from run_agentic.application.agent_registry import AgentConfigInput, RegisterAgentCommand
from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.core.config import Settings
from run_agentic.domain.agent_registry import AgentRef, AgentRole
from run_agentic.domain.delegation import DelegationRecord
from run_agentic.domain.errors import PersistenceUnavailableError, RunAgenticError
from run_agentic.domain.executions import ExecutionQuery, ExecutionRecord
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory
from run_agentic.main import create_app

AGENTS = "/api/v1/agents"
EXECUTIONS = "/api/v1/executions"
ANY = {"type": "object"}
SHORT_METRIC = {
    "type": "object",
    "properties": {"metric": {"type": "string", "maxLength": 40}},
    "required": ["metric"],
    "additionalProperties": False,
}


class Handlers:
    """Handler functions that count their calls, so refusals can be shown to run nothing."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.started = asyncio.Event()
        self.kept: list[HandlerRequest] = []
        self.spawned: list[asyncio.Task[Any]] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.entered: dict[str, asyncio.Event] = {}
        self.arrivals: asyncio.Queue[str] = asyncio.Queue()
        self.active = 0
        self.peak = 0

    def gate(self, key: str) -> asyncio.Event:
        """The event the ``gated`` handler of agent ``key`` waits for."""
        return self.gates.setdefault(key, asyncio.Event())

    def entry(self, key: str) -> asyncio.Event:
        """Set when the ``gated`` handler of agent ``key`` has started."""
        return self.entered.setdefault(key, asyncio.Event())

    def registry(self) -> dict[str, Any]:
        return {
            "echo": self.echo,
            "slow": self.slow,
            "relay": self.relay,
            "tolerant": self.tolerant,
            "detach": self.detach,
            "gated": self.gated,
            "boom": self.boom,
            "storage_down": self.storage_down,
            "nap": self.nap,
        }

    async def gated(self, request: HandlerRequest) -> HandlerResult:
        """Counts concurrent runs, then waits for its gate. Deterministic: no sleeping."""
        self.calls.append((request.agent_key, request.version))
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.entry(request.agent_key).set()
        self.arrivals.put_nowait(request.agent_key)
        try:
            await self.gate(request.agent_key).wait()
        finally:
            self.active -= 1
        return HandlerResult({"version": request.version, "echo": request.input})

    async def nap(self, request: HandlerRequest) -> HandlerResult:
        """Echoes after sleeping ``seconds`` (used to leave a supervisor without time for more)."""
        self.calls.append((request.agent_key, request.version))
        await asyncio.sleep(float(request.input.get("seconds", 0)))
        return HandlerResult({"version": request.version, "echo": request.input})

    async def storage_down(self, request: HandlerRequest) -> HandlerResult:
        """A handler that ran, and then reported a transient storage error of its own."""
        self.calls.append((request.agent_key, request.version))
        raise PersistenceUnavailableError

    async def boom(self, request: HandlerRequest) -> HandlerResult:
        self.calls.append((request.agent_key, request.version))
        msg = "the handler failed"
        raise RuntimeError(msg)

    async def echo(self, request: HandlerRequest) -> HandlerResult:
        self.calls.append((request.agent_key, request.version))
        assert request.agents is None or request.context.tree is not None
        return HandlerResult({"version": request.version, "echo": request.input})

    async def slow(self, request: HandlerRequest) -> HandlerResult:
        self.calls.append((request.agent_key, request.version))
        self.started.set()
        await asyncio.sleep(30)
        return HandlerResult({})

    async def relay(self, request: HandlerRequest) -> HandlerResult:
        """A supervisor: calls ``targets`` one after another with ``arguments``."""
        assert request.agents is not None
        self.kept.append(request)
        results = []
        for key in request.input["targets"]:
            results.append(await request.agents.invoke(key, request.input["arguments"]))
        return HandlerResult({"results": results})

    async def tolerant(self, request: HandlerRequest) -> HandlerResult:
        """A supervisor that calls ``targets`` concurrently and reports each error code."""
        assert request.agents is not None

        async def call(key: str) -> str:
            assert request.agents is not None
            try:
                await request.agents.invoke(key, request.input["arguments"])
            except RunAgenticError as error:
                return error.code
            return "ok"

        codes = await asyncio.gather(*(call(key) for key in request.input["targets"]))
        return HandlerResult({"codes": list(codes)})

    async def detach(self, request: HandlerRequest) -> HandlerResult:
        """A supervisor that returns while a child it started is still running."""
        assert request.agents is not None
        self.spawned.append(asyncio.create_task(request.agents.invoke("sleeper", {})))
        await self.started.wait()
        return HandlerResult({})


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"environment": "test", "log_format": "console"}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def body(
    key: str,
    role: str = "specialist",
    runtime: str = "mock",
    *,
    pins: tuple[tuple[str, int], ...] = (),
    handler: str = "echo",
    runtime_config: dict[str, Any] | None = None,
    input_schema: dict[str, Any] = ANY,
    output_schema: dict[str, Any] = ANY,
    timeout: float | None = None,
) -> dict[str, Any]:
    if runtime_config is None:
        runtime_config = {"handler": handler} if runtime == "python" else {}
    config: dict[str, Any] = {
        "display_name": key,
        "input_schema": input_schema,
        "output_schema": output_schema,
        "runtime_config": runtime_config,
    }
    if pins:
        config["delegates"] = [{"key": k, "version": v} for k, v in pins]
    if timeout is not None:
        config["execution"] = {"timeout_seconds": timeout}
    return {"key": key, "runtime_type": runtime, "role": role, "config": config}


def lookup_workflow(target: str = "datapoint-lookup") -> dict[str, Any]:
    return {
        "steps": [{"id": "lookup", "delegate": target, "input": {"metric": "/input/metric"}}],
        "output": {"answer": "/steps/lookup/output/echo"},
    }


def workflow_supervisor(
    key: str = "qsuite-supervisor", target: str = "datapoint-lookup"
) -> dict[str, Any]:
    return body(
        key,
        "supervisor",
        "workflow",
        pins=((target, 1),),
        runtime_config=lookup_workflow(target),
    )


def relay_supervisor(
    key: str, *pins: tuple[str, int], handler: str = "relay", timeout: float | None = None
) -> dict[str, Any]:
    return body(key, "supervisor", "python", pins=pins, handler=handler, timeout=timeout)


def published(api: Any, payload: dict[str, Any]) -> str:
    created = api.post(AGENTS, json=payload)
    assert created.status_code == 201, created.text
    agent_id: str = created.json()["agent"]["id"]
    done = api.post(f"{AGENTS}/{agent_id}/versions/1/publish", json={"expected_revision": 1})
    assert done.status_code == 200, done.text
    return agent_id


class World:
    def __init__(self, handlers: Handlers, **app_arguments: Any) -> None:
        self.handlers = handlers
        overrides = app_arguments.pop("overrides", {})
        app = create_app(
            settings(**overrides), python_handlers=handlers.registry(), **app_arguments
        )
        self.container: Container = app.state.container
        history = self.container.persistence.history
        assert isinstance(history, InMemoryExecutionHistory)
        self.history = history

    async def publish(self, payload: dict[str, Any], *, checked: bool = True) -> UUID:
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
        agent_id = (await self.container.registry.register(command)).agent.agent_id
        if checked:
            await self.container.registry.publish(agent_id, 1, expected_revision=1)
        else:  # stored data that publication would have refused
            await self.container.repository.publish_version(
                agent_id, 1, expected_revision=1, now=make_record().started_at
            )
        return agent_id

    def limit(self, **changes: Any) -> None:
        executor = self.container.executor
        executor._delegation_policy = replace(executor._delegation_policy, **changes)

    async def run(self, agent_id: UUID, data: Mapping[str, object] | None = None) -> Any:
        return await self.container.executor.execute(
            agent_id, None, data or {}, correlation_id="delegation-0001"
        )

    async def records(self) -> list[ExecutionRecord]:
        return list((await self.history.list(ExecutionQuery(limit=100))).items)

    async def root(self, agent_id: UUID) -> ExecutionRecord:
        (found,) = [r for r in await self.records() if r.agent_id == agent_id]
        return found

    async def delegations(self, agent_id: UUID) -> tuple[DelegationRecord, ...]:
        return await self.history.list_delegations((await self.root(agent_id)).execution_id)


def calls(*targets: str, **arguments: Any) -> dict[str, Any]:
    return {"targets": list(targets), "arguments": arguments}


def leaf(key: str = "lookup", handler: str = "echo") -> dict[str, Any]:
    return body(key, "specialist", "python", handler=handler)


class FlakyDelegations:
    """A delegation store whose next writes fail with the transient storage error.

    Deterministic injection of the failures a retry may follow: ``fail_create`` makes the next
    ``create_child`` calls fail before anything is written, ``fail_mark`` the next handler-start
    marks, and ``fail_refusal`` the next refusal writes (so an attempt cannot be recorded).
    Everything else passes through to the real store, in memory or PostgreSQL.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.fail_create = 0
        self.fail_mark = 0
        self.fail_refusal = 0
        self.calls: dict[str, int] = {"create_child": 0, "mark": 0, "refusal": 0}

    @staticmethod
    def _unavailable() -> None:
        from run_agentic.domain.errors import PersistenceUnavailableError

        raise PersistenceUnavailableError

    async def create_child(self, child: Any, delegation: Any) -> bool:
        self.calls["create_child"] += 1
        if self.fail_create > 0:
            self.fail_create -= 1
            self._unavailable()
        return bool(await self._inner.create_child(child, delegation))

    async def mark_delegation_started(self, child_execution_id: UUID, started_at: Any) -> bool:
        self.calls["mark"] += 1
        if self.fail_mark > 0:
            self.fail_mark -= 1
            self._unavailable()
        return bool(await self._inner.mark_delegation_started(child_execution_id, started_at))

    async def record_refusal(self, delegation: Any) -> bool:
        self.calls["refusal"] += 1
        if self.fail_refusal > 0:
            self.fail_refusal -= 1
            self._unavailable()
        return bool(await self._inner.record_refusal(delegation))

    async def list_delegations(self, parent_execution_id: UUID) -> Any:
        return await self._inner.list_delegations(parent_execution_id)


def make_flaky(container: Container) -> FlakyDelegations:
    """Put a :class:`FlakyDelegations` between the execution use case and its store."""
    executor = container.executor
    flaky = FlakyDelegations(executor._delegations)
    executor._delegations = flaky
    return flaky
