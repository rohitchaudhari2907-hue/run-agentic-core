"""Contract and allowlist registry for trusted custom Python agent handlers.

Handlers are ordinary async callables registered **in code at application startup**. There is no
API to register them, and no module path or import string supplied by a user is ever resolved:
an agent configuration can only *name* a key that already exists in the frozen registry.
"""

import inspect
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Protocol
from uuid import UUID

from run_agentic.domain.agents import AgentCaller, ExecutionContext
from run_agentic.domain.errors import (
    DuplicateRegistrationError,
    HandlerNotRegisteredError,
    RegistryFrozenError,
)
from run_agentic.domain.json_types import JsonObject, freeze_json_object
from run_agentic.domain.tools import ToolCaller

HANDLER_KEY_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")


@dataclass(frozen=True, slots=True)
class HandlerRequest:
    """Everything a handler receives. All members are immutable."""

    input: JsonObject
    context: ExecutionContext
    agent_id: UUID
    agent_key: str
    version: int
    tools: ToolCaller | None = None
    """Calls the tools this agent version pins, during this execution only. Results are
    untrusted data."""
    agents: AgentCaller | None = None
    """``supervisor`` agents only: delegates to the pinned agents, during this execution only.
    Their outputs are untrusted data."""


@dataclass(frozen=True, slots=True)
class HandlerResult:
    """Structured JSON output of a handler (deeply frozen on construction)."""

    output: JsonObject

    def __post_init__(self) -> None:
        object.__setattr__(self, "output", freeze_json_object(self.output))


class PythonAgentHandler(Protocol):
    """Typed asynchronous handler contract.

    Handlers must be stateless and safe for concurrent use, must not mutate shared state without
    their own synchronisation, and must let ``asyncio.CancelledError`` propagate. They are trusted
    code and run in-process: they cannot be force-interrupted by the execution timeout.
    """

    async def __call__(self, request: HandlerRequest) -> HandlerResult: ...


def _is_async_callable(handler: object) -> bool:
    return inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(
        getattr(handler, "__call__", None)  # noqa: B004 - detecting async callable objects
    )


class PythonHandlerRegistry:
    """Explicit allowlist of handlers. Call :meth:`freeze` once startup registration is done."""

    def __init__(self, handlers: Mapping[str, PythonAgentHandler] | None = None) -> None:
        self._handlers: dict[str, PythonAgentHandler] = {}
        self._frozen = False
        for key, handler in (handlers or {}).items():
            self.register(key, handler)

    def register(self, key: str, handler: PythonAgentHandler) -> None:
        if self._frozen:
            raise RegistryFrozenError
        if not HANDLER_KEY_PATTERN.fullmatch(key):
            msg = "Handler keys must match ^[a-z][a-z0-9_-]{1,63}$."
            raise ValueError(msg)
        if not _is_async_callable(handler):
            msg = "Handlers must be async callables."
            raise TypeError(msg)
        if key in self._handlers:
            raise DuplicateRegistrationError
        self._handlers[key] = handler

    def freeze(self) -> None:
        self._frozen = True
        self._handlers = MappingProxyType(dict(self._handlers))  # type: ignore[assignment]

    @property
    def is_frozen(self) -> bool:
        return self._frozen

    def get(self, key: str) -> PythonAgentHandler:
        try:
            return self._handlers[key]
        except KeyError:
            raise HandlerNotRegisteredError from None

    def keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))

    def __contains__(self, key: object) -> bool:
        return key in self._handlers


def build_frozen_registry(
    handlers: Iterable[tuple[str, PythonAgentHandler]],
) -> PythonHandlerRegistry:
    registry = PythonHandlerRegistry()
    for key, handler in handlers:
        registry.register(key, handler)
    registry.freeze()
    return registry
