"""Offline harness for the Bedrock adapter: the real aiobotocore client, no network, dummy keys.

The adapter's client is real (parameter validation, signing, the retry loop, response parsing).
Only the HTTP send is replaced, through botocore's ``before-send`` event: the handler returns a
synthetic ``AioAWSResponse`` (or raises an SDK exception), so no socket is ever opened. Every call
of the handler is **one transport request**: with retries enabled the SDK would call it again, so
``Wire.requests`` is an honest request counter.

``offline_aws`` additionally makes network access impossible and *detectable*: any attempt to
connect or resolve a non-loopback host (AWS endpoints, credential endpoints, instance metadata)
is recorded and fails the test at teardown, and the AWS configuration environment is cleared.
"""

import json
import os
import socket
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from support.openai_wire import PRIVATE

DUMMY_AWS = {
    "aws_access_key_id": "AKIAEXAMPLEEXAMPLE00",  # a placeholder: signing only, never sent anywhere
    "aws_secret_access_key": "test-not-a-secret-key-7c3e",
}
DUMMY_KEY = DUMMY_AWS["aws_secret_access_key"]
REQUEST_ID = "11111111-2222-3333-4444-555555555555"
USAGE = {"inputTokens": 12, "outputTokens": 3, "totalTokens": 15}
MISSING = object()
LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
Handler = Callable[[Any], Any]  # returns an AioAWSResponse (or an awaitable of one)

__all__ = [
    "DUMMY_AWS",
    "DUMMY_KEY",
    "MISSING",
    "PRIVATE",
    "USAGE",
    "BedrockWire",
    "answer",
    "error",
    "offline_network_guard",
    "ok",
    "raises",
]


class _Raw:
    """What AioAWSResponse reads: an object with an awaitable ``read``."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def read(self, amt: int | None = None) -> bytes:
        return self._body


def _response(status: int, body: dict[str, Any], headers: dict[str, str]) -> Any:
    from aiobotocore.awsrequest import AioAWSResponse  # imported lazily: the base install lacks it

    all_headers = {"content-type": "application/json", "x-amzn-requestid": REQUEST_ID, **headers}
    return AioAWSResponse(
        "https://bedrock-runtime.us-east-1.amazonaws.com/",
        status,
        all_headers,
        _Raw(json.dumps(body).encode()),
    )


def converse_body(
    *,
    content: list[dict[str, Any]] | None = None,
    stop: str | None = "end_turn",
    usage: Any = USAGE,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "output": {
            "message": {
                "role": "assistant",
                "content": [{"text": '{"answer": "42"}'}] if content is None else content,
            }
        },
        "metrics": {"latencyMs": 5},
    }
    if stop is not None:
        body["stopReason"] = stop
    if usage is not MISSING:
        body["usage"] = usage
    return body


def ok(text: str = '{"answer": "42"}', **kwargs: Any) -> Handler:
    return lambda request: _response(200, converse_body(content=[{"text": text}], **kwargs), {})


def answer(**kwargs: Any) -> Handler:
    """A 200 answer with arbitrary fields (``stop``, ``content``, ``usage`` ...)."""
    return lambda request: _response(200, converse_body(**kwargs), {})


def error(code: str, status: int, **headers: str) -> Handler:
    """An AWS error answer: the error type travels in ``x-amzn-errortype``."""
    return lambda request: _response(
        status, {"message": PRIVATE}, {"x-amzn-errortype": code, **headers}
    )


def raises(exception: Exception) -> Handler:
    def handler(request: Any) -> Any:
        raise exception

    return handler


@dataclass
class Sent:
    url: str
    headers: dict[str, str]
    body: dict[str, Any]


@dataclass(eq=False)  # registered as an event handler: it must stay hashable
class BedrockWire:
    """The ``before-send`` hook. ``requests`` has one entry per transport request attempted."""

    handler: Handler
    requests: list[Sent] = field(default_factory=list)
    credentials: dict[str, str] = field(default_factory=lambda: dict(DUMMY_AWS))
    provider_kwargs: dict[str, Any] = field(default_factory=dict)

    async def __call__(self, request: Any, **_: Any) -> Any:
        body = request.body
        self.requests.append(
            Sent(
                url=str(request.url),
                headers={
                    k.lower(): v.decode() if isinstance(v, bytes) else str(v)
                    for k, v in request.headers.items()
                },
                body=json.loads(body) if body else {},
            )
        )
        result = self.handler(request)
        return await result if isinstance(result, Awaitable) else result

    def attach(self, client: Any) -> None:
        client.meta.events.register("before-send.bedrock-runtime.Converse", self)

    def provider(self, api_key: str | None = DUMMY_KEY, **kwargs: Any) -> Any:
        """``api_key`` mirrors the other wires: falsy means "not configured" (no region)."""
        from run_agentic.infrastructure.llm.bedrock_converse import BedrockConverseProvider

        return BedrockConverseProvider(
            "us-east-1" if api_key else None,
            credentials=self.credentials,
            client_hook=self.attach,
            **{**self.provider_kwargs, **kwargs},
        )


@pytest.fixture(name="offline_aws")
def offline_network_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[dict[str, list[Any]]]:
    """No AWS configuration, no instance metadata, and any non-loopback network access is caught."""
    for name in [n for n in os.environ if n.startswith(("AWS_", "BOTO_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-aws-credentials"))
    seen: dict[str, list[Any]] = {"blocked": [], "loopback_connects": []}

    def host_of(address: Any) -> str:
        return str(address[0] if isinstance(address, tuple) else address)

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo

    def guard(host: str) -> None:
        if host not in LOOPBACK:
            seen["blocked"].append(host)
            msg = "offline test: network access is not allowed"
            raise OSError(msg)

    def connect(self: socket.socket, address: Any) -> Any:
        guard(host_of(address))
        seen["loopback_connects"].append(address)
        return original_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        guard(host_of(address))
        seen["loopback_connects"].append(address)
        return original_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        guard(str(host))
        return original_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield seen
    assert seen["blocked"] == [], f"an offline test tried to reach {seen['blocked']}"
