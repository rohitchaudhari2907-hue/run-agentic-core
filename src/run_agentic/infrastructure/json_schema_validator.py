"""Restricted JSON Schema (Draft 2020-12) adapter built on ``jsonschema``.

Security model (ADR-0009)
-------------------------
* Schemas are checked by an explicit **keyword allowlist** before the library sees them. The
  walker only inspects keywords at schema positions; property names, ``enum``/``const`` values,
  ``default`` and ``examples`` are data and are never interpreted as keywords.
* References (``$ref``, ``$dynamicRef``, ``$id``, ``$anchor``, ``$defs``...) are rejected, so no
  internal or external reference resolution can occur. The validator is also created with an
  empty ``referencing.Registry`` so nothing could be retrieved even if one slipped through.
* ``pattern``/``patternProperties`` (ReDoS), ``format``, ``uniqueItems`` and every keyword not on
  the allowlist are rejected.
* Size, node, depth, combinator nesting and branching limits are enforced at compile time.
* Errors contain only fixed messages, keyword names from the allowlist and property names that
  the schema itself declares; never submitted values or schema contents.
"""

from collections.abc import Mapping
from itertools import islice
from typing import Final

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry

from run_agentic.application.limits import SchemaLimits
from run_agentic.application.ports import CompiledSchema
from run_agentic.domain.errors import ErrorIssue, InvalidAgentConfigurationError
from run_agentic.domain.json_types import JsonObject, JsonValue, json_size_bytes, thaw_json

DIALECT: Final = "https://json-schema.org/draft/2020-12/schema"
_TYPES: Final = frozenset({"object", "array", "string", "number", "integer", "boolean", "null"})
_MAX_REPORTED_ISSUES: Final = 20

_SCHEMA_KEYWORDS: Final = frozenset({"properties", "additionalProperties", "items", "not"})
_SCHEMA_LIST_KEYWORDS: Final = frozenset({"prefixItems", "allOf", "anyOf", "oneOf"})
_COMBINATORS: Final = frozenset({"allOf", "anyOf", "oneOf", "not"})
_COUNT_KEYWORDS: Final = frozenset(
    {"minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"}
)
_NUMBER_KEYWORDS: Final = frozenset(
    {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}
)
_ANNOTATION_KEYWORDS: Final = frozenset({"title", "description", "default", "examples", "$schema"})
_DATA_KEYWORDS: Final = frozenset({"type", "required", "enum", "const"})
ALLOWED_KEYWORDS: Final = (
    _SCHEMA_KEYWORDS
    | _SCHEMA_LIST_KEYWORDS
    | _COUNT_KEYWORDS
    | _NUMBER_KEYWORDS
    | _ANNOTATION_KEYWORDS
    | _DATA_KEYWORDS
)

# Rejected keywords we can name in errors (a fixed vocabulary, never arbitrary user strings).
_REJECTED: Final[Mapping[str, tuple[str, str]]] = {
    **dict.fromkeys(
        (
            "$ref",
            "$dynamicRef",
            "$recursiveRef",
            "$id",
            "$anchor",
            "$dynamicAnchor",
            "$defs",
            "definitions",
            "$vocabulary",
            "$comment",
        ),
        ("unsupported_reference", "Schema references and identifiers are not supported."),
    ),
    **dict.fromkeys(
        ("pattern", "patternProperties"),
        ("unsupported_pattern", "Regular expressions are not supported."),
    ),
    **dict.fromkeys(
        (
            "format",
            "uniqueItems",
            "contains",
            "minContains",
            "maxContains",
            "if",
            "then",
            "else",
            "propertyNames",
            "dependentSchemas",
            "dependentRequired",
            "unevaluatedProperties",
            "unevaluatedItems",
            "contentEncoding",
            "contentMediaType",
            "contentSchema",
            "additionalItems",
            "dependencies",
        ),
        ("unsupported_keyword", "This schema keyword is not supported."),
    ),
}
_KNOWN_NAMES: Final = ALLOWED_KEYWORDS | frozenset(_REJECTED)

_MESSAGES: Final[Mapping[str, str]] = {
    "type": "Value has an invalid type.",
    "required": "A required property is missing.",
    "additionalProperties": "Additional properties are not allowed.",
    "enum": "Value is not one of the allowed values.",
    "const": "Value does not match the required constant.",
    "minimum": "Value is below the minimum.",
    "maximum": "Value is above the maximum.",
    "exclusiveMinimum": "Value is not above the exclusive minimum.",
    "exclusiveMaximum": "Value is not below the exclusive maximum.",
    "multipleOf": "Value is not a multiple of the required divisor.",
    "minLength": "String is too short.",
    "maxLength": "String is too long.",
    "minItems": "Array has too few items.",
    "maxItems": "Array has too many items.",
    "minProperties": "Object has too few properties.",
    "maxProperties": "Object has too many properties.",
}
_DEFAULT_MESSAGE: Final = "Value does not satisfy the schema."


def _safe_name(name: object) -> str:
    return name if isinstance(name, str) and name in _KNOWN_NAMES else "<keyword>"


class _SchemaRejected(Exception):
    def __init__(self, loc: tuple[str | int, ...], kind: str, msg: str) -> None:
        self.issue = ErrorIssue(loc=loc, msg=msg, type=kind)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


class _Walker:
    def __init__(self, limits: SchemaLimits) -> None:
        self.limits = limits
        self.nodes = 0
        self.declared_names: set[str] = set()

    def reject(self, loc: tuple[str | int, ...], kind: str, msg: str) -> _SchemaRejected:
        return _SchemaRejected(loc, kind, msg)

    def walk(
        self, node: JsonValue, loc: tuple[str | int, ...], depth: int, combinators: int
    ) -> None:
        self.nodes += 1
        if self.nodes > self.limits.max_nodes:
            raise self.reject(loc, "schema_limit", "Schema contains too many nodes.")
        if depth > self.limits.max_depth:
            raise self.reject(loc, "schema_limit", "Schema is nested too deeply.")
        if isinstance(node, bool):
            return
        if not isinstance(node, Mapping):
            raise self.reject(loc, "invalid_schema", "A schema must be an object or boolean.")
        for keyword, value in node.items():
            self._keyword(keyword, value, (*loc, _safe_name(keyword)), depth, combinators)

    def _keyword(
        self, keyword: str, value: JsonValue, loc: tuple[str | int, ...], depth: int, comb: int
    ) -> None:
        if keyword not in ALLOWED_KEYWORDS:
            kind, msg = _REJECTED.get(
                keyword, ("unsupported_keyword", "This schema keyword is not supported.")
            )
            raise self.reject(loc, kind, msg)
        invalid = self.reject(loc, "invalid_keyword_value", "The keyword value is invalid.")
        if keyword == "type":
            names = (value,) if isinstance(value, str) else value
            if (
                not isinstance(names, tuple)
                or not names
                or len(set(names)) != len(names)
                or any(not isinstance(n, str) or n not in _TYPES for n in names)
            ):
                raise invalid
        elif keyword == "required":
            if (
                not isinstance(value, tuple)
                or len(set(value)) != len(value)
                or any(not isinstance(n, str) for n in value)
            ):
                raise invalid
            self.declared_names.update(n for n in value if isinstance(n, str))
        elif keyword == "properties":
            if not isinstance(value, Mapping):
                raise invalid
            for name, sub in value.items():
                self.declared_names.add(name)
                self.walk(sub, (*loc, "<property>"), depth + 1, comb)
        elif keyword in {"additionalProperties", "items"}:
            if not isinstance(value, bool | Mapping):
                raise invalid
            self.walk(value, loc, depth + 1, comb)
        elif keyword in _SCHEMA_LIST_KEYWORDS:
            if not isinstance(value, tuple) or not value:
                raise invalid
            child_comb = comb
            if keyword in _COMBINATORS:
                if len(value) > self.limits.max_combinator_branches:
                    raise self.reject(loc, "schema_limit", "Too many combinator branches.")
                child_comb = comb + 1
                self._check_combinator_depth(loc, child_comb)
            for index, sub in enumerate(value):
                self.walk(sub, (*loc, index), depth + 1, child_comb)
        elif keyword == "not":
            if not isinstance(value, bool | Mapping):
                raise invalid
            self._check_combinator_depth(loc, comb + 1)
            self.walk(value, loc, depth + 1, comb + 1)
        elif keyword in _COUNT_KEYWORDS:
            if not _is_int(value) or value < 0:  # type: ignore[operator]
                raise invalid
        elif keyword in _NUMBER_KEYWORDS:
            if not _is_number(value) or (keyword == "multipleOf" and value <= 0):  # type: ignore[operator]
                raise invalid
        elif keyword == "enum":
            if not isinstance(value, tuple) or not value:
                raise invalid
        elif keyword in {"title", "description"}:
            if not isinstance(value, str):
                raise invalid
        elif keyword == "examples":
            if not isinstance(value, tuple):
                raise invalid
        elif keyword == "$schema" and value != DIALECT:
            raise self.reject(loc, "unsupported_dialect", "Only JSON Schema 2020-12 is supported.")
        # "const" and "default" accept any JSON value.

    def _check_combinator_depth(self, loc: tuple[str | int, ...], combinators: int) -> None:
        if combinators > self.limits.max_combinator_depth:
            raise self.reject(loc, "schema_limit", "Combinators are nested too deeply.")


class _CompiledJsonSchema:
    def __init__(
        self, validator: Draft202012Validator, node_count: int, declared_names: frozenset[str]
    ) -> None:
        self._validator = validator
        self.node_count = node_count
        self._declared_names = declared_names

    def _loc(self, path: object) -> tuple[str | int, ...]:
        parts: list[str | int] = []
        for element in path:  # type: ignore[attr-defined]
            if isinstance(element, int):
                parts.append(element)
            else:
                parts.append(element if element in self._declared_names else "<key>")
        return tuple(parts)

    def _issues(self, error: ValidationError) -> list[ErrorIssue]:
        loc = self._loc(error.absolute_path)
        keyword = str(error.validator)
        if keyword == "required" and isinstance(error.instance, dict):
            return [
                ErrorIssue(loc=(*loc, name), msg=_MESSAGES["required"], type="required")
                for name in error.validator_value
                if isinstance(name, str) and name not in error.instance
            ]
        return [
            ErrorIssue(
                loc=loc,
                msg=_MESSAGES.get(keyword, _DEFAULT_MESSAGE),
                type=keyword if keyword in ALLOWED_KEYWORDS else "schema",
            )
        ]

    def validate(self, instance: JsonValue) -> tuple[ErrorIssue, ...]:
        plain = thaw_json(instance)  # jsonschema type checks require plain dict/list
        issues: list[ErrorIssue] = []
        for error in islice(self._validator.iter_errors(plain), _MAX_REPORTED_ISSUES):
            issues.extend(self._issues(error))
        issues.sort(key=lambda i: (tuple(str(p) for p in i.loc), i.type))
        return tuple(dict.fromkeys(issues))


class JsonSchemaValidatorAdapter:
    """Implements :class:`~run_agentic.application.ports.SchemaValidator`."""

    def __init__(self, limits: SchemaLimits | None = None) -> None:
        self._limits = limits or SchemaLimits()

    def compile_schema(self, schema: JsonObject) -> CompiledSchema:
        try:
            return self._compile(schema)
        except _SchemaRejected as rejected:
            raise InvalidAgentConfigurationError(details=[rejected.issue]) from None

    def _compile(self, schema: JsonObject) -> CompiledSchema:
        if not isinstance(schema, Mapping) or schema.get("type") != "object":
            raise _SchemaRejected(
                ("type",), "invalid_schema", "The root schema must declare type 'object'."
            )
        if json_size_bytes(schema) > self._limits.max_bytes:
            raise _SchemaRejected((), "schema_limit", "Schema is too large.")
        walker = _Walker(self._limits)
        walker.walk(schema, (), 1, 0)
        plain = thaw_json(schema)
        try:
            Draft202012Validator.check_schema(plain)
        except SchemaError:
            raise _SchemaRejected((), "invalid_schema", "The schema is not valid.") from None
        validator = Draft202012Validator(plain, registry=Registry())
        return _CompiledJsonSchema(validator, walker.nodes, frozenset(walker.declared_names))
