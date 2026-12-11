"""Provider-neutral preparation of RUN output schemas for provider-side structured output.

RUN validates every output against its own schema; provider-side enforcement is an optimisation
that only works for a *subset* of JSON Schema. This module (standard library only, no SDK) holds
the parts shared by the adapters that send a schema:

* :func:`check_typed_nodes` - publish-time check: what cannot be sent at all (an untyped node).
* :func:`prepare` - types of untyped ``enum``/``const`` nodes are inferred and ``type`` arrays
  become ``anyOf`` (no provider transformer accepts either).
* :func:`close_and_describe` - the subset rules: objects are closed, ``oneOf`` becomes ``anyOf``,
  and every keyword the provider cannot enforce is folded into the description for the model.
  It mirrors the official Anthropic SDK transformer (a parity test keeps them aligned).
"""

from collections.abc import Mapping
from typing import Any, Final

from run_agentic.domain.errors import ErrorIssue

COMBINATORS: Final = ("anyOf", "oneOf", "allOf")
SUPPORTED_STRING_FORMATS: Final = frozenset(
    {"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}
)


def _issue(path: tuple[str | int, ...], msg: str, kind: str) -> ErrorIssue:
    return ErrorIssue(("output_schema", *path), msg, kind)


def kind_of(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "object"


def inferred_type(node: Mapping[str, Any]) -> str | None:
    """The JSON type of an untyped ``enum``/``const`` node when all its values agree."""
    values = node.get("enum") if "enum" in node else [node["const"]] if "const" in node else None
    if not isinstance(values, (list, tuple)) or not values:
        return None
    kinds = {kind_of(v) for v in values}
    return kinds.pop() if len(kinds) == 1 else None


def check_typed_nodes(schema: Mapping[str, Any]) -> tuple[ErrorIssue, ...]:
    """Problems that stop provider-side structured output from being built (fixed vocabulary).

    The root must be an object, and every node needs a ``type``, a combinator, or an inferable
    ``enum``/``const`` type. Everything else the provider cannot enforce is described to the model
    and left to RUN's own validation.
    """
    issues: list[ErrorIssue] = []
    if not isinstance(schema, Mapping) or schema.get("type") != "object":
        issues.append(
            _issue((), "The root of a structured output schema must be an object.", "root")
        )

    def walk(node: object, path: tuple[str | int, ...]) -> None:
        if not isinstance(node, Mapping):
            return
        typed = "type" in node or any(c in node for c in COMBINATORS)
        if not typed and inferred_type(node) is None:
            issues.append(
                _issue(path, "A type is required for provider-side enforcement.", "untyped")
            )
        if isinstance(node.get("properties"), Mapping):
            for name, child in node["properties"].items():
                walk(child, (*path, "properties", name))
        if "items" in node:
            walk(node["items"], (*path, "items"))
        for keyword in COMBINATORS:
            children = node.get(keyword)
            if isinstance(children, (list, tuple)):
                for index, child in enumerate(children):
                    walk(child, (*path, keyword, index))

    walk(schema, ())
    return tuple(dict.fromkeys(issues))


def prepare(node: Any) -> Any:
    """A plain-dict copy with inferred ``enum``/``const`` types and ``type`` arrays as ``anyOf``."""
    if isinstance(node, Mapping):
        copy = {key: prepare(value) for key, value in node.items()}
        if "type" not in copy and not any(c in copy for c in COMBINATORS):
            inferred = inferred_type(copy)
            if inferred is not None:
                copy["type"] = inferred
        kinds = copy.get("type")
        if isinstance(kinds, (list, tuple)):
            rest = {key: value for key, value in copy.items() if key not in ("type", "description")}
            branches = [{**rest, "type": kind} for kind in kinds]
            copy = {key: value for key, value in copy.items() if key == "description"}
            copy["anyOf"] = branches
        return copy
    if isinstance(node, (list, tuple)):
        return [prepare(item) for item in node]
    return node


def close_and_describe(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Apply the provider subset: closed objects, ``anyOf``, enums, simple formats; fold the rest.

    Raises ``ValueError`` for a node that has neither a type nor a combinator (call
    :func:`prepare` first; :func:`check_typed_nodes` reports the location at publish time).
    """
    node = dict(schema)
    result: dict[str, Any] = {}
    type_ = node.pop("type", None)
    any_of = node.pop("anyOf", None)
    one_of = node.pop("oneOf", None)
    all_of = node.pop("allOf", None)
    if isinstance(any_of, list):
        result["anyOf"] = [close_and_describe(v) for v in any_of]
    elif isinstance(one_of, list):
        result["anyOf"] = [close_and_describe(v) for v in one_of]
    elif isinstance(all_of, list):
        result["allOf"] = [close_and_describe(v) for v in all_of]
    elif type_ is None:
        msg = "Schema must have a 'type', 'anyOf', 'oneOf', or 'allOf' field."
        raise ValueError(msg)
    else:
        result["type"] = type_

    enum = node.pop("enum", None)
    if isinstance(enum, list):
        result["enum"] = enum
    for key in ("description", "title"):
        value = node.pop(key, None)
        if value is not None:
            result[key] = value

    if type_ == "object":
        properties = node.pop("properties", {})
        result["properties"] = {key: close_and_describe(value) for key, value in properties.items()}
        node.pop("additionalProperties", None)
        result["additionalProperties"] = False
        required = node.pop("required", None)
        if required is not None:
            result["required"] = required
    elif type_ == "string":
        string_format = node.pop("format", None)
        if string_format and string_format in SUPPORTED_STRING_FORMATS:
            result["format"] = string_format
        elif string_format:
            node["format"] = string_format  # left over: described, not enforced
    elif type_ == "array":
        items = node.pop("items", None)
        if items is not None:
            result["items"] = close_and_describe(items)
        min_items = node.pop("minItems", None)
        if min_items in (0, 1) and min_items is not None and not isinstance(min_items, bool):
            result["minItems"] = min_items
        elif min_items is not None:
            node["minItems"] = min_items

    if node:  # leftovers are not enforceable by the provider: tell the model, RUN enforces them
        described = result.get("description")
        result["description"] = (
            (described + "\n\n" if described is not None else "")
            + "{"
            + ", ".join(f"{key}: {value}" for key, value in node.items())
            + "}"
        )
    return result
