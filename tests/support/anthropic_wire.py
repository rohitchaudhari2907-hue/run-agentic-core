"""A mocked HTTP transport for the Anthropic adapter: synthetic Messages API answers, a dummy key.

Nothing here reaches a network. It reuses the request recorder of the OpenAI wire helper and only
differs in the answer shapes (a Messages API object) and the error envelope.
"""

from typing import Any

import httpx2 as httpx
from support.openai_wire import DUMMY_KEY, PRIVATE, Handler, Sent, Wire, raises

__all__ = [
    "DUMMY_KEY",
    "PRIVATE",
    "AnthropicWire",
    "Handler",
    "Sent",
    "answer",
    "http_status",
    "message_body",
    "ok",
    "raises",
    "text_block",
]

USAGE = {
    "input_tokens": 12,
    "output_tokens": 3,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0,
}
ZERO_USAGE = {"input_tokens": 0, "output_tokens": 0}
MISSING = object()  # "the usage key is absent", as opposed to usage: null


def text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def message_body(
    *,
    content: list[dict[str, Any]] | None = None,
    stop_reason: str | None = "end_turn",
    usage: Any = USAGE,
    model: str = "claude-test-2026",
    stop_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "msg_test_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [text_block('{"answer": "42"}')] if content is None else content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
    }
    if usage is not MISSING:
        body["usage"] = usage
    if stop_details is not None:
        body["stop_details"] = stop_details
    return body


def ok(text: str = '{"answer": "42"}', **kwargs: Any) -> Handler:
    headers = kwargs.pop("headers", {"request-id": "req_hdr"})
    return lambda request: httpx.Response(
        200, headers=headers, json=message_body(content=[text_block(text)], **kwargs)
    )


def answer(**kwargs: Any) -> Handler:
    """A 200 answer with an arbitrary body (``stop_reason``, ``content``, ``usage`` ...)."""
    headers = kwargs.pop("headers", {"request-id": "req_hdr"})
    return lambda request: httpx.Response(200, headers=headers, json=message_body(**kwargs))


def http_status(code: int, *, error_type: str = "api_error", **headers: str) -> Handler:
    body = {"type": "error", "error": {"type": error_type, "message": PRIVATE}}
    return lambda request: httpx.Response(code, headers=headers, json=body)


class AnthropicWire(Wire):
    def provider(self, api_key: str | None = DUMMY_KEY) -> Any:
        from run_agentic.infrastructure.llm.anthropic_messages import AnthropicMessagesProvider

        return AnthropicMessagesProvider(api_key, http_client=self.http_client())
