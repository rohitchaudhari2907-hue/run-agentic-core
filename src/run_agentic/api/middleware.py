"""ASGI middleware."""

import logging
import time

from fastapi import HTTPException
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


class BodySizeLimitMiddleware:
    """Rejects request bodies larger than ``max_bytes`` by counting the ASGI request stream.

    ``Content-Length`` is only a fast path: the real byte count of the stream is enforced, so a
    missing header, a lying header or chunked transfer encoding cannot bypass the limit, and the
    body is never buffered beyond the limit. The limit is applied while the application *reads*
    the body (before it is parsed). Exceeding it raises ``HTTPException(413)``, which the global
    handler turns into the standard error envelope with the correlation ID.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = Headers(scope=scope).get("content-length")
        declared_too_large = (
            declared is not None and declared.isdigit() and int(declared) > self.max_bytes
        )
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            if declared_too_large:
                raise self._too_large()
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise self._too_large()
            return message

        await self.app(scope, limited_receive, send)

    def _too_large(self) -> HTTPException:
        return HTTPException(
            status_code=413, detail=f"Request body exceeds the limit of {self.max_bytes} bytes."
        )
