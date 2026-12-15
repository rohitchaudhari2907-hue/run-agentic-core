"""Agents, handlers and request bodies for delegation tests (M6 Phase 2; offline)."""

import asyncio
from typing import Any

from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.core.config import Settings
from run_agentic.domain.errors import RunAgenticError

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

    def registry(self) -> dict[str, Any]:
        return {
            "echo": self.echo,
            "slow": self.slow,
            "relay": self.relay,
            "tolerant": self.tolerant,
            "detach": self.detach,
        }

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
