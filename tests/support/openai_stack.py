"""An application wired to the real OpenAI adapter over a mocked transport (offline).

``wire.requests`` counts the HTTP requests that actually left the adapter; the fallback provider is
a scripted fake whose ``calls`` counter proves whether a second route was ever contacted.
"""

from typing import Any

from fastapi.testclient import TestClient
from support.llm import ok as fallback_answer
from support.openai_wire import Wire

from run_agentic.api.container import llm_policy_from_settings
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.core.config import Settings
from run_agentic.domain.llm import ModelPrice, ModelRef, PriceTable
from run_agentic.infrastructure.llm.fake import FakeLlmProvider, FakeStep

OPENAI = ModelRef("openai", "gpt-test")
FALLBACK = ModelRef("fake", "echo")


def prices_for(primary: ModelRef) -> PriceTable:
    """0.40 / 1.60 USD per million tokens for the primary route and the fallback route."""
    return PriceTable(
        f"{primary.provider}-prices",
        {primary: ModelPrice(400_000, 1_600_000), FALLBACK: ModelPrice(400_000, 1_600_000)},
    )


PRICES = prices_for(OPENAI)
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}
INPUT_SCHEMA = {
    "type": "object",
    "properties": {"question": {"type": "string"}},
    "required": ["question"],
    "additionalProperties": False,
}
BASE = "/api/v1"


def settings(**extra: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "log_format": "console",
        "llm_providers": "openai,fake",
        "llm_allowed_models": "openai:*,fake:*",
        "llm_fallback_enabled": True,
        "llm_min_attempt_seconds": 0.1,
        "llm_validation_reserve_seconds": 0.1,
        "llm_retry_base_delay_seconds": 0,
        "llm_retry_max_delay_seconds": 0,
        "execution_timeout_seconds": 5,
    }
    values.update(extra)
    return Settings(_env_file=None, **values)


class Stack:
    """Settings, gateway (real adapter + counting fallback) and the registered-agent helpers."""

    def __init__(
        self,
        wire: Wire,
        config: Settings,
        *,
        api_key: str | None = "test-not-a-credential",
        fallback_script: list[FakeStep] | None = None,
        provider_name: str = "openai",
        model: str = "gpt-test",
    ) -> None:
        self.wire = wire
        self.settings = config
        self.provider_name = provider_name
        self.model = model
        self.provider = wire.provider(api_key)
        self.fallback = FakeLlmProvider(
            provider="fake", script=fallback_script or [fallback_answer()]
        )
        self.gateway = LlmGateway(
            {provider_name: self.provider, "fake": self.fallback},
            llm_policy_from_settings(config),
            prices_for(ModelRef(provider_name, model)),
        )

    def register(
        self,
        client: TestClient,
        key: str = "openai-agent",
        *,
        fallback: bool = True,
        version_timeout: float | None = None,
        structured_output: str = "strict",
        output_schema: dict[str, Any] | None = None,
        publish: bool = True,
        generation: dict[str, Any] | None = None,
    ) -> str:
        runtime_config: dict[str, Any] = {
            "llm_config_version": 1,
            "model": {"provider": self.provider_name, "name": self.model},
            "instructions": "Answer the question.",
            "structured_output": structured_output,
            "generation": {"max_output_tokens": 100, **(generation or {})},
            "limits": {"max_attempts": 2},
        }
        if fallback:
            runtime_config["fallbacks"] = [{"provider": "fake", "name": "echo"}]
        created = client.post(
            f"{BASE}/agents",
            json={
                "key": key,
                "runtime_type": "llm",
                "config": {
                    "display_name": key,
                    "description": "offline OpenAI adapter",
                    "input_schema": INPUT_SCHEMA,
                    "output_schema": output_schema or OUTPUT_SCHEMA,
                    "runtime_config": runtime_config,
                    "execution": {}
                    if version_timeout is None
                    else {"timeout_seconds": version_timeout},
                },
            },
        )
        assert created.status_code == 201, created.text
        agent_id = str(created.json()["agent"]["id"])
        if publish:
            published = client.post(
                f"{BASE}/agents/{agent_id}/versions/1/publish",
                json={"expected_revision": created.json()["version"]["revision"]},
            )
            assert published.status_code == 200, published.text
        return agent_id

    @staticmethod
    def run(client: TestClient, agent_id: str, question: str = "six times seven?") -> Any:
        return client.post(
            f"{BASE}/agents/{agent_id}/execute", json={"input": {"question": question}}
        )

    @staticmethod
    def latest(client: TestClient) -> dict[str, Any]:
        """The newest execution record as the history API returns it (with attempts)."""
        listing = client.get(f"{BASE}/executions?limit=1").json()["items"]
        record = client.get(f"{BASE}/executions/{listing[0]['execution_id']}")
        assert record.status_code == 200
        return dict(record.json())
