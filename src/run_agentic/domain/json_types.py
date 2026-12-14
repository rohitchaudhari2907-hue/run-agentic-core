"""Immutable JSON helpers (standard library only).

``freeze_json`` converts untrusted, JSON-compatible Python data into a deeply immutable
structure (``MappingProxyType`` for objects, ``tuple`` for arrays) and rejects anything that is
not strictly JSON: non-string keys, non-finite numbers, unsupported types, excessive depth or
node counts. Stored configurations and execution payloads are frozen so they can be shared
between executions and returned from repositories without defensive copies.

Error messages are fixed strings and never contain the offending value.
"""

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

type JsonValue = bool | int | float | str | tuple[JsonValue, ...] | Mapping[str, JsonValue] | None
type JsonObject = Mapping[str, JsonValue]


class JsonValueError(ValueError):
    """A value is not acceptable JSON. ``kind`` distinguishes malformed data from limit breaches."""

    def __init__(self, kind: Literal["invalid", "limit"], reason: str) -> None:
        self.kind = kind
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class JsonLimits:
    """Structural limits applied while freezing a value.

    ``max_depth`` counts nested containers (an object inside an object is depth 2).
    """

    max_depth: int = 64
    max_nodes: int = 100_000


DEFAULT_JSON_LIMITS = JsonLimits()


def freeze_json(value: object, limits: JsonLimits = DEFAULT_JSON_LIMITS) -> JsonValue:
    """Return a deeply immutable copy of ``value`` or raise :class:`JsonValueError`."""
    nodes = 0

    def walk(item: object, depth: int) -> JsonValue:
        nonlocal nodes
        nodes += 1
        if nodes > limits.max_nodes:
            raise JsonValueError("limit", "Value contains too many elements.")
        if item is None or isinstance(item, bool | str | int):
            return item
        if isinstance(item, float):
            if not math.isfinite(item):
                raise JsonValueError("invalid", "Numbers must be finite.")
            return item
        if isinstance(item, Mapping):
            if depth + 1 > limits.max_depth:
                raise JsonValueError("limit", "Value is nested too deeply.")
            frozen: dict[str, JsonValue] = {}
            for key, child in item.items():
                if not isinstance(key, str):
                    raise JsonValueError("invalid", "Object keys must be strings.")
                frozen[key] = walk(child, depth + 1)
            return MappingProxyType(frozen)
        if isinstance(item, list | tuple):
            if depth + 1 > limits.max_depth:
                raise JsonValueError("limit", "Value is nested too deeply.")
            return tuple(walk(child, depth + 1) for child in item)
        raise JsonValueError("invalid", "Value is not JSON compatible.")

    return walk(value, 0)


def freeze_json_object(value: object, limits: JsonLimits = DEFAULT_JSON_LIMITS) -> JsonObject:
    """Like :func:`freeze_json` but the top-level value must be an object."""
    if not isinstance(value, Mapping):
        raise JsonValueError("invalid", "Value must be a JSON object.")
    frozen = freeze_json(value, limits)
    assert isinstance(frozen, Mapping)  # noqa: S101 - narrowing: a Mapping freezes to a Mapping
    return frozen


def contains_nul(value: object) -> bool:
    """True if a string, an object key or any nested string contains U+0000.

    PostgreSQL text and jsonb cannot store it, so stored configurations refuse it in every
    adapter.
    """
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, Mapping):
        return any(contains_nul(k) or contains_nul(v) for k, v in value.items())
    if isinstance(value, tuple):
        return any(contains_nul(v) for v in value)
    return False


def thaw_json(value: JsonValue) -> Any:
    """Convert a frozen value into plain ``dict``/``list`` structures (a fresh copy)."""
    if isinstance(value, Mapping):
        return {key: thaw_json(child) for key, child in value.items()}
    if isinstance(value, tuple):
        return [thaw_json(child) for child in value]
    return value


def count_nodes(value: JsonValue) -> int:
    """Number of JSON values (containers and scalars) in a frozen value."""
    if isinstance(value, Mapping):
        return 1 + sum(count_nodes(child) for child in value.values())
    if isinstance(value, tuple):
        return 1 + sum(count_nodes(child) for child in value)
    return 1


def json_size_bytes(value: JsonValue) -> int:
    """Compact UTF-8 serialised size of a frozen value."""
    text = json.dumps(thaw_json(value), separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return len(text.encode("utf-8"))
