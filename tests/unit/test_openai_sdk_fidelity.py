"""What the locked OpenAI SDKs expose, checked offline (decision D3 of specification 004).

Skipped unless the optional ``openai`` extra is installed (the base install and the fake-provider
suite never need it). Every request goes through ``httpx2.MockTransport`` with a dummy key: no
credential, no network, no tracing export. The facts asserted here are the ones the Phase 3
adapter relies on; where the **Agents SDK cannot expose something**, a test documents the
limitation, so a future SDK upgrade that changes it is noticed rather than silently assumed.
"""

import importlib.metadata as metadata
import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("agents")
pytest.importorskip("openai")

import httpx2 as httpx
from agents import Agent, ModelSettings, RunConfig, Runner, set_tracing_disabled
from agents.agent_output import AgentOutputSchema
from agents.exceptions import ModelBehaviorError, ModelRefusalError
from agents.models.openai_responses import OpenAIResponsesModel
from agents.tracing import TracingProcessor, set_trace_processors
from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    InternalServerError,
    RateLimitError,
)
from pydantic import BaseModel

DUMMY_KEY = "test-not-a-credential"  # never a real key; the mock transport answers everything
PRIVATE = "PRIVATE-MODEL-TEXT-81c2"
USAGE = {
    "input_tokens": 12,
    "output_tokens": 3,
    "total_tokens": 15,
    "input_tokens_details": {"cached_tokens": 0},
    "output_tokens_details": {"reasoning_tokens": 0},
}
Handler = Callable[[httpx.Request], httpx.Response]


class Answer(BaseModel):
    answer: str


def response_body(
    *,
    status: str = "completed",
    output: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = USAGE,
    incomplete: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "id": "resp_test_1",
        "object": "response",
        "created_at": 1,
        "model": "gpt-test-2026",
        "status": status,
        "output": output or [],
        "usage": usage,
        "incomplete_details": incomplete,
        "error": None,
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


class Wire:
    """A mock transport that counts and keeps the request bodies it saw."""

    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content or b"{}"))
        return self.handler(request)

    def client(self, **kwargs: Any) -> AsyncOpenAI:
        kwargs.setdefault("max_retries", 0)
        return AsyncOpenAI(
            api_key=DUMMY_KEY,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self)),
            **kwargs,
        )


def ok_json(text: str = '{"answer": "42"}', **kwargs: Any) -> Handler:
    return lambda request: httpx.Response(200, json=response_body(output=[message(text)], **kwargs))


def with_status(code: int, **headers: str) -> Handler:
    body = {"error": {"message": PRIVATE, "type": "t", "code": "rate_limit_exceeded"}}
    return lambda request: httpx.Response(code, headers=headers, json=body)


async def run_agent(wire: Wire, *, tracing_disabled: bool = True) -> Any:
    agent = Agent(
        name="probe",
        instructions="Answer.",
        output_type=AgentOutputSchema(Answer, strict_json_schema=True),
        model=OpenAIResponsesModel(model="gpt-test", openai_client=wire.client()),
        model_settings=ModelSettings(max_tokens=50, temperature=0, store=False),
    )
    config = RunConfig(tracing_disabled=tracing_disabled, trace_include_sensitive_data=False)
    return await Runner.run(agent, '{"q": 1}', max_turns=1, run_config=config)


class Recorder(TracingProcessor):
    def __init__(self) -> None:
        self.events: list[str] = []

    def on_trace_start(self, trace: Any) -> None:
        self.events.append("trace_start")

    def on_trace_end(self, trace: Any) -> None:
        self.events.append("trace_end")

    def on_span_start(self, span: Any) -> None:
        self.events.append("span_start")

    def on_span_end(self, span: Any) -> None:
        self.events.append("span_end")

    def shutdown(self) -> None:
        pass

    def force_flush(self) -> None:
        pass


@pytest.fixture
def traces() -> Iterator[Recorder]:
    """A recorder that replaces the exporting processors; afterwards tracing stays disabled."""
    recorder = Recorder()
    set_trace_processors([recorder])
    yield recorder
    set_tracing_disabled(True)
    set_trace_processors([])


def run_usage(error: BaseException) -> Any:
    """Usage of a failed run, the only place the Agents SDK keeps it."""
    run_data = getattr(error, "run_data", None)
    return None if run_data is None else run_data.context_wrapper.usage


# --- the locked version -------------------------------------------------------------------------


def test_the_installed_sdk_versions_are_the_locked_versions() -> None:
    lock = (Path(__file__).resolve().parents[2] / "uv.lock").read_text(encoding="utf-8")
    for package in ("openai-agents", "openai"):
        locked = re.search(rf'name = "{package}"\r?\nversion = "([^"]+)"', lock)
        assert locked is not None
        assert metadata.version(package) == locked.group(1)


# --- Agents SDK: success and usage ---------------------------------------------------------------


async def test_agents_sdk_success_exposes_parsed_output_usage_and_response_id() -> None:
    wire = Wire(ok_json())
    result = await run_agent(wire)
    assert result.final_output == Answer(answer="42")
    (raw,) = result.raw_responses
    assert (raw.usage.input_tokens, raw.usage.output_tokens) == (12, 3)
    assert raw.response_id == "resp_test_1"
    assert len(wire.bodies) == 1


async def test_agents_sdk_cannot_tell_missing_usage_from_zero() -> None:
    """LIMITATION: a response without ``usage`` surfaces as 0 tokens, so the aggregate cannot
    express "unknown". The adapter must read ``response.usage`` from the Responses API itself."""
    result = await run_agent(Wire(ok_json(usage=None)))
    (raw,) = result.raw_responses
    assert (raw.usage.input_tokens, raw.usage.output_tokens) == (0, 0)


async def test_agents_sdk_request_has_the_privacy_and_limit_settings_we_need() -> None:
    wire = Wire(ok_json())
    await run_agent(wire)
    (body,) = wire.bodies
    assert body["store"] is False
    assert body["max_output_tokens"] == 50
    assert body["temperature"] == 0
    assert body["instructions"] == "Answer."  # kept apart from the user content
    assert body["input"] == [{"content": '{"q": 1}', "role": "user"}]
    assert body["text"]["format"]["type"] == "json_schema"
    assert body["text"]["format"]["strict"] is True


# --- Agents SDK: answers that are not results ----------------------------------------------------


async def test_agents_sdk_refusal_is_typed_and_usage_survives_only_in_run_data() -> None:
    handler = lambda request: httpx.Response(  # noqa: E731
        200, json=response_body(output=[message(refusal=PRIVATE)])
    )
    with pytest.raises(ModelRefusalError) as info:
        await run_agent(Wire(handler))
    usage = run_usage(info.value)
    assert (usage.input_tokens, usage.output_tokens) == (12, 3)
    assert info.value.run_data.raw_responses == []  # LIMITATION: no response id or model
    assert PRIVATE in str(info.value)  # the refusal text is in the message: never log it


@pytest.mark.parametrize("reason", ["max_output_tokens", "content_filter"])
async def test_agents_sdk_incomplete_is_only_distinguishable_from_the_message_text(
    reason: str,
) -> None:
    """LIMITATION: truncation and a content filter are both ``ModelBehaviorError``; the reason
    exists only inside the message text. Parsing exception text is brittle, which is the main
    argument for reading ``status`` and ``incomplete_details`` from the Responses API directly."""
    handler = lambda request: httpx.Response(  # noqa: E731
        200,
        json=response_body(
            status="incomplete",
            output=[message('{"answer": "par')],
            incomplete={"reason": reason},
        ),
    )
    with pytest.raises(ModelBehaviorError) as info:
        await run_agent(Wire(handler))
    assert reason in str(info.value)
    usage = run_usage(info.value)
    assert (usage.input_tokens, usage.output_tokens) == (12, 3)
    assert info.value.run_data.raw_responses == []


@pytest.mark.parametrize("text", ["not json", '{"other": 1}'])
async def test_agents_sdk_invalid_output_is_a_behaviour_error_without_usage(text: str) -> None:
    """LIMITATION: unparseable and schema-mismatching text raise the same error, and the failed
    run keeps no usage even though the tokens were spent."""
    with pytest.raises(ModelBehaviorError) as info:
        await run_agent(Wire(ok_json(text)))
    assert run_usage(info.value) is None


# --- Agents SDK: transport errors and retries ----------------------------------------------------


@pytest.mark.parametrize(
    ("handler", "error"),
    [
        (with_status(401), AuthenticationError),
        (with_status(429, **{"retry-after": "7"}), RateLimitError),
        (with_status(503), InternalServerError),
    ],
)
async def test_one_run_is_one_request_with_sdk_retries_disabled(
    handler: Handler, error: type[Exception]
) -> None:
    wire = Wire(handler)
    with pytest.raises(error):
        await run_agent(wire)
    assert len(wire.bodies) == 1  # no hidden retry: the gateway alone owns retries


async def test_connection_and_read_timeout_failures_are_distinct_exception_types() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    def stall(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    for handler, error in ((refuse, APIConnectionError), (stall, APITimeoutError)):
        wire = Wire(handler)
        with pytest.raises(error):
            await run_agent(wire)
        assert len(wire.bodies) == 1


async def test_http_errors_expose_status_request_id_and_retry_after_but_embed_the_body() -> None:
    wire = Wire(with_status(429, **{"retry-after": "7", "x-request-id": "req_abc"}))
    with pytest.raises(RateLimitError) as info:
        await run_agent(wire)
    error = info.value
    assert error.status_code == 429
    assert error.request_id == "req_abc"
    assert error.response.headers["retry-after"] == "7"
    assert error.code == "rate_limit_exceeded"
    assert PRIVATE in str(error)  # the provider body is in the message: the adapter drops it


async def test_quota_exhaustion_is_a_429_with_its_own_error_code() -> None:
    body = {"error": {"message": "q", "type": "insufficient_quota", "code": "insufficient_quota"}}
    wire = Wire(lambda request: httpx.Response(429, json=body))
    with pytest.raises(RateLimitError) as info:
        await run_agent(wire)
    assert info.value.code == "insufficient_quota"  # distinguishes quota from a rate limit


async def test_without_max_retries_zero_the_sdk_would_resend_after_a_server_error() -> None:
    """Control: this is why every adapter client is created with ``max_retries=0``."""
    wire = Wire(with_status(503))
    client = wire.client(max_retries=1)
    with pytest.raises(InternalServerError):
        await client.responses.create(model="gpt-test", input="x")
    assert len(wire.bodies) == 2


# --- tracing -------------------------------------------------------------------------------------


async def test_tracing_emits_nothing_when_disabled_and_the_check_can_detect_leakage(
    traces: Recorder,
) -> None:
    set_tracing_disabled(False)
    await run_agent(Wire(ok_json()), tracing_disabled=False)
    assert traces.events, "control failed: this recorder would not notice an export"
    traces.events.clear()

    set_tracing_disabled(True)
    await run_agent(Wire(ok_json()), tracing_disabled=True)
    assert traces.events == []  # globally disabled

    set_tracing_disabled(False)
    await run_agent(Wire(ok_json()), tracing_disabled=True)
    assert traces.events == []  # disabled for the run alone, even if the global switch is on


# --- direct Responses API: the facts the adapter will read ---------------------------------------


async def test_responses_api_keeps_missing_usage_distinct_from_zero() -> None:
    client = Wire(ok_json(usage=None)).client()
    missing = await client.responses.create(model="gpt-test", input="x")
    assert missing.usage is None  # unknown stays unknown
    zero = (
        await Wire(
            ok_json(usage={**USAGE, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        )
        .client()
        .responses.create(model="gpt-test", input="x")
    )
    assert zero.usage is not None
    assert (zero.usage.input_tokens, zero.usage.output_tokens) == (0, 0)


async def test_responses_api_exposes_refusal_incomplete_reason_ids_and_usage() -> None:
    refused = (
        await Wire(
            lambda request: httpx.Response(
                200, json=response_body(output=[message(refusal=PRIVATE)])
            )
        )
        .client()
        .responses.create(model="gpt-test", input="x")
    )
    (item,) = refused.output
    assert item.content[0].type == "refusal"
    assert (refused.usage.input_tokens, refused.usage.output_tokens) == (12, 3)

    truncated = (
        await Wire(
            lambda request: httpx.Response(
                200,
                json=response_body(
                    status="incomplete",
                    output=[message('{"answer": "par')],
                    incomplete={"reason": "max_output_tokens"},
                ),
            )
        )
        .client()
        .responses.create(model="gpt-test", input="x")
    )
    assert truncated.status == "incomplete"
    assert truncated.incomplete_details.reason == "max_output_tokens"
    assert truncated.usage.output_tokens == 3

    done = await Wire(ok_json()).client().responses.create(model="gpt-test", input="x")
    assert (done.id, done.model, done.status) == ("resp_test_1", "gpt-test-2026", "completed")
    assert done.output_text == '{"answer": "42"}'
