"""ASGI middleware."""

import logging
import time

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from run_agentic.core.context import (
    CORRELATION_ID_HEADER,
    reset_correlation_id,
    sanitize_correlation_id,
    set_correlation_id,
)

logger = logging.getLogger("run_agentic.access")


class CorrelationIdMiddleware:
    """Binds a correlation ID to every HTTP request, echoes it back and logs the request.

    Pure ASGI (not ``BaseHTTPMiddleware``) so context variables and streaming behave
    predictably. The ID is also stored in ``scope["state"]`` so exception handlers that run
    outside this middleware (unhandled errors) can still read it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        correlation_id = sanitize_correlation_id(Headers(scope=scope).get(CORRELATION_ID_HEADER))
        scope.setdefault("state", {})["correlation_id"] = correlation_id
        token = set_correlation_id(correlation_id)
        status_code = 500
        started = time.perf_counter()

        async def send_with_header(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)[CORRELATION_ID_HEADER] = correlation_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            logger.info(
                "request completed",
                extra={
                    "correlation_id": correlation_id,
                    "method": scope["method"],
                    "path": scope["path"],
                    "status_code": status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                },
            )
            reset_correlation_id(token)
