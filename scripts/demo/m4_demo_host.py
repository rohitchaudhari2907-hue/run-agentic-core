"""Demo host for ``m4_demo.py`` part B: the REAL provider adapters over MOCKED transports.

The normal launcher (``python -m run_agentic serve``) cannot mock a transport: endpoints are fixed
in code on purpose. To show real SDK request paths without any network, this host embeds the same
application (``create_app``) with the real OpenAI, Anthropic and Bedrock adapters whose HTTP layer
is replaced by in-process handlers. Nothing is sent anywhere; the keys are dummies.

Everything else is production code: settings from the environment (backend, database, LLM
policy), the gateway, the use cases, the history. Two demo-only routes exist, outside ``/api/v1``:

    GET  /demo/counters   transport requests per provider and calls made on the fallback provider
    POST /demo/mode       {"provider": "openai", "mode": "ok" | "overloaded" | "timeout"}
"""

import argparse
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "src")]
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")  # no instance-metadata lookups, ever

import httpx2 as httpx  # noqa: E402
import uvicorn  # noqa: E402
from botocore import exceptions as boto  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from pydantic import BaseModel  # noqa: E402
from support import anthropic_wire, bedrock_wire, openai_wire  # noqa: E402
from support.llm import ok as scripted_ok  # noqa: E402

from run_agentic.api.container import llm_policy_from_settings  # noqa: E402
from run_agentic.application.llm_gateway import LlmGateway  # noqa: E402
from run_agentic.core.config import Settings  # noqa: E402
from run_agentic.domain.llm import ModelPrice, ModelRef, PriceTable  # noqa: E402
from run_agentic.infrastructure.llm.fake import FakeLlmProvider  # noqa: E402
from run_agentic.main import create_app  # noqa: E402

MODELS = {"openai": "gpt-test", "anthropic": "claude-test", "bedrock": "test.model-v1:0"}
ANSWER = '{"answer": "42"}'


class ModeRequest(BaseModel):
    provider: str
    mode: str


def build(settings: Settings) -> FastAPI:
    modes = dict.fromkeys(MODELS, "ok")

    def dynamic(provider: str, table: dict[str, Any]) -> Any:
        return lambda request: table[modes[provider]](request)

    wires: dict[str, Any] = {
        "openai": openai_wire.Wire(
            dynamic(
                "openai",
                {
                    "ok": openai_wire.ok(ANSWER),
                    "overloaded": openai_wire.http_status(503),
                    "timeout": openai_wire.raises(httpx.ReadTimeout("no answer")),
                },
            )
        ),
        "anthropic": anthropic_wire.AnthropicWire(
            dynamic(
                "anthropic",
                {
                    "ok": anthropic_wire.ok(ANSWER),
                    "overloaded": anthropic_wire.http_status(529, error_type="overloaded_error"),
                    "timeout": anthropic_wire.raises(httpx.ReadTimeout("no answer")),
                },
            )
        ),
        "bedrock": bedrock_wire.BedrockWire(
            dynamic(
                "bedrock",
                {
                    "ok": bedrock_wire.ok(ANSWER),
                    "overloaded": bedrock_wire.error("ServiceUnavailableException", 503),
                    "timeout": bedrock_wire.raises(boto.ReadTimeoutError(endpoint_url="x")),
                },
            )
        ),
    }
    fallback = FakeLlmProvider(
        provider="fake", script=[scripted_ok('{"answer": "from-fallback"}') for _ in range(100)]
    )
    price = ModelPrice(400_000, 1_600_000)  # 0.40 / 1.60 USD per million tokens
    prices = PriceTable(
        "m4-demo-prices",
        {ModelRef(p, m): price for p, m in MODELS.items()} | {ModelRef("fake", "echo"): price},
    )
    providers = {name: wire.provider() for name, wire in wires.items()} | {"fake": fallback}
    gateway = LlmGateway(providers, llm_policy_from_settings(settings), prices)
    app = create_app(settings, llm_gateway=gateway)

    async def counters() -> dict[str, Any]:
        return {
            "transport_requests": {name: len(wire.requests) for name, wire in wires.items()},
            "fallback_calls": fallback.calls,
        }

    async def set_mode(request: ModeRequest) -> dict[str, str]:
        if request.provider not in modes or request.mode not in {"ok", "overloaded", "timeout"}:
            return {"error": "unknown provider or mode"}
        modes[request.provider] = request.mode
        return {request.provider: request.mode}

    app.add_api_route("/demo/counters", counters, methods=["GET"], include_in_schema=False)
    app.add_api_route("/demo/mode", set_mode, methods=["POST"], include_in_schema=False)
    return app


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    settings = Settings(_env_file=None)  # type: ignore[call-arg] - the environment supplies it
    uvicorn.run(  # the same selector loop as the launcher (psycopg async needs it on Windows)
        build(settings),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
        loop="run_agentic.loops:selector_loop_factory",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
