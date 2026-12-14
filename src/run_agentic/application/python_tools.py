"""Trusted Python tools: host-supplied async functions, registered in code and frozen at startup.

As for Python agent handlers (ADR-0010) there is no API to register a tool function and no module
path or import string is ever resolved: a tool version can only *name* a key that already exists.

**Handler contract.** A tool is ``async def tool(arguments) -> JSON value``. ``arguments`` is a
read-only mapping already validated against the pinned version's input schema. Tools are trusted
in-process code: they must be safe for concurrent use, must not block the event loop (a blocking
call cannot be interrupted by any timeout) and must let ``asyncio.CancelledError`` propagate.
"""

import inspect
from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType

from run_agentic.domain.errors import DuplicateRegistrationError, RegistryFrozenError
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.tools import PYTHON_TOOL_KEY_PATTERN

type PythonTool = Callable[[JsonObject], Awaitable[object]]


class PythonToolRegistry:
    """Explicit allowlist of tool functions. Call :meth:`freeze` after startup registration."""

    def __init__(self) -> None:
        self._tools: Mapping[str, PythonTool] = {}
        self._frozen = False

    def register(self, key: str, tool: PythonTool) -> None:
        if self._frozen:
            raise RegistryFrozenError
        if not PYTHON_TOOL_KEY_PATTERN.fullmatch(key):
            msg = "Python tool keys must match ^[a-z][a-z0-9_-]{1,63}$."
            raise ValueError(msg)
        if not (
            inspect.iscoroutinefunction(tool)
            or inspect.iscoroutinefunction(getattr(tool, "__call__", None))  # noqa: B004
        ):
            msg = "Python tools must be async callables."
            raise TypeError(msg)
        if key in self._tools:
            raise DuplicateRegistrationError
        self._tools = {**self._tools, key: tool}

    def freeze(self) -> None:
        self._frozen = True
        self._tools = MappingProxyType(dict(self._tools))

    @property
    def is_frozen(self) -> bool:
        return self._frozen

    def get(self, key: str) -> PythonTool | None:
        return self._tools.get(key)

    def keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))


def build_frozen_tool_registry(tools: Mapping[str, PythonTool] | None = None) -> PythonToolRegistry:
    registry = PythonToolRegistry()
    for key, tool in (tools or {}).items():
        registry.register(key, tool)
    registry.freeze()
    return registry
