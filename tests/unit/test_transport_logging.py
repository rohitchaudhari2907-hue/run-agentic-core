"""Response headers must not reach the application log, even at DEBUG.

Real transports over a loopback socket: the mocked-transport adapter tests never run
``httpcore2``, whose DEBUG trace prints every response header.
"""

import io
import logging
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from run_agentic.core.config import Settings
from run_agentic.core.logging import configure_logging

httpx2 = pytest.importorskip("httpx2")

SENTINEL = "HEADER-SENTINEL-41c7"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("content-length", 0)))
        self.server.received += 1  # type: ignore[attr-defined]
        self.send_response(400)
        self.send_header("Content-Length", "2")
        self.send_header("Set-Cookie", f"session={SENTINEL}")
        self.end_headers()
        self.wfile.write(b"{}")


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.received = 0  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def application_log(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
    """The application's own DEBUG logging, with every transport logger as a fresh process has it
    (other tests construct adapters, which change these process-wide levels)."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    names = [n for n in logging.root.manager.loggerDict if n.startswith("httpcore2")]
    saved = {n: logging.getLogger(n).level for n in {"httpcore2", *names}}
    for name in saved:
        logging.getLogger(name).setLevel(logging.NOTSET)
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    configure_logging(Settings(_env_file=None, environment="test", log_level="DEBUG"))
    yield output
    root.handlers[:] = handlers
    root.setLevel(level)
    for name, previous in saved.items():
        logging.getLogger(name).setLevel(previous)


async def test_response_headers_stay_out_of_the_application_log(
    server: ThreadingHTTPServer, application_log: io.StringIO
) -> None:
    async with httpx2.AsyncClient(trust_env=False) as client:
        answer = await client.post(f"http://127.0.0.1:{server.server_address[1]}/", json={})
    logging.getLogger("run_agentic.test").debug("debug logging is on")
    assert SENTINEL in answer.headers["set-cookie"]  # the header really arrived
    assert "debug logging is on" in application_log.getvalue()
    assert SENTINEL not in application_log.getvalue()


@pytest.mark.parametrize("provider_name", ["openai", "anthropic"])
async def test_provider_response_headers_stay_out_of_the_application_log(
    provider_name: str, server: ThreadingHTTPServer, application_log: io.StringIO
) -> None:
    pytest.importorskip(provider_name)
    from run_agentic.domain.json_types import freeze_json_object
    from run_agentic.domain.llm import LlmProviderError, LlmRequest, ModelRef
    from run_agentic.infrastructure.llm.anthropic_messages import AnthropicMessagesProvider
    from run_agentic.infrastructure.llm.openai_responses import OpenAiResponsesProvider

    port = server.server_address[1]

    class ToLoopback(httpx2.AsyncHTTPTransport):  # type: ignore[name-defined,misc]
        """The real transport; only the destination is replaced."""

        async def handle_async_request(self, request: Any) -> Any:
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=port)
            return await super().handle_async_request(request)

    kind = {"openai": OpenAiResponsesProvider, "anthropic": AnthropicMessagesProvider}
    client = httpx2.AsyncClient(transport=ToLoopback(trust_env=False))
    provider = kind[provider_name]("sk-dummy", http_client=client)
    request = LlmRequest(
        model=ModelRef(provider_name, "model-test"),
        instructions="i",
        input=freeze_json_object({"q": "1"}),
        output_schema=freeze_json_object({"type": "object", "additionalProperties": False}),
        strict_output=False,
        max_output_tokens=10,
        temperature=None,
        timeout_seconds=10,
    )
    try:
        with pytest.raises(LlmProviderError):
            await provider.invoke(request)
    finally:
        await provider.aclose()
    assert server.received == 1  # type: ignore[attr-defined]
    assert SENTINEL not in application_log.getvalue()
