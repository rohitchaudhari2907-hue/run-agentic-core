"""Resolves runtimes from validated agent configuration.

The factory is a thin, immutable registry of :class:`RuntimeProvider` objects keyed by runtime
type. New runtime types (for example LLM runtimes in M4) are added by registering another
provider at the composition root; the execution engine never needs to know about them.
"""

from collections.abc import Iterable, Mapping
from types import MappingProxyType

from run_agentic.application.ports import (
    AgentRuntime,
    AsyncPublishValidatingRuntimeProvider,
    PublishValidatingRuntimeProvider,
    RuntimeDescriptor,
    RuntimeProvider,
)
from run_agentic.domain.agent_registry import Agent, AgentConfig, AgentVersion
from run_agentic.domain.errors import (
    DuplicateRegistrationError,
    ErrorIssue,
    UnsupportedRuntimeError,
)
from run_agentic.domain.json_types import JsonObject


class AgentFactory:
    def __init__(self, providers: Iterable[RuntimeProvider]) -> None:
        registered: dict[str, RuntimeProvider] = {}
        for provider in providers:
            if provider.runtime_type in registered:
                raise DuplicateRegistrationError
            registered[provider.runtime_type] = provider
        self._providers: Mapping[str, RuntimeProvider] = MappingProxyType(registered)

    def supported_runtime_types(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    def describe(self) -> tuple[RuntimeDescriptor, ...]:
        return tuple(self._providers[t].describe() for t in self.supported_runtime_types())

    def _provider(self, runtime_type: str) -> RuntimeProvider:
        provider = self._providers.get(runtime_type)
        if provider is None:
            supported = ", ".join(self.supported_runtime_types()) or "none"
            raise UnsupportedRuntimeError(
                f"Unsupported runtime type. Supported runtime types: {supported}.",
                details=[ErrorIssue(("runtime_type",), "Unsupported runtime type.", "unsupported")],
            )
        return provider

    def supports_tools(self, runtime_type: str) -> bool:
        """Whether agents of this type can call tools (only trusted handlers can, until M6)."""
        return getattr(self._provider(runtime_type), "supports_tools", False) is True

    def validate_runtime_config(self, runtime_type: str, runtime_config: JsonObject) -> None:
        """Raise a standardized error if the type is unsupported or its config is invalid."""
        self._provider(runtime_type).validate_config(runtime_config)

    def validate_for_publish(self, runtime_type: str, config: AgentConfig) -> None:
        """Run the provider's optional publish-only checks, if it has any."""
        provider = self._provider(runtime_type)
        if isinstance(provider, PublishValidatingRuntimeProvider):
            provider.validate_for_publish(config)

    async def avalidate_for_publish(self, runtime_type: str, config: AgentConfig) -> None:
        """Run the provider's optional publish-time checks that need I/O, if it has any."""
        provider = self._provider(runtime_type)
        if isinstance(provider, AsyncPublishValidatingRuntimeProvider):
            await provider.avalidate_for_publish(config)

    def create_runtime(self, agent: Agent, version: AgentVersion) -> AgentRuntime:
        """Create a stateless runtime bound to the given immutable version snapshot."""
        return self._provider(agent.runtime_type).create_runtime(agent, version)
