"""Demonstration handlers used only by tests. Business handlers never live in the core."""

import asyncio
from typing import Any

from run_agentic.application.python_handlers import HandlerRequest, HandlerResult

SECRET = "SECRET-IN-HANDLER-TEXT"
CALLS: list[HandlerRequest] = []


async def echo(request: HandlerRequest) -> HandlerResult:
    CALLS.append(request)
    return HandlerResult({"text": request.input["text"]})


async def shout(request: HandlerRequest) -> HandlerResult:
    return HandlerResult({"text": str(request.input["text"]).upper(), "v": request.version})


async def slow(request: HandlerRequest) -> HandlerResult:
    await asyncio.sleep(10)
    return HandlerResult({"text": "never"})


async def boom(request: HandlerRequest) -> HandlerResult:
    raise RuntimeError(SECRET)


async def bad_output(request: HandlerRequest) -> HandlerResult:
    return HandlerResult({"text": 123})  # violates the usual output schema


async def secret_output(request: HandlerRequest) -> HandlerResult:
    return HandlerResult({"text": 123, "leak": SECRET})


async def raw_non_json(request: HandlerRequest) -> HandlerResult:
    result = HandlerResult.__new__(HandlerResult)
    object.__setattr__(result, "output", {"text": object()})
    return result


async def wrong_type(request: HandlerRequest) -> Any:
    return {"text": "plain dict"}


async def huge_output(request: HandlerRequest) -> HandlerResult:
    return HandlerResult({"text": "x" * 200_000})


async def metadata_probe(request: HandlerRequest) -> HandlerResult:
    return HandlerResult(
        {
            "text": request.context.execution_id,
            "correlation": request.context.correlation_id,
            "agent_key": request.agent_key,
        }
    )


class Counter:
    """Callable object with an async __call__ (also a valid handler)."""

    async def __call__(self, request: HandlerRequest) -> HandlerResult:
        return HandlerResult({"text": "counter"})


ALL = {
    "echo": echo,
    "shout": shout,
    "slow": slow,
    "boom": boom,
    "bad-output": bad_output,
    "secret-output": secret_output,
    "raw-non-json": raw_non_json,
    "wrong-type": wrong_type,
    "huge-output": huge_output,
    "metadata-probe": metadata_probe,
    "counter": Counter(),
}


async def blocking(request: HandlerRequest) -> HandlerResult:
    """Blocks the event loop with synchronous work (a misbehaving trusted handler)."""
    import time

    time.sleep(0.25)  # noqa: ASYNC251 - deliberately blocks the loop
    return HandlerResult({"text": "late"})


ALL["blocking"] = blocking
