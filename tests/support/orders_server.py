"""A real loopback HTTP service for REST tool tests: it records every request it receives.

The order id (the last part of ``/orders/{id}``) selects the behaviour. ``serve=False`` binds the
port without listening, so connections are refused until :meth:`start` is called.
"""

import json
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Received:
    method: str
    target: str  # the raw request target, still percent-encoded
    headers: dict[str, str]
    body: bytes


class OrdersServer:
    def __init__(self, *, serve: bool = True) -> None:
        self.requests: list[Received] = []
        self.release = threading.Event()  # ends the "slow" behaviour
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler(), False)
        self._server.daemon_threads = True
        self._server.handle_error = lambda *args: None  # type: ignore[method-assign]
        self._server.server_bind()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread: threading.Thread | None = None
        if serve:
            self.start()

    def start(self) -> None:
        self._server.server_activate()
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self.release.set()
        if self._thread is not None:
            self._server.shutdown()
        self._server.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _answer(
                self,
                status: int,
                body: bytes,
                headers: dict[str, str] | None = None,
                *,
                length: bool = True,
            ) -> None:
                self.send_response(status)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                if length:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _serve(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                headers = {name.lower(): value for name, value in self.headers.items()}
                server.requests.append(
                    Received(self.command, self.path, headers, self.rfile.read(size))
                )
                parts = urlsplit(self.path).path.split("/")
                order = parts[2] if len(parts) > 2 else ""
                found = json.dumps({"order_id": order, "status": "shipped"}).encode()
                if order == "slow":
                    server.release.wait(10)
                    self._answer(200, found)
                elif order == "drop":
                    self.close_connection = True  # no response at all
                elif order == "redirect":
                    self._answer(302, b"", {"Location": "/orders/1001"})
                elif order == "missing":
                    self._answer(404, b'{"detail": "RESPONSE-SECRET-91ab"}')
                elif order == "boom":
                    self._answer(500, b'{"detail": "RESPONSE-SECRET-91ab"}')
                elif order == "big":
                    self._answer(200, b'"' + b"x" * 5000 + b'"')
                elif order == "big-unsized":
                    self._answer(200, b'"' + b"x" * 5000 + b'"', length=False)
                elif order == "bad-json":
                    self._answer(200, b"{not json RESPONSE-SECRET-91ab")
                elif order == "bad-output":
                    self._answer(200, b'{"unexpected": "RESPONSE-SECRET-91ab"}')
                elif order == "compressed":
                    self._answer(200, found, {"Content-Encoding": "gzip"})
                elif order == "cookie":
                    self._answer(200, found, {"Set-Cookie": "session=abc; Path=/"})
                else:
                    self._answer(200, found)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

        return Handler
