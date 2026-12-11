"""A small TCP forwarder used to make a *real* network outage for the PostgreSQL tests.

The application connects to the proxy instead of the database. ``drop()`` closes every open
connection and resets new ones (like a database that went away), ``blackhole()`` accepts and holds
connections without answering (like a network partition: clients hang until their timeout), and
``allow()`` restores forwarding. No part of the database or driver is faked.
"""

import contextlib
import socket
import threading
from typing import Final

_BUFFER: Final = 65536


class TcpProxy:
    def __init__(self, target_host: str, target_port: int) -> None:
        self._target = (target_host, target_port)
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(64)
        self._listener.settimeout(0.1)
        self.port: int = self._listener.getsockname()[1]
        self._mode = "pass"
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    # --- control ---------------------------------------------------------------------------

    def allow(self) -> None:
        self._mode = "pass"

    def drop(self) -> None:
        self._mode = "drop"
        self._close_all()

    def blackhole(self) -> None:
        self._mode = "blackhole"
        self._close_all()

    def stop(self) -> None:
        self._stopped.set()
        self._close_all()
        self._listener.close()
        self._thread.join(timeout=2)

    # --- internals -------------------------------------------------------------------------

    def _close_all(self) -> None:
        with self._lock:
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            _close(sock)

    def _track(self, *socks: socket.socket) -> None:
        with self._lock:
            self._sockets.extend(socks)

    def _accept_loop(self) -> None:
        while not self._stopped.is_set():
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            mode = self._mode
            if mode == "drop":
                _close(client)
            elif mode == "blackhole":
                self._track(client)  # hold it open, never answer
            else:
                self._forward(client)

    def _forward(self, client: socket.socket) -> None:
        try:
            upstream = socket.create_connection(self._target, timeout=5)
            upstream.settimeout(None)
        except OSError:
            _close(client)
            return
        self._track(client, upstream)
        for source, sink in ((client, upstream), (upstream, client)):
            threading.Thread(target=_pump, args=(source, sink), daemon=True).start()


def _pump(source: socket.socket, sink: socket.socket) -> None:
    try:
        while data := source.recv(_BUFFER):
            sink.sendall(data)
    except OSError:
        pass  # the peer closed or the proxy dropped the connection on purpose
    finally:
        _close(source)
        _close(sink)


def _close(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()
