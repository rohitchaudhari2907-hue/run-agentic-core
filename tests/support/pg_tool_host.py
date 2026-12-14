"""A minimal host for process-death tests: one Python agent handler that calls a REST tool.

``python -m run_agentic serve`` registers no handlers, so a tool-calling agent needs a host. All
settings (database, connections file, secrets) come from the environment the test sets; the remote
service runs in the test process, so its request counter survives the death of this one.
"""

import sys

import uvicorn

from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.core.config import Settings
from run_agentic.main import create_app


async def lookup_order(request: HandlerRequest) -> HandlerResult:
    assert request.tools is not None
    result = await request.tools.invoke("order-lookup", {"order_id": request.input["order_id"]})
    return HandlerResult({"status": result.data["status"]})  # type: ignore[call-overload,index]


if __name__ == "__main__":
    app = create_app(
        Settings(_env_file=None),  # type: ignore[call-arg]
        python_handlers={"lookup-order": lookup_order},
    )
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(sys.argv[1]),
        log_level="warning",
        loop="run_agentic.loops:selector_loop_factory",
    )
