"""M5 must only add to the public API: every v0.4.0 operation and schema stays identical.

``baseline/openapi_v0_4_0.json`` was generated from the released ``v0.4.0`` code (tag
``71d60fd``) before any M5 source change, with ``docs_enabled=True`` and the default settings.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from run_agentic.core.config import Settings
from run_agentic.main import create_app

BASELINE = Path(__file__).parent / "baseline" / "openapi_v0_4_0.json"
M5_PATH_PREFIXES = ("/api/v1/prompts", "/api/v1/tools")


@pytest.fixture(scope="module")
def baseline() -> dict[str, Any]:
    return json.loads(BASELINE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def current() -> dict[str, Any]:
    settings = Settings(_env_file=None, environment="test", log_format="console", docs_enabled=True)
    return create_app(settings).openapi()


def test_baseline_describes_the_released_api(baseline: dict[str, Any]) -> None:
    assert len(baseline["paths"]) == 14
    assert sum(len(item) for item in baseline["paths"].values()) == 17


def test_every_baseline_operation_is_unchanged(
    baseline: dict[str, Any], current: dict[str, Any]
) -> None:
    for path, operations in baseline["paths"].items():
        assert path in current["paths"], f"path removed: {path}"
        for method, operation in operations.items():
            assert method in current["paths"][path], f"operation removed: {method} {path}"
            assert current["paths"][path][method] == operation, f"changed: {method} {path}"


# Existing schemas that may gain exactly these optional response properties (backward compatible).
ADDITIVE_OPTIONAL_PROPERTIES = {
    "AgentConfigRequest": {"tools"},
    "AgentConfigResponse": {"tools"},
    "AgentExecuteResponse": {"prompt", "tool_calls"},
    "ExecutionResponse": {"tool_calls"},
}


def test_every_baseline_schema_is_unchanged(
    baseline: dict[str, Any], current: dict[str, Any]
) -> None:
    for name, schema in baseline["components"]["schemas"].items():
        assert name in current["components"]["schemas"], f"schema removed: {name}"
        actual = current["components"]["schemas"][name]
        if name in ADDITIVE_OPTIONAL_PROPERTIES:
            # M5 Phases 2 and 5: only the named optional (not required) properties may be new.
            added = ADDITIVE_OPTIONAL_PROPERTIES[name]
            assert set(actual["properties"]) - set(schema["properties"]) == added
            assert not added & set(actual.get("required", []))
            actual = {
                **actual,
                "properties": {k: v for k, v in actual["properties"].items() if k not in added},
            }
        assert actual == schema, f"schema changed: {name}"


def test_only_m5_registry_paths_were_added(
    baseline: dict[str, Any], current: dict[str, Any]
) -> None:
    added = set(current["paths"]) - set(baseline["paths"])
    assert added
    assert all(path.startswith(M5_PATH_PREFIXES) for path in added), sorted(added)
    for path in baseline["paths"]:  # no new method on an existing path either
        assert set(current["paths"][path]) == set(baseline["paths"][path])


def test_the_registry_tags_were_added_without_removing_any(
    baseline: dict[str, Any], current: dict[str, Any]
) -> None:
    before = {tag["name"]: tag for tag in baseline["tags"]}
    after = {tag["name"]: tag for tag in current["tags"]}
    assert before.items() <= after.items()
    assert {"Prompt Registry", "Tool Registry"} <= set(after)
