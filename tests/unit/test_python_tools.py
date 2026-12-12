"""The Python tool registry: an explicit allowlist of async functions, frozen before serving."""

import pytest
from support.tools import make_tool_config

from run_agentic.application.python_tools import PythonToolRegistry, build_frozen_tool_registry
from run_agentic.core.config import Settings
from run_agentic.domain.errors import DuplicateRegistrationError, RegistryFrozenError
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.tools import ToolKind, binding_issues
from run_agentic.main import create_app


async def tool(arguments: JsonObject) -> object:
    return {}


def test_a_built_registry_is_frozen() -> None:
    registry = build_frozen_tool_registry({"b-tool": tool, "a-tool": tool})
    assert registry.is_frozen
    assert registry.keys() == ("a-tool", "b-tool")
    assert registry.get("a-tool") is tool
    assert registry.get("missing") is None
    with pytest.raises(RegistryFrozenError):
        registry.register("late", tool)


def test_registration_rejects_bad_keys_blocking_functions_and_duplicates() -> None:
    registry = PythonToolRegistry()
    with pytest.raises(ValueError, match="keys must match"):
        registry.register("os.system", tool)
    with pytest.raises(TypeError, match="async"):
        registry.register("blocking", lambda arguments: {})  # type: ignore[arg-type,return-value]
    registry.register("once", tool)
    with pytest.raises(DuplicateRegistrationError):
        registry.register("once", tool)


def test_create_app_freezes_the_supplied_tools() -> None:
    supplied = {"add-numbers": tool}
    app = create_app(
        Settings(_env_file=None, environment="test", log_format="console"),  # type: ignore[call-arg]
        python_tools=supplied,
    )
    supplied["added-later"] = tool
    registry = app.state.container.python_tools
    assert registry.is_frozen
    assert registry.keys() == ("add-numbers",)


def test_a_python_binding_names_a_key_and_nothing_else() -> None:
    config = make_tool_config()
    assert not binding_issues(ToolKind.PYTHON, config.binding)
    for kind in (ToolKind.REST, ToolKind.MCP):  # a handler key names nothing remote
        assert [(i.loc, i.type) for i in binding_issues(kind, config.binding)] == [
            (("binding",), "invalid")
        ]
