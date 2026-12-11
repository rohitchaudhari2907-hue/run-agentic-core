"""A mocked HTTP transport for the OpenAI adapter: synthetic Responses API answers, a dummy key.

Nothing here reaches a network. ``Wire`` records every request the real ``openai`` client sends, so
tests can assert exactly how many requests an attempt made and what they contained.
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2 as httpx

DUMMY_KEY = "test-not-a-credential"  # a placeholder: the mock transport answers every request
PRIVATE = "PRIVATE-MODEL-TEXT-81c2"  # must never reach an error, a log line or history
USAGE = {
    "input_tokens": 12,
    "output_tokens": 3,
    "total_tokens": 15,
    "input_tokens_details": {"cached_tokens": 0},
    "output_tokens_details": {"reasoning_tokens": 0},
}
ZERO_USAGE = {**USAGE, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


def response_body(
    *,
    status: str = "completed",
    output: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = USAGE,
    incomplete: dict[str, str] | None = None,
    error: dict[str, str] | None = None,
    model: str = "gpt-test-2026",
) -> dict[str, Any]:
    return {
        "id": "resp_test_1",
        "object": "response",
        "created_at": 1,
        "model": model,
        "status": status,
        "output": output or [],
        "usage": usage,
        "incomplete_details": incomplete,
        "error": error,
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "metadata": {},
        "temperature": 0,
        "top_p": 1,
    }


def message(text: str | None = None, refusal: str | None = None) -> dict[str, Any]:
    part = (
        {"type": "refusal", "refusal": refusal}
        if refusal is not None
        else {"type": "output_text", "text": text, "annotations": []}
    )
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [part],
    }


def ok(text: str = '{"answer": "42"}', **kwargs: Any) -> Handler:
    headers = kwargs.pop("headers", {"x-request-id": "req_hdr"})
    return lambda request: httpx.Response(
        200, headers=headers, json=response_body(output=[message(text)], **kwargs)
    )


def answer(**kwargs: Any) -> Handler:
    """A 200 answer with an arbitrary body (``status``, ``incomplete``, ``output`` ...)."""
    return lambda request: httpx.Response(200, json=response_body(**kwargs))


def http_status(code: int, *, error: dict[str, str] | None = None, **headers: str) -> Handler:
    body = {"error": {"message": PRIVATE, "type": "t", **(error or {})}}
    return lambda request: httpx.Response(code, headers=headers, json=body)


def raises(exception: Exception) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exception

    return handler


@dataclass
class Sent:
    url: str
    headers: dict[str, str]
    body: dict[str, Any]
    timeout: dict[str, float | None]


@dataclass
class Wire:
    """The transport. ``requests`` holds one entry per HTTP request that was actually sent."""

    handler: Handler
    requests: list[Sent] = field(default_factory=list)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            Sent(
                url=str(request.url),
                headers={k.lower(): v for k, v in request.headers.items()},
                body=json.loads(request.content or b"{}"),
                timeout=dict(request.extensions.get("timeout", {})),
            )
        )
        result = self.handler(request)
        return await result if isinstance(result, Awaitable) else result

    def http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))

    def provider(self, api_key: str | None = DUMMY_KEY) -> Any:
        from run_agentic.infrastructure.llm.openai_responses import OpenAiResponsesProvider

        return OpenAiResponsesProvider(api_key, http_client=self.http_client())
