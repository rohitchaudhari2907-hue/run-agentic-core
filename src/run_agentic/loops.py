"""Event-loop factory for the server and operator commands.

psycopg's async mode cannot run on Windows' default ``ProactorEventLoop`` (decision D1,
specification 003, section 3), so the launcher passes this factory to uvicorn
(``uvicorn --loop run_agentic.loops:selector_loop_factory``). On other platforms the selector loop
is already the default.
"""

import asyncio


def selector_loop_factory(use_subprocess: bool = False) -> asyncio.AbstractEventLoop:
    return asyncio.SelectorEventLoop()
