"""Provider-neutral schema preparation (stdlib only, so it also runs in the base install)."""

from typing import Any

import pytest

from run_agentic.infrastructure.llm.schema_prep import (
    check_typed_nodes,
    close_and_describe,
    inferred_type,
    kind_of,
    prepare,
)

CORPUS: list[dict[str, Any]] = [
    {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
    {
        "type": "object",
        "properties": {
            "n": {"type": "integer", "minimum": 1, "maximum": 9, "description": "count"},
            "s": {"type": "string", "maxLength": 5, "format": "email"},
            "t": {"type": "string", "format": "made-up"},
            "o": {"oneOf": [{"type": "string"}, {"type": "null"}]},
            "arr": {"type": "array", "items": {"type": "string"}, "minItems": 2},
            "arr1": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
            "e": {"enum": ["x", "y"]},
            "c": {"const": 3},
            "u": {"type": ["string", "null"], "description": "either"},
            "all": {"allOf": [{"type": "object", "properties": {"k": {"type": "string"}}}]},
        },
        "required": ["n"],
        "additionalProperties": True,
        "title": "T",
    },
]


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        (None, "null"),
        (True, "boolean"),
        (1, "integer"),
        (1.5, "number"),
        ("x", "string"),
        ({}, "object"),
    ],
)
def test_json_kinds(value: object, kind: str) -> None:
    assert kind_of(value) == kind


def test_a_type_is_inferred_only_when_every_value_agrees() -> None:
    assert inferred_type({"enum": ["a", "b"]}) == "string"
    assert inferred_type({"const": 3}) == "integer"
    assert inferred_type({"enum": ["a", 1]}) is None
    assert inferred_type({"enum": []}) is None
    assert inferred_type({}) is None


def test_untyped_nodes_are_located_and_a_non_object_root_is_reported() -> None:
    issues = check_typed_nodes({"type": "object", "properties": {"x": {}, "y": {"enum": [1]}}})
    assert [(i.loc, i.type) for i in issues] == [(("output_schema", "properties", "x"), "untyped")]
    assert [i.type for i in check_typed_nodes({"type": "string"})] == ["root"]
    assert check_typed_nodes("not a schema")  # type: ignore[arg-type]


def test_prepare_infers_types_and_rewrites_type_arrays_without_touching_the_input() -> None:
    source = {
        "type": "object",
        "properties": {"e": {"enum": ["a"]}, "u": {"type": ["string", "null"]}},
    }
    prepared = prepare(source)
    assert prepared["properties"]["e"] == {"enum": ["a"], "type": "string"}
    assert prepared["properties"]["u"] == {"anyOf": [{"type": "string"}, {"type": "null"}]}
    assert source["properties"]["e"] == {"enum": ["a"]}  # a copy: the input is unchanged


def test_close_and_describe_applies_the_provider_subset() -> None:
    result = close_and_describe(prepare(CORPUS[1]))
    assert result["additionalProperties"] is False
    props = result["properties"]
    assert props["n"] == {"type": "integer", "description": "count\n\n{minimum: 1, maximum: 9}"}
    assert props["s"]["format"] == "email"
    assert "maxLength: 5" in props["s"]["description"]
    assert "format" not in props["t"]
    assert "format: made-up" in props["t"]["description"]
    assert props["o"] == {"anyOf": [{"type": "string"}, {"type": "null"}]}
    assert "minItems" not in props["arr"]
    assert "minItems: 2" in props["arr"]["description"]
    assert props["arr1"]["minItems"] == 1
    assert props["c"]["description"] == "{const: 3}"
    assert result["title"] == "T"
    assert result["required"] == ["n"]


def test_an_untyped_node_cannot_be_closed() -> None:
    with pytest.raises(ValueError, match="must have a 'type'"):
        close_and_describe({"properties": {}})


@pytest.mark.parametrize("schema", CORPUS)
def test_the_subset_rules_match_the_official_anthropic_transformer(schema: dict[str, Any]) -> None:
    transform_schema = pytest.importorskip("anthropic").transform_schema
    prepared = prepare(schema)
    assert close_and_describe(prepared) == transform_schema(prepared)
