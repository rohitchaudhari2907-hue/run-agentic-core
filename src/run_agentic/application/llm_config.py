"""Versioned configuration of ``llm`` agents and the operator policy that constrains it.

The agent's ``runtime_config`` (stored in the immutable agent version) says *what* to run:
provider and model, optional fallbacks, plain-text instructions, structured-output mode, output
limit and the agent's own limits. The operator's :class:`LlmPolicy` (from settings) says what is
*allowed* on this server. The policy can only restrict a published version, never redirect it.

Check stages (specification 004, section 2.2):

* **Draft save** - :func:`parse_llm_config`: strict shape and bounds, a known provider, model
  syntax, operator caps, and no credential-like content. No allowlist and no credentials needed.
* **Publish** - :meth:`LlmPolicy.publish_issues` plus the provider's output-schema and capability
  checks (done by the runtime provider).
* **Execution** - the gateway re-checks the route, credentials, budget and remaining time before
  anything is sent.
"""

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Final

from run_agentic.domain.credential_text import looks_like_credential
from run_agentic.domain.errors import ErrorIssue, InvalidAgentConfigurationError
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.llm import (
    KNOWN_PROVIDERS,
    MICROS_PER_UNIT,
    MODEL_PATTERN,
    PROVIDER_PATTERN,
    ModelRef,
)
from run_agentic.domain.prompts import (
    MAX_TEMPLATE_CHARS,
    MAX_VARIABLES,
    PROMPT_KEY_PATTERN,
    VARIABLE_NAME_PATTERN,
    PromptRef,
    ScalarValue,
)

LLM_CONFIG_VERSION: Final = 1
MAX_INSTRUCTIONS_CHARS: Final = 8000
MAX_FALLBACKS: Final = 2
MAX_AGENT_ATTEMPTS: Final = 3
MAX_PROMPT_VERSION: Final = 1_000_000
DEFAULT_AGENT_ATTEMPTS: Final = 2
STRUCTURED_OUTPUT_MODES: Final = ("strict", "validated")
_COST_PATTERN: Final = re.compile(r"^\d{1,6}(\.\d{1,6})?$")

_MODEL_REF_SCHEMA: Final[JsonObject] = {
    "type": "object",
    "properties": {
        "provider": {"type": "string", "enum": list(KNOWN_PROVIDERS)},
        "name": {"type": "string", "minLength": 1, "maxLength": 128},
    },
    "required": ["provider", "name"],
    "additionalProperties": False,
}

_PROMPT_REF_SCHEMA: Final[JsonObject] = {
    "type": "object",
    "description": (
        "Exact pin of a published prompt version (M5). `variables` binds constants to the "
        "variables the system template uses; execution input never enters the system role. "
        "Variables used only by the user template are read from the input fields of the same name."
    ),
    "properties": {
        "key": {"type": "string", "minLength": 2, "maxLength": 63},
        "version": {"type": "integer", "minimum": 1},
        "variables": {"type": "object"},
    },
    "required": ["key", "version"],
    "additionalProperties": False,
}

RUNTIME_CONFIG_SCHEMA: Final[JsonObject] = {
    "type": "object",
    "properties": {
        "llm_config_version": {"const": LLM_CONFIG_VERSION},
        "model": _MODEL_REF_SCHEMA,
        "fallbacks": {"type": "array", "items": _MODEL_REF_SCHEMA, "maxItems": MAX_FALLBACKS},
        "instructions": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_INSTRUCTIONS_CHARS,
            "description": "Inline system instructions. Exactly one of `instructions` or `prompt`.",
        },
        "prompt": _PROMPT_REF_SCHEMA,
        "structured_output": {"enum": list(STRUCTURED_OUTPUT_MODES)},
        "generation": {
            "type": "object",
            "properties": {
                "max_output_tokens": {"type": "integer", "minimum": 1},
                "temperature": {"type": "number", "minimum": 0, "maximum": 2},
            },
            "required": ["max_output_tokens"],
            "additionalProperties": False,
        },
        "limits": {
            "type": "object",
            "properties": {
                "max_attempts": {"type": "integer", "minimum": 1, "maximum": MAX_AGENT_ATTEMPTS},
                "max_cost_usd": {"type": "string", "description": "Decimal, e.g. '0.01'."},
            },
            "additionalProperties": False,
        },
    },
    "required": ["llm_config_version", "model", "generation"],
    "additionalProperties": False,
}


def usd_to_micros(value: str) -> int:
    """Convert a decimal USD string (at most 6 decimals) to integer micro-dollars."""
    if not _COST_PATTERN.fullmatch(value):
        raise ValueError(value)
    try:
        micros = Decimal(value) * MICROS_PER_UNIT
    except InvalidOperation:
        raise ValueError(value) from None
    return int(micros)


def micros_to_usd(micros: int) -> str:
    """Render micro-dollars as a fixed six-decimal USD string."""
    return f"{Decimal(micros) / MICROS_PER_UNIT:.6f}"


@dataclass(frozen=True, slots=True)
class LlmAgentConfig:
    """The validated ``runtime_config`` of one ``llm`` agent version."""

    model: ModelRef
    fallbacks: tuple[ModelRef, ...]
    instructions: str
    strict_output: bool
    max_output_tokens: int
    temperature: float | None
    max_attempts: int
    max_cost_micros: int | None
    prompt: PromptRef | None = None
    """M5: the pinned prompt. ``instructions`` is then empty until the runtime renders the pin."""
    user_text: str | None = None
    """M5: the rendered user template, set by the runtime for one execution. Never parsed."""

    @property
    def routes(self) -> tuple[ModelRef, ...]:
        return (self.model, *self.fallbacks)


@dataclass(frozen=True, slots=True)
class LlmPolicy:
    """Operator constraints from settings. They can restrict routes but never redirect them.

    ``allowed_models`` holds ``provider:model`` entries; ``provider:*`` allows every model of an
    enabled provider (intended for the offline ``fake`` provider and test environments).
    """

    enabled_providers: frozenset[str] = frozenset()
    allowed_models: frozenset[str] = frozenset()
    fallback_enabled: bool = False
    max_attempts: int = MAX_AGENT_ATTEMPTS
    max_output_tokens: int = 4096
    max_cost_micros: int | None = None
    min_attempt_seconds: float = 1.0
    validation_reserve_seconds: float = 0.5
    retry_base_delay_seconds: float = 0.5
    retry_max_delay_seconds: float = 8.0
    known_providers: tuple[str, ...] = field(default=KNOWN_PROVIDERS)

    def __post_init__(self) -> None:
        for name, value in (
            ("min_attempt_seconds", self.min_attempt_seconds),
            ("validation_reserve_seconds", self.validation_reserve_seconds),
            ("retry_base_delay_seconds", self.retry_base_delay_seconds),
            ("retry_max_delay_seconds", self.retry_max_delay_seconds),
        ):
            if not math.isfinite(value) or value < 0:
                msg = f"{name} must be a finite, non-negative number."
                raise ValueError(msg)
        if not 1 <= self.max_attempts <= MAX_AGENT_ATTEMPTS:
            msg = f"max_attempts must be between 1 and {MAX_AGENT_ATTEMPTS}."
            raise ValueError(msg)
        if self.max_output_tokens < 1:
            msg = "max_output_tokens must be at least 1."
            raise ValueError(msg)

    def is_enabled(self, model: ModelRef) -> bool:
        return model.provider in self.enabled_providers

    def is_allowed(self, model: ModelRef) -> bool:
        return self.is_enabled(model) and (
            str(model) in self.allowed_models or f"{model.provider}:*" in self.allowed_models
        )

    def budget_micros(self, config: LlmAgentConfig) -> int | None:
        """The effective budget: the stricter of the agent budget and the operator cap."""
        budgets = [b for b in (config.max_cost_micros, self.max_cost_micros) if b is not None]
        return min(budgets) if budgets else None

    def publish_issues(self, config: LlmAgentConfig) -> list[ErrorIssue]:
        """Operator rules checked at publish (locations relative to ``runtime_config``)."""
        issues: list[ErrorIssue] = []
        for loc, route in _route_locations(config):
            if not self.is_enabled(route):
                issues.append(
                    ErrorIssue((*loc, "provider"), "Provider is not enabled.", "not_enabled")
                )
            elif not self.is_allowed(route):
                issues.append(
                    ErrorIssue((*loc, "name"), "Model is not in the allowlist.", "not_allowed")
                )
        if config.fallbacks and not self.fallback_enabled:
            issues.append(
                ErrorIssue(("fallbacks",), "Model fallback is disabled on this server.", "disabled")
            )
        return issues


def _route_locations(config: LlmAgentConfig) -> Iterable[tuple[tuple[str | int, ...], ModelRef]]:
    yield ("model",), config.model
    for index, route in enumerate(config.fallbacks):
        yield ("fallbacks", index), route


def _issue(loc: tuple[str | int, ...], msg: str, kind: str) -> ErrorIssue:
    return ErrorIssue(loc, msg, kind)


class _Parser:
    """Collects every problem (sanitised: fixed messages and declared field names only)."""

    def __init__(self, policy: LlmPolicy) -> None:
        self.policy = policy
        self.issues: list[ErrorIssue] = []

    def fail(self, loc: tuple[str | int, ...], msg: str, kind: str) -> None:
        self.issues.append(_issue(loc, msg, kind))

    def obj(
        self, value: object, loc: tuple[str | int, ...], allowed: set[str]
    ) -> Mapping[str, object]:
        if not isinstance(value, Mapping):
            self.fail(loc, "Must be an object.", "type_error")
            return {}
        for key in value:
            if key not in allowed:
                # The unknown key itself is user data: report its parent location only.
                self.fail(loc, "Unknown fields are not allowed.", "extra_forbidden")
                break
        return value

    def int_in(self, value: object, loc: tuple[str | int, ...], low: int, high: int) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            self.fail(loc, "Must be an integer.", "type_error")
            return None
        if not low <= value <= high:
            self.fail(loc, f"Must be between {low} and {high}.", "limit")
            return None
        return value

    def prompt_ref(self, value: object, loc: tuple[str | int, ...]) -> PromptRef | None:
        return _prompt_ref(self, value, loc)

    def model(self, value: object, loc: tuple[str | int, ...]) -> ModelRef | None:
        raw = self.obj(value, loc, {"provider", "name"})
        provider, name = raw.get("provider"), raw.get("name")
        ok = True
        if not isinstance(provider, str) or not PROVIDER_PATTERN.fullmatch(provider):
            self.fail((*loc, "provider"), "A provider identifier is required.", "invalid")
            ok = False
        elif provider not in self.policy.known_providers:
            self.fail((*loc, "provider"), "Unknown provider.", "unsupported")
            ok = False
        if not isinstance(name, str) or not MODEL_PATTERN.fullmatch(name):
            self.fail((*loc, "name"), "A valid model name is required.", "invalid")
            ok = False
        return ModelRef(provider, name) if ok else None  # type: ignore[arg-type]


def _prompt_ref(p: "_Parser", value: object, loc: tuple[str | int, ...]) -> PromptRef | None:
    """Shape of a prompt reference (draft-save stage): no registry access, no rendering.

    Reports parent locations for anything user-chosen (constant names and values are never echoed).
    """
    raw = p.obj(value, loc, {"key", "version", "variables"})
    ok = True
    key = raw.get("key")
    if not isinstance(key, str) or not PROMPT_KEY_PATTERN.fullmatch(key):
        p.fail((*loc, "key"), "A valid prompt key is required.", "invalid")
        ok = False
    version = raw.get("version")
    if "version" not in raw:
        p.fail((*loc, "version"), "Field required.", "missing")
        ok = False
    else:
        ok = p.int_in(version, (*loc, "version"), 1, MAX_PROMPT_VERSION) is not None and ok
    constants: dict[str, ScalarValue] = {}
    raw_variables = raw.get("variables", {})
    if not isinstance(raw_variables, Mapping):
        p.fail((*loc, "variables"), "Must be an object.", "type_error")
        ok = False
    elif len(raw_variables) > MAX_VARIABLES:
        p.fail((*loc, "variables"), f"At most {MAX_VARIABLES} variables are allowed.", "limit")
        ok = False
    else:
        for name, constant in raw_variables.items():
            problem = _constant_problem(name, constant)
            if problem is not None:
                p.fail((*loc, "variables"), problem[0], problem[1])
                ok = False
            else:
                constants[name] = constant  # type: ignore[assignment]
    if not ok or not isinstance(key, str) or isinstance(version, bool):
        return None
    return PromptRef(key=key, version=int(version), variables=MappingProxyType(constants))  # type: ignore[call-overload]


def _constant_problem(name: object, value: object) -> tuple[str, str] | None:
    if not isinstance(name, str) or not VARIABLE_NAME_PATTERN.fullmatch(name):
        return ("Variable names must match ^[a-z][a-z0-9_]{0,31}$.", "pattern")
    if isinstance(value, str):
        if "\x00" in value:
            return ("Values must not contain the NUL character (U+0000).", "value_error")
        if len(value) > MAX_TEMPLATE_CHARS:
            return (f"String values must be at most {MAX_TEMPLATE_CHARS} characters.", "limit")
        if looks_like_credential(value):
            return ("Values must not contain credentials.", "credential_detected")
        return None
    if isinstance(value, bool | int):
        return None
    if isinstance(value, float) and math.isfinite(value):
        return None
    return ("Values must be a string, number or boolean.", "type_error")


def parse_llm_config(runtime_config: JsonObject, policy: LlmPolicy) -> LlmAgentConfig:
    """Validate and parse ``runtime_config`` (draft-save checks).

    Raises ``InvalidAgentConfigurationError`` listing every problem; locations are relative to
    ``runtime_config`` and messages never contain submitted values.
    """
    p = _Parser(policy)
    top = p.obj(
        runtime_config,
        (),
        {
            "llm_config_version",
            "model",
            "fallbacks",
            "instructions",
            "prompt",
            "structured_output",
            "generation",
            "limits",
        },
    )
    version = top.get("llm_config_version")
    if isinstance(version, bool) or version != LLM_CONFIG_VERSION:
        p.fail(("llm_config_version",), f"Must be {LLM_CONFIG_VERSION}.", "invalid")

    model = p.model(top.get("model"), ("model",)) if "model" in top else None
    if "model" not in top:
        p.fail(("model",), "Field required.", "missing")

    fallbacks: list[ModelRef] = []
    raw_fallbacks = top.get("fallbacks", ())
    if not isinstance(raw_fallbacks, tuple):
        p.fail(("fallbacks",), "Must be an array.", "type_error")
    elif len(raw_fallbacks) > MAX_FALLBACKS:
        p.fail(("fallbacks",), f"At most {MAX_FALLBACKS} fallbacks are allowed.", "limit")
    else:
        for index, item in enumerate(raw_fallbacks):
            route = p.model(item, ("fallbacks", index))
            if route is not None:
                fallbacks.append(route)
        routes = [r for r in (model, *fallbacks) if r is not None]
        if len(set(routes)) != len(routes):
            p.fail(("fallbacks",), "Routes must be distinct.", "duplicate")

    prompt_ref: PromptRef | None = None
    instructions = top.get("instructions")
    if "prompt" in top and "instructions" in top:
        p.fail(("prompt",), "Provide exactly one of 'instructions' or 'prompt'.", "invalid")
        instructions = ""
    elif "prompt" in top:
        prompt_ref = p.prompt_ref(top["prompt"], ("prompt",))
        instructions = ""
    elif not isinstance(instructions, str) or not instructions.strip():
        p.fail(("instructions",), "Non-empty text is required.", "invalid")
        instructions = ""
    elif len(instructions) > MAX_INSTRUCTIONS_CHARS:
        p.fail(("instructions",), f"Must be at most {MAX_INSTRUCTIONS_CHARS} characters.", "limit")
    elif looks_like_credential(instructions):
        p.fail(
            ("instructions",),
            "Must not contain credentials; configure provider secrets on the server.",
            "credential_detected",
        )

    mode = top.get("structured_output", "strict")
    if mode not in STRUCTURED_OUTPUT_MODES:
        p.fail(("structured_output",), "Must be 'strict' or 'validated'.", "invalid")

    generation = p.obj(top.get("generation"), ("generation",), {"max_output_tokens", "temperature"})
    if "generation" not in top:
        p.issues.pop()  # replace the generic type error with a clearer message
        p.fail(("generation",), "Field required.", "missing")
    max_output_tokens = None
    if "max_output_tokens" in generation:
        max_output_tokens = p.int_in(
            generation["max_output_tokens"],
            ("generation", "max_output_tokens"),
            1,
            policy.max_output_tokens,
        )
    elif "generation" in top:
        p.fail(("generation", "max_output_tokens"), "Field required.", "missing")
    temperature = generation.get("temperature")
    if temperature is not None and (
        isinstance(temperature, bool)
        or not isinstance(temperature, int | float)
        or not 0 <= temperature <= 2
    ):
        p.fail(("generation", "temperature"), "Must be a number between 0 and 2.", "invalid")
        temperature = None

    limits = p.obj(top.get("limits", {}), ("limits",), {"max_attempts", "max_cost_usd"})
    max_attempts = DEFAULT_AGENT_ATTEMPTS
    if "max_attempts" in limits:
        max_attempts = (
            p.int_in(
                limits["max_attempts"],
                ("limits", "max_attempts"),
                1,
                min(MAX_AGENT_ATTEMPTS, policy.max_attempts),
            )
            or DEFAULT_AGENT_ATTEMPTS
        )
    max_attempts = min(max_attempts, policy.max_attempts)
    max_cost_micros = None
    if "max_cost_usd" in limits:
        raw_cost = limits["max_cost_usd"]
        try:
            if not isinstance(raw_cost, str):
                raise ValueError
            max_cost_micros = usd_to_micros(raw_cost)
            if max_cost_micros <= 0:
                raise ValueError
        except ValueError:
            p.fail(
                ("limits", "max_cost_usd"),
                "Must be a positive decimal string with at most 6 decimals.",
                "invalid",
            )
            max_cost_micros = None
        if (
            max_cost_micros is not None
            and policy.max_cost_micros is not None
            and max_cost_micros > policy.max_cost_micros
        ):
            p.fail(("limits", "max_cost_usd"), "Exceeds the server's per-execution cap.", "limit")

    if p.issues or model is None or max_output_tokens is None:
        if not p.issues:
            p.fail((), "The LLM configuration is invalid.", "invalid")
        raise InvalidAgentConfigurationError(details=p.issues)
    return LlmAgentConfig(
        model=model,
        fallbacks=tuple(fallbacks),
        instructions=instructions,
        strict_output=mode == "strict",
        max_output_tokens=max_output_tokens,
        temperature=float(temperature) if temperature is not None else None,
        max_attempts=max_attempts,
        max_cost_micros=max_cost_micros,
        prompt=prompt_ref,
    )
