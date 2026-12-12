"""REST tools over named connections (M5 Phase 6, ADR-0019). Needs the ``rest`` extra.

One request per call: no redirects, no retries, no environment proxies, no cookies, no reused
connections. The response is read with a hard byte cap and must be JSON.

What a failure proves is what matters here:

* **not delivered** only with positive evidence: the connection could not be made, or the call was
  stopped before the request headers were written;
* **rejected**: the service answered with an error status (for a ``write`` tool, only a status
  that shows the request was not processed);
* anything else is left to the caller as **outcome unknown**.

Nothing here logs or puts into an exception a URL, header, argument or response.
"""

import json
import logging
from collections.abc import Callable, Mapping
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Final
from urllib.parse import quote

import httpx2

from run_agentic.application.ports import (
    PreparedToolCall,
    ToolAnswerInvalid,
    ToolAnswerRejected,
    ToolNotDelivered,
)
from run_agentic.domain.errors import ToolInputInvalidError
from run_agentic.domain.json_types import JsonObject, thaw_json
from run_agentic.domain.tool_connections import ToolConnection
from run_agentic.domain.tools import (
    REST_QUERY_METHODS,
    SideEffect,
    ToolConfig,
    ToolKind,
    path_parameter,
)

_QUIET_LOGGERS: Final = ("httpx2", "httpcore2")  # they log request URLs and response headers
_MAX_PATH_VALUE: Final = 512
_HEADERS_STARTED: Final = "send_request_headers.started"


class _Closed(Exception):
    """Raised from the transport, before the request is written, to stop a send."""


class HttpRestExecutor:
    def __init__(
        self,
        connections: Mapping[str, ToolConnection],
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        for name in _QUIET_LOGGERS:
            logging.getLogger(name).setLevel(logging.WARNING)
        self._connections = {n: c for n, c in connections.items() if c.kind is ToolKind.REST}
        self._client = httpx2.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            limits=httpx2.Limits(max_keepalive_connections=0),
            cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
            transport=transport,
        )

    def is_usable(self, binding: JsonObject) -> bool:
        connection = self._connections.get(str(binding.get("connection")))
        return connection is not None and connection.usable

    @property
    def is_closed(self) -> bool:
        return self._client.is_closed

    async def aclose(self) -> None:
        await self._client.aclose()

    def prepare(self, config: ToolConfig, arguments: JsonObject) -> PreparedToolCall:
        """Map validated arguments to one request. Raises before anything is recorded or sent."""
        connection = self._connections[str(config.binding["connection"])]
        method = str(config.binding["method"])
        values: dict[str, Any] = thaw_json(arguments)  # type: ignore[assignment]
        segments: list[str] = []
        used: set[str] = set()
        for segment in str(config.binding["path"]).split("/"):
            name = path_parameter(segment)
            if name is None:
                segments.append(segment)
                continue
            text = _scalar_text(values.get(name))
            if text in ("", ".", "..") or len(text) > _MAX_PATH_VALUE:
                raise ToolInputInvalidError  # would change which resource the path names
            segments.append(quote(text, safe=""))
            used.add(name)
        rest = {name: value for name, value in values.items() if name not in used}
        params: dict[str, str] | None = None
        body: dict[str, Any] | None = None
        if method in REST_QUERY_METHODS:
            params = {name: _scalar_text(value) for name, value in rest.items()} or None
        else:
            body = rest
        headers = {"accept": "application/json", "accept-encoding": "identity"}
        if connection.auth_header is not None and connection.auth_value is not None:
            headers[connection.auth_header] = connection.auth_value
        return _Call(
            self._client,
            method=method,
            url=connection.base_url + "/".join(segments),
            params=params,
            body=body,
            headers=headers,
            writes=config.side_effect is SideEffect.WRITE,
        )


def _scalar_text(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str | int | float):
        return str(value)
    raise ToolInputInvalidError


class _Call:
    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        method: str,
        url: str,
        params: dict[str, str] | None,
        body: dict[str, Any] | None,
        headers: dict[str, str],
        writes: bool,
    ) -> None:
        self._client = client
        self._method = method
        self._url = url
        self._params = params
        self._body = body
        self._headers = headers
        self._writes = writes

    async def send(
        self, *, timeout_seconds: float, max_result_bytes: int, may_send: Callable[[], bool]
    ) -> object:
        written = False

        async def trace(name: str, info: Any) -> None:
            nonlocal written
            if name.endswith(_HEADERS_STARTED):
                if not may_send():
                    raise _Closed
                written = True

        connecting = timeout_seconds * 0.8  # a connect timeout must be reported as such
        request = self._client.build_request(
            self._method,
            self._url,
            params=self._params,
            json=self._body,
            headers=self._headers,
            timeout=httpx2.Timeout(timeout_seconds, connect=connecting, pool=connecting),
            extensions={"trace": trace},
        )
        if not may_send():
            raise ToolNotDelivered
        try:
            response = await self._client.send(request, stream=True)
        except _Closed:
            raise ToolNotDelivered from None
        except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout):
            if written:
                raise
            raise ToolNotDelivered from None
        try:
            return await self._read(response, max_result_bytes)
        finally:
            await response.aclose()

    async def _read(self, response: httpx2.Response, max_bytes: int) -> object:
        status = response.status_code
        if not 200 <= status < 300:
            # A write that was redirected, timed out server-side or failed with 5xx may have
            # happened; only a plain client error shows that it did not.
            if self._writes and not (400 <= status < 500 and status != 408):
                msg = "the service answered without showing whether it acted"
                raise RuntimeError(msg)
            raise ToolAnswerRejected
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ToolAnswerInvalid(None)
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            raise ToolAnswerInvalid(int(declared))
        content = bytearray()
        async for chunk in response.aiter_raw():
            content += chunk
            if len(content) > max_bytes:
                raise ToolAnswerInvalid(len(content))
        try:
            return json.loads(content.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            raise ToolAnswerInvalid(len(content)) from None


def _reject_constant(name: str) -> None:
    raise ValueError(name)
