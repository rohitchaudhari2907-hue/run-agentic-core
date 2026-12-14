"""MCP tools over Streamable HTTP through named connections (M5 Phase 7, ADR-0019).

Needs the ``mcp`` extra. stdio is not supported.

One session per operation: connect and negotiate, ``tools/list``, at most one ``tools/call``,
close. The advertised contract is compared with the pinned hash before the call.

The SDK is used below its conveniences. ``Client.call_tool`` can resend a call, the SDK's
transport follows same-origin redirects and it logs whole messages at DEBUG, so:

* the call is sent once with ``ClientSession.send_request``;
* every request passes through :class:`_Guard`, which refuses redirects, compression, oversized
  answers and a second ``tools/call``, and notes whether the call was ever written;
* the SDK's loggers are silenced.

What a failure proves:

* **not delivered**: the ``tools/call`` request was never written (positive evidence);
* **rejected**: the server answered with a refusal (for a ``write`` tool, only one that shows the
  call was not processed);
* anything else after the call was written is left to the caller as **outcome unknown**.

Nothing here logs or puts into an exception a URL, header, argument, schema or result.
"""

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

import httpx2
import mcp_types as types
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

from run_agentic.application.ports import (
    PreparedToolCall,
    ToolAnswerInvalid,
    ToolAnswerRejected,
    ToolContractChanged,
    ToolContractUnavailable,
    ToolNotDelivered,
)
from run_agentic.domain.json_types import JsonObject, thaw_json
from run_agentic.domain.tool_connections import ToolConnection
from run_agentic.domain.tools import SideEffect, ToolConfig, ToolKind

_SILENCED: Final = ("mcp", "client")  # "client" is the SDK session's logger name
_HELD_AT_WARNING: Final = ("httpx2", "httpcore2")
_HEADERS_STARTED: Final = "send_request_headers.started"
_MAX_LISTING_BYTES: Final = 1_048_576
_MAX_LISTING_PAGES: Final = 10
_ENVELOPE_BYTES: Final = 16_384
_SETUP_SHARE: Final = 0.8  # of the time slice: connecting and listing may not use it all
_CLOSE_SHARE: Final = 0.5  # of what is left once answered: ending the session may use it


class _Stopped(Exception):
    """Raised from the transport to end a session; the reason is a flag on the guard."""


class _CappedStream(httpx2.AsyncByteStream):
    def __init__(self, inner: Any, guard: "_Guard") -> None:
        self._inner = inner
        self._guard = guard

    async def __aiter__(self) -> AsyncIterator[bytes]:
        seen = 0
        async for chunk in self._inner:
            seen += len(chunk)
            if seen > self._guard.max_bytes:
                self._guard.oversized = seen
                raise _Stopped
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


class _Guard(httpx2.AsyncBaseTransport):
    """The only path to the network for one session."""

    def __init__(
        self,
        inner: httpx2.AsyncBaseTransport,
        *,
        max_bytes: int,
        may_call: Callable[[], bool],
    ) -> None:
        self._inner = inner
        self._may_call = may_call
        self.max_bytes = max_bytes
        self.on_written: Callable[[], None] = lambda: None
        self.calls = 0
        self.written = False
        self.status: int | None = None  # of the tools/call response
        self.redirected = False
        self.unusable = False
        self.oversized: int | None = None

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        is_call = _json_rpc_method(request) == "tools/call"
        if is_call:
            if self.calls:
                raise _Stopped  # never sent twice, whatever asks for it
            self.calls += 1

            async def trace(name: str, info: object) -> None:
                if name.endswith(_HEADERS_STARTED):
                    if not self._may_call():
                        raise _Stopped
                    self.written = True
                    self.on_written()

            request.extensions = {**request.extensions, "trace": trace}
        request.headers["accept-encoding"] = "identity"
        response = await self._inner.handle_async_request(request)
        if is_call:
            self.status = response.status_code
        if 300 <= response.status_code < 400:
            self.redirected = True
        elif response.headers.get("content-encoding", "identity").lower() != "identity":
            self.unusable = True
        else:
            response.stream = _CappedStream(response.stream, self)
            return response
        await response.aclose()
        raise _Stopped

    async def aclose(self) -> None:
        await self._inner.aclose()


def _json_rpc_method(request: httpx2.Request) -> str | None:
    if request.method != "POST":
        return None
    body = json.loads(request.content)
    method = body.get("method") if isinstance(body, dict) else None
    return method if isinstance(method, str) else None


@dataclass
class _Exchange:
    changed: bool = False
    result: types.CallToolResult | None = None


class McpExecutor:
    def __init__(self, connections: Mapping[str, ToolConnection]) -> None:
        for name in _SILENCED:
            logging.getLogger(name).setLevel(logging.CRITICAL + 1)
        for name in _HELD_AT_WARNING:
            logging.getLogger(name).setLevel(logging.WARNING)
        self._connections = {name: c for name, c in connections.items() if c.kind is ToolKind.MCP}
        self._ssl = httpx2.create_ssl_context(trust_env=False)
        self._closed = False

    def is_usable(self, binding: JsonObject) -> bool:
        connection = self._connections.get(str(binding.get("connection")))
        return not self._closed and connection is not None and connection.usable

    @property
    def is_closed(self) -> bool:
        return self._closed

    async def aclose(self) -> None:
        self._closed = True  # sessions are per operation: nothing else is held open

    # --- publication ------------------------------------------------------------------------

    async def contract_hash(self, binding: JsonObject, *, timeout_seconds: float) -> str:
        """Ask the server once and hash what it advertises. Calls no tool."""
        if not self.is_usable(binding):
            raise ToolContractUnavailable(missing=False)
        found: list[types.Tool | None] = []

        async def look(client: Client) -> None:
            found.append(await _find(client, str(binding["tool"])))

        try:
            async with asyncio.timeout(timeout_seconds):
                await self._session(binding, self._guard(_MAX_LISTING_BYTES), timeout_seconds, look)
        except Exception:
            if not found:
                raise ToolContractUnavailable(missing=False) from None
        if not found or found[0] is None:
            raise ToolContractUnavailable(missing=True)
        return _hash(found[0])

    # --- execution --------------------------------------------------------------------------

    def prepare(
        self, config: ToolConfig, arguments: JsonObject, *, contract_hash: str
    ) -> PreparedToolCall:
        return _Call(self, config, arguments, contract_hash)

    # --- shared -----------------------------------------------------------------------------

    def _guard(self, max_bytes: int, may_call: Callable[[], bool] = lambda: False) -> _Guard:
        inner = httpx2.AsyncHTTPTransport(
            verify=self._ssl,
            trust_env=False,
            limits=httpx2.Limits(max_keepalive_connections=0),
        )
        return _Guard(inner, max_bytes=max_bytes, may_call=may_call)

    async def _session(
        self,
        binding: JsonObject,
        guard: _Guard,
        timeout_seconds: float,
        work: Callable[[Client], Awaitable[None]],
    ) -> None:
        connection = self._connections[str(binding["connection"])]
        headers = {}
        if connection.auth_header is not None and connection.auth_value is not None:
            headers[connection.auth_header] = connection.auth_value
        async with httpx2.AsyncClient(
            transport=guard, headers=headers, trust_env=False, timeout=timeout_seconds
        ) as http:
            transport = streamable_http_client(
                connection.base_url, http_client=http, max_sse_event_size=guard.max_bytes
            )
            async with Client(
                transport, mode="auto", cache=None, read_timeout_seconds=timeout_seconds
            ) as client:
                await work(client)


async def _find(client: Client, name: str) -> types.Tool | None:
    cursor: str | None = None
    for _ in range(_MAX_LISTING_PAGES):
        params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
        page = await client.session.list_tools(params=params)
        for tool in page.tools:
            if tool.name == name:
                return tool
        cursor = page.next_cursor
        if cursor is None:
            break
    return None


def _hash(tool: types.Tool) -> str:
    """The pinned contract: the advertised name, input schema and output schema, nothing else."""
    contract = {
        "name": tool.name,
        "inputSchema": tool.input_schema,
        "outputSchema": tool.output_schema,
    }
    canonical = json.dumps(contract, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


def _find_error(error: BaseException, kind: type[Exception]) -> Any:
    """The SDK wraps failures in nested exception groups."""
    if isinstance(error, kind):
        return error
    for inner in getattr(error, "exceptions", ()):
        if (found := _find_error(inner, kind)) is not None:
            return found
    return None


class _Call:
    def __init__(
        self,
        executor: McpExecutor,
        config: ToolConfig,
        arguments: JsonObject,
        contract_hash: str,
    ) -> None:
        self._executor = executor
        self._binding = config.binding
        self._write = config.side_effect is SideEffect.WRITE
        self._arguments = arguments
        self._contract_hash = contract_hash

    async def send(
        self, *, timeout_seconds: float, max_result_bytes: int, may_send: Callable[[], bool]
    ) -> object:
        name = str(self._binding["tool"])
        exchange = _Exchange()
        loop = asyncio.get_running_loop()
        ends_at = loop.time() + timeout_seconds
        limit_of_session: list[asyncio.Timeout] = []

        async def call(client: Client) -> None:
            tool = await _find(client, name)
            if tool is None or _hash(tool) != self._contract_hash:
                exchange.changed = True
                return
            params = types.CallToolRequestParams(name=name, arguments=thaw_json(self._arguments))
            exchange.result = await client.session.send_request(
                types.CallToolRequest(params=params), types.CallToolResult
            )
            # Closing is a courtesy: it must not run into the invoker's deadline.
            now = loop.time()
            limit_of_session[0].reschedule(now + max(0.0, ends_at - now) * _CLOSE_SHARE)

        # The answer may carry the data twice (text and structured content).
        limit = max(2 * max_result_bytes + _ENVELOPE_BYTES, _MAX_LISTING_BYTES)
        guard = self._executor._guard(limit, may_send)
        failure: Exception | None = None
        try:
            async with asyncio.timeout(timeout_seconds * _SETUP_SHARE) as setup:
                limit_of_session.append(setup)
                # Once the call is written only the invoker's own deadline applies.
                guard.on_written = lambda: setup.reschedule(None)
                await self._executor._session(self._binding, guard, timeout_seconds, call)
        except Exception as error:  # includes the SDK's exception groups
            failure = error
        if exchange.changed:
            raise ToolContractChanged
        if exchange.result is not None:  # an answer arrived: a failure while closing is moot
            return self._data(exchange.result)
        if not guard.written:
            raise ToolNotDelivered
        self._classify(guard, failure)
        raise RuntimeError("MCP call outcome unknown")

    def _data(self, result: types.CallToolResult) -> object:
        if result.result_type != "complete":
            raise ToolAnswerInvalid(None)
        if result.is_error:
            self._refused(definitive=not self._write)
        if result.structured_content is not None:
            return result.structured_content
        texts = [block.text for block in result.content if isinstance(block, types.TextContent)]
        if len(texts) != len(result.content):  # images, audio and resources are not accepted
            raise ToolAnswerInvalid(None)
        return {"text": texts}

    def _refused(self, *, definitive: bool) -> None:
        if definitive:
            raise ToolAnswerRejected
        raise RuntimeError("MCP call outcome unknown")

    def _classify(self, guard: _Guard, failure: Exception | None) -> None:
        """Raise what the evidence supports; return if the outcome is unknown."""
        if guard.oversized is not None or guard.unusable:
            raise ToolAnswerInvalid(guard.oversized)
        if guard.redirected:
            self._refused(definitive=not self._write)
        if failure is None:
            return
        if (error := _find_error(failure, MCPError)) is not None:
            code = error.error.code
            if code in (types.REQUEST_TIMEOUT, types.CONNECTION_CLOSED):
                return
            if code == types.PARSE_ERROR:
                raise ToolAnswerInvalid(None)
            status = guard.status or 0
            unprocessed = status < 500 and (
                code in (types.INVALID_PARAMS, types.METHOD_NOT_FOUND)
                or (status >= 400 and status != 408)
            )
            self._refused(definitive=unprocessed or not self._write)
        if _find_error(failure, ValueError) is not None:  # not a valid result of this protocol
            raise ToolAnswerInvalid(None)
