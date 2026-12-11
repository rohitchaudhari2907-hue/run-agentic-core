"""An application wired to the real Anthropic adapter over a mocked transport (offline)."""

from typing import Any

from support.anthropic_wire import AnthropicWire
from support.openai_stack import Stack, settings

from run_agentic.core.config import Settings

MODEL = "claude-test"


def anthropic_settings(**extra: Any) -> Settings:
    return settings(
        llm_providers="anthropic,fake", llm_allowed_models="anthropic:*,fake:*", **extra
    )


def anthropic_stack(handler: Any, config: Settings | None = None, **kwargs: Any) -> Stack:
    return Stack(
        AnthropicWire(handler),
        config or anthropic_settings(),
        provider_name="anthropic",
        model=MODEL,
        **kwargs,
    )
