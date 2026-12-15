"""A host for resume and idempotency tests: Python handlers for the steps of a declarative workflow.

Like ``pg_tool_host.py`` it is killed with no shutdown hook; unlike it, every handler appends a
line to the file named by ``RUN_TEST_LOG`` before it does anything, so a test counts how often a
step really started, across any number of host processes. All settings come from the environment.

* ``nap``: sleeps ``seconds`` (leaves a supervisor without time for its next step).
* ``receipt``: calls the ``order-lookup`` REST tool for ``order_id``. The remote service sees one
  request per start.
* ``boom``: fails definitively (a handler error), after logging its start.
* ``hold``: waits until the file named by ``RUN_TEST_HOLD`` exists (or 60 seconds pass).

The delegation policy is the production one except that a step needs half a second of time to
start, which makes the "no time for the next step" case deterministic.
"""

import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path

import uvicorn

from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.core.config import Settings
from run_agentic.main import create_app


def _log(request: HandlerRequest) -> None:
    with Path(os.environ["RUN_TEST_LOG"]).open("a", encoding="utf-8") as log:
        log.write(f"{request.agent_key}\n")


async def nap(request: HandlerRequest) -> HandlerResult:
    _log(request)
    await asyncio.sleep(float(request.input.get("seconds", 0)))
    return HandlerResult({"napped": True})


async def receipt(request: HandlerRequest) -> HandlerResult:
    _log(request)
    assert request.tools is not None
    result = await request.tools.invoke("order-lookup", {"order_id": request.input["order_id"]})
    return HandlerResult({"status": result.data["status"]})  # type: ignore[call-overload,index]


async def boom(request: HandlerRequest) -> HandlerResult:
    _log(request)
    msg = "the step failed"
    raise RuntimeError(msg)


async def hold(request: HandlerRequest) -> HandlerResult:
    _log(request)
    release = os.environ["RUN_TEST_HOLD"]
    for _ in range(600):
        if os.path.exists(release):  # noqa: ASYNC240 - one stat call; a test host
            break
        await asyncio.sleep(0.1)
    return HandlerResult({"held": True})


if __name__ == "__main__":
    app = create_app(
        Settings(_env_file=None),  # type: ignore[call-arg]
        python_handlers={"nap": nap, "receipt": receipt, "hold": hold, "boom": boom},
    )
    executor = app.state.container.executor
    executor._delegation_policy = replace(executor._delegation_policy, min_slice_seconds=0.5)
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(sys.argv[1]),
        log_level="warning",
        loop="run_agentic.loops:selector_loop_factory",
    )
