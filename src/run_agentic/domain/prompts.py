"""Prompt registry domain: versioned prompt templates and their strict rendering (M5).

A prompt has a stable identity (:class:`Prompt`) and numbered :class:`PromptVersion` objects with
the same lifecycle and optimistic-revision rules as agent versions. A version holds an immutable
:class:`PromptConfig`: a system template, an optional user template and declared variables.

Template language (specification 005, section 4.1): literal text plus ``{{name}}`` placeholders and
nothing else - no expressions, filters, loops, includes or attribute access. Rendering is a single
pass: a supplied value is inserted verbatim and is never scanned again, so a value that contains
``{{other}}`` stays literal. A literal ``{{`` cannot be written in a template.

Safety: error details name only declared variable names and fixed vocabulary; they never contain
template text, submitted values or rendered output (``ErrorIssue`` contract). Logs written by the
callers follow the same rule.
"""

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID

from run_agentic.domain.credential_text import looks_like_credential
from run_agentic.domain.errors import (
    ErrorIssue,
    InvalidPromptConfigurationError,
    InvalidQueryError,
    PromptRenderTooLargeError,
    PromptVariableInvalidError,
    VersionImmutableError,
)
from run_agentic.domain.lifecycle import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    SORT_FIELDS,
    AgentLifecycleStatus,
    Page,
    ensure_transition_allowed,
    fold_for_search,
    require_utc,
)

PROMPT_KEY_PATTERN: Final = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
VARIABLE_NAME_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
PROMPT_CONFIG_SCHEMA_VERSION: Final = 1
MAX_DISPLAY_NAME_LENGTH: Final = 100
MAX_DESCRIPTION_LENGTH: Final = 1000
MAX_TEMPLATE_CHARS: Final = 8000
MAX_VARIABLES: Final = 32
DEFAULT_MAX_RENDERED_CHARS: Final = 8000
MAX_RENDERED_CHARS_LIMIT: Final = 32_000


class VariableType(StrEnum):
    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"


type ScalarValue = str | int | float | bool


@dataclass(frozen=True, slots=True)
class PromptRef:
    """An exact pin: ``key`` and ``version`` of a prompt, plus the constants bound to its
    declared variables. Part of an immutable agent version (ADR-0018); there is no ``latest``."""

    key: str
    version: int
    variables: Mapping[str, ScalarValue] = field(default_factory=lambda: MappingProxyType({}))


# --- template parsing and rendering -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Literal:
    text: str


@dataclass(frozen=True, slots=True)
class _Placeholder:
    name: str


type _Segment = _Literal | _Placeholder

_PLACEHOLDER_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")


class TemplateSyntaxError(ValueError):
    """The template has a malformed placeholder. Carries no template text."""


def parse_template(text: str) -> tuple[_Segment, ...]:
    """Split ``text`` into literals and ``{{name}}`` placeholders.

    Strict: every ``{{`` must start a well-formed placeholder (a valid variable name followed by
    ``}}``); anything else, including ``{{{name}}}``, an empty or unterminated placeholder and
    spaces inside the braces, raises :class:`TemplateSyntaxError`. A lone ``}}`` is ordinary text.
    """
    segments: list[_Segment] = []
    position = 0
    while True:
        start = text.find("{{", position)
        if start == -1:
            break
        match = _PLACEHOLDER_NAME.match(text, start + 2)
        if match is None or not text.startswith("}}", match.end()):
            raise TemplateSyntaxError
        if start > position:
            segments.append(_Literal(text[position:start]))
        segments.append(_Placeholder(match.group()))
        position = match.end() + 2
    if position < len(text):
        segments.append(_Literal(text[position:]))
    return tuple(segments)


def placeholder_names(text: str) -> tuple[str, ...]:
    """Distinct placeholder names in first-use order. Raises :class:`TemplateSyntaxError`."""
    seen: dict[str, None] = {}
    for segment in parse_template(text):
        if isinstance(segment, _Placeholder):
            seen.setdefault(segment.name)
    return tuple(seen)


def render_text(text: str, values: Mapping[str, str]) -> str:
    """Single-pass substitution of already-rendered string values (no rescanning)."""
    return "".join(
        values[segment.name] if isinstance(segment, _Placeholder) else segment.text
        for segment in parse_template(text)
    )


# --- configuration ------------------------------------------------------------------------


def _is_scalar_of(value: object, kind: VariableType) -> bool:
    if kind is VariableType.STRING:
        return isinstance(value, str)
    if kind is VariableType.BOOLEAN:
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if kind is VariableType.INTEGER:
        return isinstance(value, int)
    return isinstance(value, int | float) and math.isfinite(value)


def _format_value(value: ScalarValue) -> str:
    """Canonical text of a validated scalar."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


@dataclass(frozen=True, slots=True)
class PromptVariable:
    """A declared template variable. ``default`` is allowed only when not ``required``."""

    name: str
    type: VariableType = VariableType.STRING
    required: bool = True
    default: ScalarValue | None = None
    max_length: int | None = None


def _config_issues(config: "PromptConfig") -> list[ErrorIssue]:
    issues: list[ErrorIssue] = []

    def add(loc: tuple[str | int, ...], msg: str, kind: str) -> None:
        issues.append(ErrorIssue(loc, msg, kind))

    name = config.display_name.strip() if isinstance(config.display_name, str) else ""
    if not name or len(name) > MAX_DISPLAY_NAME_LENGTH:
        add(
            ("display_name",),
            f"Must be 1 to {MAX_DISPLAY_NAME_LENGTH} characters.",
            "string_length",
        )
    if not isinstance(config.description, str) or len(config.description) > MAX_DESCRIPTION_LENGTH:
        add(
            ("description",),
            f"Must be at most {MAX_DESCRIPTION_LENGTH} characters.",
            "string_length",
        )
    if "\x00" in name or (isinstance(config.description, str) and "\x00" in config.description):
        add(("display_name",), "Must not contain the NUL character (U+0000).", "value_error")

    if len(config.variables) > MAX_VARIABLES:
        add(("variables",), f"At most {MAX_VARIABLES} variables are allowed.", "limit")

    declared: dict[str, int] = {}
    for index, variable in enumerate(config.variables[:MAX_VARIABLES]):
        loc = ("variables", index)
        if not isinstance(variable.name, str) or not VARIABLE_NAME_PATTERN.fullmatch(variable.name):
            add((*loc, "name"), "Must match ^[a-z][a-z0-9_]{0,31}$.", "pattern")
            continue
        if variable.name in declared:
            add((*loc, "name"), "Variable names must be unique.", "duplicate")
            continue
        declared[variable.name] = index
        if variable.max_length is not None and not (
            isinstance(variable.max_length, int)
            and not isinstance(variable.max_length, bool)
            and 1 <= variable.max_length <= MAX_RENDERED_CHARS_LIMIT
        ):
            add((*loc, "max_length"), f"Must be between 1 and {MAX_RENDERED_CHARS_LIMIT}.", "limit")
        if variable.max_length is not None and variable.type is not VariableType.STRING:
            add((*loc, "max_length"), "Only string variables have a maximum length.", "invalid")
        if variable.required and variable.default is not None:
            add((*loc, "default"), "A required variable cannot have a default.", "invalid")
        elif not variable.required and variable.default is None:
            add((*loc, "default"), "An optional variable needs a default.", "missing")
        elif variable.default is not None:
            if not _is_scalar_of(variable.default, variable.type):
                add((*loc, "default"), f"Must be of type {variable.type.value}.", "type_error")
            elif isinstance(variable.default, str):
                if "\x00" in variable.default:
                    add(
                        (*loc, "default"),
                        "Must not contain the NUL character (U+0000).",
                        "value_error",
                    )
                elif looks_like_credential(variable.default):
                    add((*loc, "default"), "Must not contain credentials.", "credential_detected")
                elif (
                    variable.max_length is not None and len(variable.default) > variable.max_length
                ):
                    add((*loc, "default"), "Exceeds the variable's maximum length.", "limit")

    used: set[str] = set()
    for field_name, text in (("system", config.system), ("user_template", config.user_template)):
        if text is None:
            continue
        if not isinstance(text, str) or not text.strip():
            add((field_name,), "Non-empty text is required.", "invalid")
            continue
        if len(text) > MAX_TEMPLATE_CHARS:
            add((field_name,), f"Must be at most {MAX_TEMPLATE_CHARS} characters.", "limit")
            continue
        if "\x00" in text:
            add((field_name,), "Must not contain the NUL character (U+0000).", "value_error")
            continue
        if looks_like_credential(text):
            add(
                (field_name,),
                "Must not contain credentials; configure secrets on the server.",
                "credential_detected",
            )
            continue
        try:
            names = placeholder_names(text)
        except TemplateSyntaxError:
            add((field_name,), "A placeholder is malformed; use {{name}}.", "malformed_placeholder")
            continue
        for placeholder in names:
            if placeholder not in declared:
                add(
                    (field_name,),
                    "A placeholder refers to an undeclared variable.",
                    "undeclared_variable",
                )
                break
        used.update(names)
    if not isinstance(config.system, str):
        add(("system",), "Non-empty text is required.", "invalid")
    elif not issues:
        for variable_name, index in declared.items():
            if variable_name not in used:
                add(
                    ("variables", index, "name"),
                    "The variable is never used in a template.",
                    "unused_variable",
                )
    return issues


@dataclass(frozen=True, slots=True)
class PromptConfig:
    """Immutable, validated prompt configuration. Every problem is reported at once."""

    display_name: str
    description: str
    system: str
    variables: tuple[PromptVariable, ...] = ()
    user_template: str | None = None
    config_schema_version: int = PROMPT_CONFIG_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "variables", tuple(self.variables))
        issues = _config_issues(self)
        if issues:
            raise InvalidPromptConfigurationError(details=issues)
        object.__setattr__(self, "display_name", self.display_name.strip())


# --- rendering ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RenderedPrompt:
    """The text produced by a render. Confidential: never log or persist it."""

    system: str
    user_text: str | None
    variables_used: tuple[str, ...]


def system_variable_names(config: PromptConfig) -> frozenset[str]:
    """Variables the system template uses. Agents bind these to constants only."""
    return frozenset(placeholder_names(config.system))


def input_variable_names(config: PromptConfig) -> tuple[str, ...]:
    """Variables used by the user template only, in declaration order. Agents bind these from
    execution input. A name the system template also uses is a system variable."""
    if config.user_template is None:
        return ()
    in_user = set(placeholder_names(config.user_template)) - system_variable_names(config)
    return tuple(v.name for v in config.variables if v.name in in_user)


def resolve_variable_values(
    config: PromptConfig,
    supplied: Mapping[str, object],
    *,
    names: frozenset[str] | None = None,
) -> dict[str, str]:
    """Validate ``supplied`` against the declared variables; return canonical text per variable.

    Raises ``PromptVariableInvalidError`` listing every problem. Locations are fixed vocabulary
    and declared variable names only; a supplied name that is not declared is reported at its
    parent location because the name itself is submitted data.
    """
    issues: list[ErrorIssue] = []
    declared = {
        variable.name: variable
        for variable in config.variables
        if names is None or variable.name in names
    }
    if any(name not in declared for name in supplied):
        issues.append(
            ErrorIssue(("variables",), "Unknown variables are not allowed.", "extra_forbidden")
        )
    resolved: dict[str, str] = {}
    for variable in declared.values():
        loc = ("variables", variable.name)
        if variable.name not in supplied:
            if variable.required:
                issues.append(ErrorIssue(loc, "Field required.", "missing"))
            elif variable.default is not None:
                resolved[variable.name] = _format_value(variable.default)
            continue
        value = supplied[variable.name]
        if not _is_scalar_of(value, variable.type):
            issues.append(ErrorIssue(loc, f"Must be of type {variable.type.value}.", "type_error"))
            continue
        assert isinstance(value, str | int | float | bool)  # noqa: S101 - narrowed by the check
        if isinstance(value, str):
            if "\x00" in value:
                issues.append(
                    ErrorIssue(loc, "Must not contain the NUL character (U+0000).", "value_error")
                )
                continue
            if variable.max_length is not None and len(value) > variable.max_length:
                issues.append(ErrorIssue(loc, "Exceeds the variable's maximum length.", "limit"))
                continue
        resolved[variable.name] = _format_value(value)
    if issues:
        raise PromptVariableInvalidError(details=issues)
    return resolved


def render_prompt(
    config: PromptConfig,
    supplied: Mapping[str, object],
    *,
    max_chars: int = DEFAULT_MAX_RENDERED_CHARS,
) -> RenderedPrompt:
    """Render the system (and user) template with ``supplied`` values.

    ``max_chars`` bounds each rendered text: a text of exactly ``max_chars`` characters is allowed,
    one character more raises ``PromptRenderTooLargeError``.
    """
    values = resolve_variable_values(config, supplied)
    system = render_text(config.system, values)
    user_text = render_text(config.user_template, values) if config.user_template else None
    for text in (system, user_text):
        if text is not None and len(text) > max_chars:
            raise PromptRenderTooLargeError
    in_templates = set(placeholder_names(config.system))
    if config.user_template is not None:
        in_templates.update(placeholder_names(config.user_template))
    used = tuple(name for name in values if name in in_templates)
    return RenderedPrompt(system=system, user_text=user_text, variables_used=used)


# --- identity, versions, queries ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Prompt:
    """Stable prompt identity: UUID and an immutable, unique key."""

    prompt_id: UUID
    key: str
    created_at: datetime
    updated_at: datetime
    revision: int = 1
    last_version_number: int = 0
    archived_at: datetime | None = None

    def __post_init__(self) -> None:
        if not PROMPT_KEY_PATTERN.fullmatch(self.key):
            raise InvalidPromptConfigurationError(
                details=[
                    ErrorIssue(
                        ("key",), "Must match ^[a-z][a-z0-9-]{1,62}$ (lowercase slug).", "pattern"
                    )
                ]
            )
        require_utc(self.created_at, "created_at")
        require_utc(self.updated_at, "updated_at")
        if self.archived_at is not None:
            require_utc(self.archived_at, "archived_at")

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None


@dataclass(frozen=True, slots=True)
class PromptVersion:
    """One numbered version. Only DRAFT versions may change their configuration."""

    version_id: UUID
    prompt_id: UUID
    number: int
    status: AgentLifecycleStatus
    config: PromptConfig
    created_at: datetime
    updated_at: datetime
    revision: int = 1
    published_at: datetime | None = None
    archived_at: datetime | None = None

    def __post_init__(self) -> None:
        require_utc(self.created_at, "created_at")
        require_utc(self.updated_at, "updated_at")

    def with_config(self, config: PromptConfig, now: datetime) -> "PromptVersion":
        if self.status is not AgentLifecycleStatus.DRAFT:
            raise VersionImmutableError
        return replace(self, config=config, updated_at=now, revision=self.revision + 1)

    def transition(self, target: AgentLifecycleStatus, now: datetime) -> "PromptVersion":
        ensure_transition_allowed(self.status, target)
        return replace(
            self,
            status=target,
            updated_at=now,
            revision=self.revision + 1,
            published_at=now if target is AgentLifecycleStatus.PUBLISHED else self.published_at,
            archived_at=now if target is AgentLifecycleStatus.ARCHIVED else self.archived_at,
        )


@dataclass(frozen=True, slots=True)
class PromptSnapshot:
    """A consistent view of a prompt and all its versions (ascending by number)."""

    prompt: Prompt
    versions: tuple[PromptVersion, ...]


def derive_prompt_status(prompt: Prompt, versions: Iterable[PromptVersion]) -> AgentLifecycleStatus:
    """ARCHIVED if archived; PUBLISHED if a published version exists; otherwise DRAFT."""
    if prompt.is_archived:
        return AgentLifecycleStatus.ARCHIVED
    if any(v.status is AgentLifecycleStatus.PUBLISHED for v in versions):
        return AgentLifecycleStatus.PUBLISHED
    return AgentLifecycleStatus.DRAFT


@dataclass(frozen=True, slots=True)
class PromptSummary:
    """Listing projection. Display fields come from the highest published version, or from the
    latest version when none is published."""

    prompt: Prompt
    status: AgentLifecycleStatus
    default_version: int | None
    latest_version: int
    display_name: str
    description: str


def summarize_prompt(snapshot: PromptSnapshot) -> PromptSummary:
    versions = snapshot.versions
    published = [v for v in versions if v.status is AgentLifecycleStatus.PUBLISHED]
    default = max(published, key=lambda v: v.number) if published else None
    shown = default or max(versions, key=lambda v: v.number)
    return PromptSummary(
        prompt=snapshot.prompt,
        status=derive_prompt_status(snapshot.prompt, versions),
        default_version=(
            None if snapshot.prompt.is_archived or default is None else default.number
        ),
        latest_version=max(v.number for v in versions),
        display_name=shown.config.display_name,
        description=shown.config.description,
    )


@dataclass(frozen=True, slots=True)
class PromptQuery:
    """Filter, sort and pagination. Sorting is always tie-broken by ``prompt_id``."""

    text: str | None = None
    status: AgentLifecycleStatus | None = None
    key: str | None = None
    sort: str = "key"
    limit: int = DEFAULT_PAGE_SIZE
    offset: int = 0

    def __post_init__(self) -> None:
        if self.sort not in SORT_FIELDS:
            raise InvalidQueryError("Unsupported sort value.")
        if not 1 <= self.limit <= MAX_PAGE_SIZE:
            raise InvalidQueryError(f"limit must be between 1 and {MAX_PAGE_SIZE}.")
        if self.offset < 0:
            raise InvalidQueryError("offset must not be negative.")


def query_prompt_summaries(
    summaries: Iterable[PromptSummary], query: PromptQuery
) -> Page[PromptSummary]:
    """Reference filter/sort/paginate implementation shared by in-memory adapters.

    ``text`` is a case-insensitive substring match over key, display name and description.
    """
    needle = fold_for_search(query.text) if query.text else None

    def matches(item: PromptSummary) -> bool:
        return (
            (query.status is None or item.status is query.status)
            and (query.key is None or item.prompt.key == query.key)
            and (
                needle is None
                or needle in fold_for_search(item.prompt.key)
                or needle in fold_for_search(item.display_name)
                or needle in fold_for_search(item.description)
            )
        )

    descending = query.sort.startswith("-")
    field_name = query.sort.lstrip("-")

    def sort_key(item: PromptSummary) -> tuple[object, str]:
        return (getattr(item.prompt, field_name), str(item.prompt.prompt_id))

    selected = sorted((s for s in summaries if matches(s)), key=sort_key, reverse=descending)
    page = selected[query.offset : query.offset + query.limit]
    return Page(items=tuple(page), total=len(selected), limit=query.limit, offset=query.offset)
