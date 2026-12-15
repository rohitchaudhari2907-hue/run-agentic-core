"""Releases only add to the public API.

``baseline/openapi_v0_4_0.json`` and ``openapi_v0_5_0.json`` were generated from the released
``v0.4.0`` (``71d60fd``) and ``v0.5.0`` (``034bc04``) code, with ``docs_enabled=True`` and the
default settings. The only changes to existing items are the ones listed here: optional
properties, one optional query parameter, and two descriptions that M6 made untrue.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from run_agentic.core.config import Settings
from run_agentic.main import create_app

BASELINE = Path(__file__).parent / "baseline" / "openapi_v0_4_0.json"
BASELINE_V050 = BASELINE.with_name("openapi_v0_5_0.json")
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


# Existing operations that may gain exactly these optional query parameters.
ADDITIVE_QUERY_PARAMETERS = {("/api/v1/executions", "get"): {"parent_execution_id"}}


EXECUTE = ("/api/v1/agents/{agent_id}/execute", "post")
RESUME_PATH = "/api/v1/executions/{execution_id}/resume"  # M6 Phase 6: a new operation


def _without_phase6_execute_changes(operation: Any) -> Any:
    """Execute may gain exactly one optional `Idempotency-Key` header, and its 200 body may be
    the original response or (for a repeated key) a `DuplicateExecutionResponse`."""
    operation = json.loads(json.dumps(operation))
    header = [p for p in operation["parameters"] if p["name"] == "Idempotency-Key"]
    assert len(header) == 1
    assert header[0]["in"] == "header"
    assert not header[0]["required"]
    operation["parameters"].remove(header[0])
    content = operation["responses"]["200"]["content"]["application/json"]
    refs = [item["$ref"].rsplit("/", 1)[-1] for item in content["schema"]["anyOf"]]
    assert refs == ["AgentExecuteResponse", "DuplicateExecutionResponse"]
    content["schema"] = {"$ref": "#/components/schemas/AgentExecuteResponse"}
    return operation


def _without_added_parameters(path: str, method: str, operation: Any) -> Any:
    if (path, method) == EXECUTE:
        return _without_phase6_execute_changes(operation)
    added = ADDITIVE_QUERY_PARAMETERS.get((path, method))
    if added is None:
        return operation
    new = [p for p in operation["parameters"] if p["name"] in added]
    assert {p["name"] for p in new} == added
    assert all(p["in"] == "query" and not p["required"] for p in new)
    return {**operation, "parameters": [p for p in operation["parameters"] if p not in new]}


def test_every_baseline_operation_is_unchanged(
    baseline: dict[str, Any], current: dict[str, Any]
) -> None:
    for path, operations in baseline["paths"].items():
        assert path in current["paths"], f"path removed: {path}"
        for method, operation in operations.items():
            assert method in current["paths"][path], f"operation removed: {method} {path}"
            now = _without_added_parameters(path, method, current["paths"][path][method])
            assert now == operation, f"changed: {method} {path}"


# Existing schemas that may gain exactly these optional response properties (backward compatible).
ADDITIVE_OPTIONAL_PROPERTIES = {
    "AgentConfigRequest": {"tools", "delegates"},
    "AgentConfigResponse": {"tools", "delegates"},
    "AgentExecuteResponse": {"prompt", "tool_calls", "delegations", "run"},
    "ExecutionResponse": {"tool_calls", "parent", "delegations", "run"},
}


def _without_m6_descriptions(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Drop the two descriptions M6 reworded, so everything else is compared exactly."""
    schema = json.loads(json.dumps(schema))
    if name == "AgentRole":
        del schema["description"]
    if name == "RegisterAgentRequest":
        del schema["properties"]["role"]["description"]
    return schema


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
        assert _without_m6_descriptions(name, actual) == _without_m6_descriptions(name, schema), (
            f"schema changed: {name}"
        )


def test_only_m5_registry_paths_were_added(
    baseline: dict[str, Any], current: dict[str, Any]
) -> None:
    added = set(current["paths"]) - set(baseline["paths"]) - {RESUME_PATH}
    assert added
    assert all(path.startswith(M5_PATH_PREFIXES) for path in added), sorted(added)
    for path in baseline["paths"]:  # no new method on an existing path either
        assert set(current["paths"][path]) == set(baseline["paths"][path])


def test_m6_changes_to_v0_5_0_are_exactly_these(current: dict[str, Any]) -> None:
    released = json.loads(BASELINE_V050.read_text(encoding="utf-8"))
    now = json.loads(json.dumps(current))
    assert set(now["paths"][RESUME_PATH]) == {"post"}  # the one new operation (Phase 6)
    del now["paths"][RESUME_PATH]
    for path, operations in now["paths"].items():  # no other new or removed operation
        for method in operations:
            operations[method] = _without_added_parameters(path, method, operations[method])
    assert now["paths"] == released["paths"]
    assert now["tags"] == released["tags"]
    before, after = released["components"]["schemas"], now["components"]["schemas"]
    assert set(after) - set(before) == {
        "DelegatePinModel",
        "DelegationMode",
        "DelegationOutcome",
        "DelegationResponse",
        "DuplicateExecutionResponse",
        "ParentResponse",
        "RunInfo",
        "RunState",
    }
    assert set(before) - set(after) == set()
    changed = {name for name in before if after[name] != before[name]}
    optional = {
        "AgentConfigRequest": {"delegates"},
        "AgentConfigResponse": {"delegates"},
        "AgentExecuteResponse": {"delegations", "run"},
        "ExecutionResponse": {"parent", "delegations", "run"},
    }
    assert changed == {*optional, "AgentRole", "RegisterAgentRequest"}
    for name, expected in optional.items():
        added = set(after[name]["properties"]) - set(before[name]["properties"])
        assert added == expected
        assert not expected & set(after[name].get("required", []))
        for field in expected:
            del after[name]["properties"][field]
        assert after[name] == before[name]
    for name in ("AgentRole", "RegisterAgentRequest"):
        assert _without_m6_descriptions(name, after[name]) == _without_m6_descriptions(
            name, before[name]
        )


def test_the_registry_tags_were_added_without_removing_any(
    baseline: dict[str, Any], current: dict[str, Any]
) -> None:
    before = {tag["name"]: tag for tag in baseline["tags"]}
    after = {tag["name"]: tag for tag in current["tags"]}
    assert before.items() <= after.items()
    assert {"Prompt Registry", "Tool Registry"} <= set(after)
