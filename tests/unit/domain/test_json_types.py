import math
from types import MappingProxyType

import pytest

from run_agentic.domain.json_types import (
    JsonLimits,
    JsonValueError,
    count_nodes,
    freeze_json,
    freeze_json_object,
    json_size_bytes,
    thaw_json,
)


def test_freeze_is_deep_and_immutable() -> None:
    frozen = freeze_json({"a": [1, {"b": [2, 3]}], "c": "x"})
    assert isinstance(frozen, MappingProxyType)
    with pytest.raises(TypeError):
        frozen["a"] = 1  # type: ignore[index]
    nested = frozen["a"][1]  # type: ignore[index]
    with pytest.raises(TypeError):
        nested["b"] = 1
    assert isinstance(nested["b"], tuple)


def test_freeze_copies_the_source() -> None:
    source = {"a": {"b": [1]}}
    frozen = freeze_json(source)
    source["a"]["b"].append(2)
    source["a"]["x"] = 1
    assert thaw_json(frozen) == {"a": {"b": [1]}}


def test_thaw_returns_independent_plain_structures() -> None:
    frozen = freeze_json({"a": [1, 2]})
    plain = thaw_json(frozen)
    plain["a"].append(3)
    assert thaw_json(frozen) == {"a": [1, 2]}
    assert type(plain) is dict


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_numbers_rejected(bad: float) -> None:
    with pytest.raises(JsonValueError) as info:
        freeze_json({"x": [bad]})
    assert info.value.kind == "invalid"


@pytest.mark.parametrize("bad", [{1: "a"}, {"a": object()}, {"a": {1, 2}}, {"a": b"x"}])
def test_non_json_values_rejected(bad: object) -> None:
    with pytest.raises(JsonValueError) as info:
        freeze_json(bad)
    assert info.value.kind == "invalid"
    assert "object at" not in info.value.reason  # never echoes the value


def test_depth_and_node_limits() -> None:
    deep: object = "x"
    for _ in range(10):
        deep = [deep]
    with pytest.raises(JsonValueError) as depth_error:
        freeze_json(deep, JsonLimits(max_depth=5, max_nodes=1000))
    assert depth_error.value.kind == "limit"
    with pytest.raises(JsonValueError) as node_error:
        freeze_json(list(range(50)), JsonLimits(max_depth=5, max_nodes=10))
    assert node_error.value.kind == "limit"


def test_freeze_object_requires_mapping() -> None:
    with pytest.raises(JsonValueError):
        freeze_json_object([1])
    assert freeze_json_object({}) == {}


def test_count_and_size() -> None:
    value = freeze_json({"a": [1, 2], "b": "é"})
    assert count_nodes(value) == 5
    assert json_size_bytes(value) == len('{"a":[1,2],"b":"é"}'.encode())


def test_nested_object_depth_limit() -> None:
    deep: object = {"x": 1}
    for _ in range(10):
        deep = {"k": deep}
    with pytest.raises(JsonValueError) as info:
        freeze_json(deep, JsonLimits(max_depth=5, max_nodes=1000))
    assert info.value.kind == "limit"
