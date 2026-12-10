import socket
import time
from typing import Any

import pytest

from run_agentic.application.limits import SchemaLimits
from run_agentic.domain.errors import InvalidAgentConfigurationError
from run_agentic.domain.json_types import freeze_json, freeze_json_object
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter

SECRET = "TOP-SECRET-SENTINEL-123"
validator = JsonSchemaValidatorAdapter()


def compile_(schema: dict[str, Any], adapter: JsonSchemaValidatorAdapter = validator):
    return adapter.compile_schema(freeze_json_object(schema))


def obj(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties}


def rejected(schema: dict[str, Any], adapter: JsonSchemaValidatorAdapter = validator):
    with pytest.raises(InvalidAgentConfigurationError) as info:
        compile_(schema, adapter)
    return info.value


# --- accepted schemas and validation ---------------------------------------------------------


def test_valid_schema_validates_instances() -> None:
    compiled = compile_(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "title": "T",
            "description": "D",
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 5},
                "n": {"type": ["integer", "null"], "minimum": 0, "maximum": 10, "multipleOf": 1},
                "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
                "pair": {"type": "array", "prefixItems": [{"type": "string"}, {"type": "number"}]},
                "mode": {"enum": ["a", "b"]},
                "flag": {"const": True},
                "either": {"anyOf": [{"type": "string"}, {"type": "number"}]},
            },
            "required": ["name"],
            "additionalProperties": False,
        }
    )
    assert compiled.validate(freeze_json({"name": "ok", "n": 3, "tags": ["x"]})) == ()
    issues = compiled.validate(freeze_json({"n": "x", "extra": 1, "tags": [1, 2, 3]}))
    kinds = {(i.loc, i.type) for i in issues}
    assert (("name",), "required") in kinds
    assert (("n",), "type") in kinds
    assert ((), "additionalProperties") in kinds
    assert (("tags",), "maxItems") in kinds
    assert (("tags", 0), "type") in kinds


def test_keywords_are_distinguished_from_data() -> None:
    compiled = compile_(
        {
            "type": "object",
            "properties": {
                "$ref": {"type": "string"},
                "pattern": {"type": "string"},
                "format": {"enum": [{"$ref": "http://evil.example/x"}, "pattern"]},
                "uniqueItems": {"const": {"$defs": 1}, "default": {"$id": "x"}},
            },
            "required": ["$ref", "pattern"],
            "examples": [{"$ref": "#/nope", "pattern": "(a+)+$"}],
            "default": {"$dynamicRef": "#x"},
        }
    )
    assert compiled.validate(freeze_json({"$ref": "a", "pattern": "b"})) == ()


def test_boolean_subschemas_and_numeric_types() -> None:
    compiled = compile_(
        {"type": "object", "properties": {"a": True, "b": False, "c": {"type": "integer"}}}
    )
    assert compiled.validate(freeze_json({"a": 1, "c": 2.0})) == ()
    assert compiled.validate(freeze_json({"b": 1}))


def test_validation_does_not_mutate_or_retain_instance() -> None:
    compiled = compile_(obj(a={"type": "array"}))
    instance = freeze_json({"a": [1, [2]]})
    compiled.validate(instance)
    assert instance == freeze_json({"a": [1, [2]]})


# --- rejected schemas -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fragment", "kind"),
    [
        ({"$ref": "#/$defs/x"}, "unsupported_reference"),
        ({"$ref": "http://169.254.169.254/latest/meta-data"}, "unsupported_reference"),
        ({"$ref": "file:///etc/passwd"}, "unsupported_reference"),
        ({"$ref": "other.json"}, "unsupported_reference"),
        ({"$dynamicRef": "#x"}, "unsupported_reference"),
        ({"$id": "http://x/y"}, "unsupported_reference"),
        ({"$anchor": "a"}, "unsupported_reference"),
        ({"$defs": {"a": {"type": "string"}}}, "unsupported_reference"),
        ({"pattern": "(a+)+$"}, "unsupported_pattern"),
        ({"patternProperties": {"^a": {"type": "string"}}}, "unsupported_pattern"),
        ({"format": "email"}, "unsupported_keyword"),
        ({"uniqueItems": True}, "unsupported_keyword"),
        ({"if": {"type": "string"}}, "unsupported_keyword"),
        ({"propertyNames": {"type": "string"}}, "unsupported_keyword"),
        ({"unevaluatedProperties": False}, "unsupported_keyword"),
        ({"x-custom": 1}, "unsupported_keyword"),
        ({"$schema": "http://json-schema.org/draft-07/schema#"}, "unsupported_dialect"),
        ({"type": "decimal"}, "invalid_keyword_value"),
        ({"type": []}, "invalid_keyword_value"),
        ({"type": ["string", "string"]}, "invalid_keyword_value"),
        ({"required": "a"}, "invalid_keyword_value"),
        ({"required": ["a", "a"]}, "invalid_keyword_value"),
        ({"minLength": -1}, "invalid_keyword_value"),
        ({"minLength": True}, "invalid_keyword_value"),
        ({"maximum": "5"}, "invalid_keyword_value"),
        ({"multipleOf": 0}, "invalid_keyword_value"),
        ({"enum": []}, "invalid_keyword_value"),
        ({"anyOf": []}, "invalid_keyword_value"),
        ({"items": [{"type": "string"}]}, "invalid_keyword_value"),
        ({"properties": []}, "invalid_keyword_value"),
        ({"additionalProperties": "no"}, "invalid_keyword_value"),
        ({"title": 1}, "invalid_keyword_value"),
    ],
)
def test_unsupported_constructs_rejected_at_nested_and_root_positions(
    fragment: dict[str, Any], kind: str
) -> None:
    schemas = [
        obj(a={"type": "string", **fragment}),
        obj(a={"type": "array", "items": {"type": "object", **fragment}}),
    ]
    if "type" not in fragment:  # a root-level "type" would replace the required root type
        schemas.insert(0, {"type": "object", **fragment})
    for schema in schemas:
        error = rejected(schema)
        assert [issue.type for issue in error.details] == [kind]


@pytest.mark.parametrize(
    "schema", [{}, {"type": "array"}, {"type": ["object"]}, {"properties": {}}]
)
def test_root_must_be_object_type(schema: dict[str, Any]) -> None:
    assert rejected(schema).details[0].type == "invalid_schema"


def test_schema_errors_never_echo_schema_contents() -> None:
    schemas = [
        {"type": "object", "properties": {SECRET: {"$ref": SECRET}}, "description": SECRET},
        {"type": "object", f"x-{SECRET}": SECRET},
        {"type": "object", "properties": {SECRET: {"minLength": SECRET}}, "enum": [SECRET]},
        {"type": "object", "title": SECRET, "required": [SECRET, SECRET]},
    ]
    for schema in schemas:
        error = rejected(schema)
        assert SECRET not in repr(error.details)
        assert SECRET not in error.message


# --- limits -------------------------------------------------------------------------------------


def test_size_node_and_depth_limits() -> None:
    small = JsonSchemaValidatorAdapter(SchemaLimits(max_bytes=200, max_nodes=5, max_depth=3))
    assert rejected({"type": "object", "description": "x" * 300}, small).details[0].type == (
        "schema_limit"
    )
    many = obj(**{f"p{i}": {"type": "string"} for i in range(6)})
    assert rejected(many, small).details[0].type == "schema_limit"
    deep = obj(a=obj(b=obj(c={"type": "string"})))
    assert rejected(deep, small).details[0].type == "schema_limit"
    assert compile_(obj(a={"type": "string"}), small).node_count == 2


def test_combinator_depth_and_branch_limits() -> None:
    limits = SchemaLimits(max_combinator_depth=2, max_combinator_branches=3)
    adapter = JsonSchemaValidatorAdapter(limits)
    ok = {"type": "object", "anyOf": [{"allOf": [{"required": ["a"]}]}, {"type": "object"}]}
    assert compile_(ok, adapter)
    too_deep = {"type": "object", "anyOf": [{"oneOf": [{"allOf": [{"required": ["a"]}]}]}]}
    assert rejected(too_deep, adapter).details[0].type == "schema_limit"
    nots = {"type": "object", "not": {"not": {"not": {"type": "string"}}}}
    assert rejected(nots, adapter).details[0].type == "schema_limit"
    wide = {"type": "object", "anyOf": [{"required": [str(i)]} for i in range(4)]}
    assert rejected(wide, adapter).details[0].type == "schema_limit"


def test_adversarial_combinator_schemas_stay_within_configured_budgets() -> None:
    """Worst legal schema under defaults compiles within node budget; one more node is rejected.

    This asserts the *structural* bound only. Validation time is further limited by the payload
    work budget at execution time, and cannot be interrupted once running (ADR-0009).
    """
    default = SchemaLimits()
    branches = [{"required": [f"k{i}"]} for i in range(default.max_combinator_branches)]
    layered: dict[str, Any] = {"type": "object", "anyOf": branches}
    assert compile_(layered).node_count == 1 + default.max_combinator_branches
    exploding = {
        "type": "object",
        "properties": {
            f"p{i}": {"anyOf": [{"anyOf": [{"anyOf": branches}] * 8}] * 8} for i in range(8)
        },
    }
    assert rejected(exploding).details[0].type == "schema_limit"


def test_worst_case_validation_is_bounded_in_practice() -> None:
    wide = [{"type": "object", "required": [f"k{i}"]} for i in range(8)]
    schema = {
        "type": "object",
        "properties": {
            "rows": {
                "type": "array",
                "items": {"anyOf": [{"allOf": wide}, {"oneOf": wide}]},
            }
        },
    }
    compiled = compile_(schema)
    payload = freeze_json({"rows": [{"a": 1}] * 400})
    started = time.perf_counter()
    issues = compiled.validate(payload)
    assert time.perf_counter() - started < 5.0  # sanity bound, not a guarantee
    assert 0 < len(issues) <= 20  # reported issues are capped


def test_reported_issues_are_capped() -> None:
    compiled = compile_(obj(rows={"type": "array", "items": {"type": "string"}}))
    issues = compiled.validate(freeze_json({"rows": list(range(500))}))
    assert len(issues) <= 20


# --- sanitization and isolation -----------------------------------------------------------------


def test_validation_errors_never_contain_submitted_values_or_arbitrary_keys() -> None:
    compiled = compile_(
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "maxLength": 3, "enum": ["ok", "no"]},
                "map": {"type": "object", "additionalProperties": {"type": "integer"}},
            },
            "required": ["name"],
            "additionalProperties": False,
        }
    )
    instance = freeze_json(
        {"name": SECRET, "map": {SECRET: SECRET}, SECRET: {"k": SECRET}, "secret_key": 1}
    )
    issues = compiled.validate(instance)
    assert issues
    assert SECRET not in repr(issues)
    assert any(i.loc == ("map", "<key>") for i in issues)


def test_schema_contents_other_than_declared_names_not_in_validation_errors() -> None:
    compiled = compile_(
        {
            "type": "object",
            "properties": {"a": {"const": SECRET, "description": SECRET, "enum": [SECRET]}},
        }
    )
    issues = compiled.validate(freeze_json({"a": "other"}))
    assert issues
    assert SECRET not in repr(issues)


def test_no_network_access_during_compile_or_validate(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*_: object, **__: object) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    compiled = compile_(obj(a={"type": "string"}))
    assert compiled.validate(freeze_json({"a": 1}))
    rejected({"type": "object", "properties": {"a": {"$ref": "http://example.invalid/s"}}})


@pytest.mark.parametrize(
    "fragment",
    [
        {"properties": {"a": 5}},
        {"properties": {"a": [1]}},
        {"not": "x"},
        {"examples": {"a": 1}},
        {"additionalProperties": 3},
        {"prefixItems": {"a": 1}},
    ],
)
def test_non_schema_values_in_schema_positions_rejected(fragment: dict[str, Any]) -> None:
    assert rejected({"type": "object", **fragment}).details


def test_not_and_examples_are_supported() -> None:
    compiled = compile_(
        {
            "type": "object",
            "properties": {"a": {"not": {"type": "string"}, "examples": [1, 2]}},
        }
    )
    assert compiled.validate(freeze_json({"a": 1})) == ()
    assert compiled.validate(freeze_json({"a": "s"}))
