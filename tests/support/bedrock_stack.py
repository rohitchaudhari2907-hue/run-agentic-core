"""An application wired to the real Bedrock adapter over the offline harness."""

from typing import Any

from support.bedrock_wire import BedrockWire
from support.openai_stack import Stack, settings

from run_agentic.core.config import Settings

MODEL = "test.model-v1:0"


def bedrock_settings(**extra: Any) -> Settings:
    return settings(
        llm_providers="bedrock,fake",
        llm_allowed_models="bedrock:*,fake:*",
        llm_bedrock_region="us-east-1",
        **extra,
    )


def bedrock_stack(
    handler: Any,
    config: Settings | None = None,
    *,
    credentials: dict[str, str] | None = None,
    provider_kwargs: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Stack:
    wire = BedrockWire(handler)
    if credentials is not None:
        wire.credentials = credentials
    wire.provider_kwargs = provider_kwargs or {}
    return Stack(
        wire,  # type: ignore[arg-type]
        config or bedrock_settings(),
        provider_name="bedrock",
        model=MODEL,
        **kwargs,
    )
