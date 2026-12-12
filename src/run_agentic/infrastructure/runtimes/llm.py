"""Runtime provider for LLM-backed agents (``llm``).

Plugs the :class:`~run_agentic.application.llm_gateway.LlmGateway` into the M2
``AgentFactory``: ``AgentRuntime``, ``ExecuteAgentUseCase`` and the execution engine are unchanged
(ADR-0016). The provider and model are part of the immutable ``runtime_config``; the operator
policy can only refuse a route, never redirect it.
"""

import dataclasses

from run_agentic.application.llm_config import (
    RUNTIME_CONFIG_SCHEMA,
    LlmAgentConfig,
    parse_llm_config,
)
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.application.ports import AgentRuntime, RuntimeDescriptor
from run_agentic.application.prompt_pins import PromptPinService
from run_agentic.domain.agent_registry import Agent, AgentConfig, AgentVersion
from run_agentic.domain.agents import (
    AgentDefinition,
    AgentInput,
    AgentResult,
    ExecutionContext,
    TokenUsage,
)
from run_agentic.domain.errors import (
    InvalidAgentConfigurationError,
    PromptRegistryUnavailableError,
)
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.llm import AttemptLog


class LlmAgentRuntime:
    """Runs one published ``llm`` agent version. Holds no per-execution state."""

    def __init__(
        self,
        gateway: LlmGateway,
        config: LlmAgentConfig,
        output_schema: JsonObject,
        pins: PromptPinService | None = None,
    ):
        self._gateway = gateway
        self._config = config
        self._output_schema = output_schema
        self._pins = pins

    async def execute(
        self, definition: AgentDefinition, agent_input: AgentInput, context: ExecutionContext
    ) -> AgentResult:
        if agent_input.data is None:
            msg = "LLM agents require structured input."
            raise TypeError(msg)
        log = context.attempts if context.attempts is not None else AttemptLog()
        config = self._config
        if config.prompt is not None:
            if self._pins is None:
                raise PromptRegistryUnavailableError
            # Resolved from the pin, never "latest". Input reaches the user role only. Rendering
            # happens before the gateway, whose budget estimate and request see both texts.
            rendered = await self._pins.render_pinned(config.prompt, agent_input.data)
            config = dataclasses.replace(
                config, instructions=rendered.system, user_text=rendered.user_text
            )
        result = await self._gateway.generate(
            config, self._output_schema, agent_input.data, context, log
        )
        # ``usage`` keeps its M1 meaning for legacy callers; the authoritative usage (which may
        # be unknown) is the execution's AttemptLog summary.
        summary = log.summary()
        usage = summary.usage if summary is not None else None
        tokens = (
            TokenUsage(usage.input_tokens or 0, usage.output_tokens or 0)
            if usage is not None and usage.known
            else TokenUsage()
        )
        return AgentResult(data=result.data, usage=tokens)


class LlmRuntimeProvider:
    runtime_type = "llm"

    def __init__(self, gateway: LlmGateway, pins: PromptPinService | None = None) -> None:
        self._gateway = gateway
        self._pins = pins

    def describe(self) -> RuntimeDescriptor:
        providers = self._gateway.configured_providers()
        return RuntimeDescriptor(
            runtime_type=self.runtime_type,
            description=(
                "Single-turn LLM agent: instructions plus structured JSON input, answered as JSON "
                "that RUN validates against the output schema. Credentials are server-side only."
            ),
            runtime_config_schema=RUNTIME_CONFIG_SCHEMA,
            details={
                "enabled_providers": [
                    {"provider": name, "configured": configured}
                    for name, configured in providers.items()
                ],
                "fallback_enabled": self._gateway.policy.fallback_enabled,
                "max_output_tokens": self._gateway.policy.max_output_tokens,
                "max_attempts": self._gateway.policy.max_attempts,
                "price_table": self._gateway.price_table_id,
            },
        )

    def _parse(self, runtime_config: JsonObject) -> LlmAgentConfig:
        return parse_llm_config(runtime_config, self._gateway.policy)

    def validate_config(self, runtime_config: JsonObject) -> None:
        """Draft-save checks: shape, bounds, known provider, caps, no credentials."""
        self._parse(runtime_config)

    def validate_for_publish(self, config: AgentConfig) -> None:
        """Publish checks: route enabled and allowed, output schema enforceable, prices."""
        parsed = self._parse(config.runtime_config)
        issues = self._gateway.publish_issues(parsed, config.output_schema)
        if issues:
            raise InvalidAgentConfigurationError(details=issues)

    async def avalidate_for_publish(self, config: AgentConfig) -> None:
        """Publish checks that need the prompt registry (exact pin exists, eligible, renders)."""
        parsed = self._parse(config.runtime_config)
        if parsed.prompt is None:
            return
        if self._pins is None:
            raise PromptRegistryUnavailableError
        issues = await self._pins.new_pin_issues(parsed.prompt, config.input_schema)
        if issues:
            raise InvalidAgentConfigurationError(details=issues)

    def create_runtime(self, agent: Agent, version: AgentVersion) -> AgentRuntime:
        # Only published versions execute, and publication validated this configuration.
        config = self._parse(version.config.runtime_config)
        return LlmAgentRuntime(self._gateway, config, version.config.output_schema, self._pins)
