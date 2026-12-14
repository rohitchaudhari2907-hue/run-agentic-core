"""Tool Registry domain (M5): tools, numbered versions, pins and invocation records.

Lifecycle, optimistic revisions and paging are shared (:mod:`run_agentic.domain.lifecycle`)
(as for agents and prompts). A tool configuration never contains a URL, host, header value or
secret (ADR-0019): a binding only *names* something registered or configured by the operator.

Invocation records carry identifiers, sizes, timings and fixed codes only. There is deliberately
no field that could hold an argument, a result or a message.
"""

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal, Protocol
from uuid import UUID

from run_agentic.domain.credential_text import looks_like_credential
from run_agentic.domain.errors import (
    ErrorIssue,
    InvalidQueryError,
    InvalidToolConfigurationError,
    VersionImmutableError,
)
from run_agentic.domain.json_types import (
    JsonObject,
    JsonValue,
    JsonValueError,
    contains_nul,
    freeze_json_object,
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

TOOL_KEY_PATTERN: Final = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
PYTHON_TOOL_KEY_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
TOOL_CONFIG_SCHEMA_VERSION: Final = 1
MAX_NAME_LENGTH: Final = 100
MAX_DESCRIPTION_LENGTH: Final = 1000
MAX_TOOL_TIMEOUT_SECONDS: Final = 300.0


REST_METHODS: Final = ("GET", "POST", "PUT", "PATCH", "DELETE")
REST_QUERY_METHODS: Final = ("GET", "DELETE")
_CONNECTION_NAME: Final = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
_MCP_TOOL_NAME = re.compile(r"[A-Za-z0-9_.\-/]{1,128}")
_PATH_PARAMETER: Final = re.compile(r"\{([A-Za-z_][A-Za-z0-9_-]{0,63})\}")
_PATH_LITERAL: Final = re.compile(r"[A-Za-z0-9._~-]+")
_SCALAR_TYPES: Final = ("string", "integer", "number", "boolean")


class ToolKind(StrEnum):
    PYTHON = "python"
    REST = "rest"
    MCP = "mcp"


class SideEffect(StrEnum):
    NONE = "none"
    READ = "read"
    WRITE = "write"


@dataclass(frozen=True, slots=True)
class ToolConfig:
    """Immutable tool configuration. Schema *validity* is checked by the application layer."""

    display_name: str
    description: str
    input_schema: JsonObject
    output_schema: JsonObject
    side_effect: SideEffect
    binding: JsonObject
    requires_approval: bool = False
    timeout_seconds: float | None = None
    config_schema_version: int = TOOL_CONFIG_SCHEMA_VERSION

    def __post_init__(self) -> None:
        issues: list[ErrorIssue] = []

        def add(loc: tuple[str | int, ...], msg: str, kind: str) -> None:
            issues.append(ErrorIssue(loc, msg, kind))

        name = self.display_name.strip() if isinstance(self.display_name, str) else ""
        if not 1 <= len(name) <= MAX_NAME_LENGTH:
            add(("display_name",), f"Must be 1 to {MAX_NAME_LENGTH} characters.", "string_length")
        if not isinstance(self.description, str) or len(self.description) > MAX_DESCRIPTION_LENGTH:
            add(
                ("description",),
                f"Must be at most {MAX_DESCRIPTION_LENGTH} characters.",
                "string_length",
            )
        for field_name, text in (("display_name", name), ("description", self.description)):
            if not isinstance(text, str):
                continue
            if "\x00" in text:
                add((field_name,), "Must not contain the NUL character (U+0000).", "value_error")
            elif looks_like_credential(text):
                add((field_name,), "Must not contain credentials.", "credential_detected")
        for field_name in ("input_schema", "output_schema", "binding"):
            try:
                object.__setattr__(self, field_name, freeze_json_object(getattr(self, field_name)))
            except JsonValueError:
                add((field_name,), "Must be a JSON object within the size limits.", "invalid")
                continue
            if contains_nul(getattr(self, field_name)):
                add((field_name,), "Must not contain the NUL character (U+0000).", "value_error")
        if isinstance(self.input_schema, Mapping) and self.input_schema.get("type") != "object":
            add(("input_schema", "type"), "Tool arguments are an object.", "invalid")
        timeout = self.timeout_seconds
        if timeout is not None and not (
            isinstance(timeout, int | float)
            and not isinstance(timeout, bool)
            and math.isfinite(timeout)
            and 0 < timeout <= MAX_TOOL_TIMEOUT_SECONDS
        ):
            add(
                ("timeout_seconds",),
                f"Must be greater than 0 and at most {MAX_TOOL_TIMEOUT_SECONDS:g}.",
                "limit",
            )
        if issues:
            raise InvalidToolConfigurationError(details=issues)
        object.__setattr__(self, "display_name", name)


def path_parameter(segment: str) -> str | None:
    """The argument name if a path segment is exactly one ``{name}``, else ``None``."""
    match = _PATH_PARAMETER.fullmatch(segment)
    return None if match is None else match.group(1)


def binding_issues(
    kind: ToolKind, binding: Mapping[str, object], input_schema: Mapping[str, object] | None = None
) -> list[ErrorIssue]:
    """Shape of a binding for ``kind``. Whether the named target exists is checked at publish."""
    if kind is ToolKind.PYTHON:
        return _python_binding_issues(binding)
    if kind is ToolKind.REST:
        return _rest_binding_issues(binding, input_schema or {})
    return _mcp_binding_issues(binding)


def _mcp_binding_issues(binding: Mapping[str, object]) -> list[ErrorIssue]:
    """A named connection and the remote tool's name: never a URL or a command."""
    if set(binding) != {"connection", "tool"}:
        return [ErrorIssue(("binding",), "Expected exactly connection and tool.", "invalid")]
    issues: list[ErrorIssue] = []
    connection, tool = binding["connection"], binding["tool"]
    if not isinstance(connection, str) or not _CONNECTION_NAME.fullmatch(connection):
        issues.append(ErrorIssue(("binding", "connection"), "Invalid connection name.", "pattern"))
    if not isinstance(tool, str) or not _MCP_TOOL_NAME.fullmatch(tool):
        issues.append(ErrorIssue(("binding", "tool"), "Invalid remote tool name.", "pattern"))
    return issues


def _python_binding_issues(binding: Mapping[str, object]) -> list[ErrorIssue]:
    handler = binding.get("handler")
    if set(binding) != {"handler"} or not isinstance(handler, str):
        return [ErrorIssue(("binding",), "Expected exactly {'handler': <key>}.", "invalid")]
    if not PYTHON_TOOL_KEY_PATTERN.fullmatch(handler):
        return [ErrorIssue(("binding", "handler"), "Invalid handler key.", "pattern")]
    return []


def _rest_binding_issues(
    binding: Mapping[str, object], input_schema: Mapping[str, object]
) -> list[ErrorIssue]:
    """A named connection, a method and a relative path: never a URL, host or header."""
    if set(binding) != {"connection", "method", "path"}:
        return [
            ErrorIssue(("binding",), "Expected exactly connection, method and path.", "invalid")
        ]
    issues: list[ErrorIssue] = []

    def add(loc: tuple[str | int, ...], msg: str, code: str) -> None:
        issues.append(ErrorIssue(loc, msg, code))

    connection, method, path = binding["connection"], binding["method"], binding["path"]
    if not isinstance(connection, str) or not _CONNECTION_NAME.fullmatch(connection):
        add(("binding", "connection"), "Invalid connection name.", "pattern")
    if method not in REST_METHODS:
        add(("binding", "method"), "Must be GET, POST, PUT, PATCH or DELETE.", "invalid")
    parameters = _path_parameters(path)
    if parameters is None:
        add(
            ("binding", "path"),
            "A relative path of literal or {name} segments, starting with '/'.",
            "pattern",
        )
    if input_schema.get("additionalProperties") is not False:
        add(
            ("input_schema", "additionalProperties"),
            "Must be false: only declared arguments are sent.",
            "invalid",
        )
    properties = input_schema.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    required = input_schema.get("required")
    required_names = set(required) if isinstance(required, list | tuple) else set()

    def scalar(name: str) -> bool:
        field_schema = properties.get(name)
        return isinstance(field_schema, Mapping) and field_schema.get("type") in _SCALAR_TYPES

    if any(not scalar(name) or name not in required_names for name in parameters or ()):
        add(
            ("binding", "path"),
            "Each {name} needs a required scalar input property.",
            "path_parameter",
        )
    if method in REST_QUERY_METHODS and not all(scalar(name) for name in properties):
        add(
            ("input_schema", "properties"),
            "GET and DELETE send a query string: every property must be scalar.",
            "invalid",
        )
    return issues


def _path_parameters(path: object) -> list[str] | None:
    """The ``{name}`` parts of a path template, or ``None`` if the template is not acceptable."""
    if not isinstance(path, str) or not 1 < len(path) <= 512 or not path.startswith("/"):
        return None
    segments = path[1:].split("/")
    names: list[str] = []
    for index, segment in enumerate(segments):
        name = path_parameter(segment)
        if name is not None:
            names.append(name)
        elif segment == "" and index == len(segments) - 1:
            continue  # a trailing slash
        elif segment in (".", "..") or not _PATH_LITERAL.fullmatch(segment):
            return None
    return names


@dataclass(frozen=True, slots=True)
class ToolRef:
    """An exact pin of a tool version (ADR-0018). There is no ``latest``."""

    key: str
    version: int


@dataclass(frozen=True, slots=True)
class ToolResult:
    """A schema-validated tool answer. Still untrusted data: never instructions or config."""

    data: JsonValue
    trust: Literal["untrusted"] = "untrusted"


class ToolCaller(Protocol):
    """What a Python agent handler may do with tools: call the ones its version pins."""

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> ToolResult: ...

    def close(self) -> None:
        """Accept no further call. One already dispatched may still finish."""


@dataclass(frozen=True, slots=True)
class Tool:
    """Stable tool identity: UUID, immutable unique key and immutable kind."""

    tool_id: UUID
    key: str
    kind: ToolKind
    created_at: datetime
    updated_at: datetime
    revision: int = 1
    last_version_number: int = 0
    archived_at: datetime | None = None

    def __post_init__(self) -> None:
        if not TOOL_KEY_PATTERN.fullmatch(self.key):
            raise InvalidToolConfigurationError(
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
class ToolVersion:
    """One numbered version. Only DRAFT versions may change their configuration."""

    version_id: UUID
    tool_id: UUID
    number: int
    status: AgentLifecycleStatus
    config: ToolConfig
    created_at: datetime
    updated_at: datetime
    revision: int = 1
    published_at: datetime | None = None
    archived_at: datetime | None = None
    contract_hash: str | None = None
    """What an MCP server advertised when this version was published (SHA-256)."""

    def __post_init__(self) -> None:
        require_utc(self.created_at, "created_at")
        require_utc(self.updated_at, "updated_at")

    def with_config(self, config: ToolConfig, now: datetime) -> "ToolVersion":
        if self.status is not AgentLifecycleStatus.DRAFT:
            raise VersionImmutableError
        return replace(self, config=config, updated_at=now, revision=self.revision + 1)

    def transition(self, target: AgentLifecycleStatus, now: datetime) -> "ToolVersion":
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
class ToolSnapshot:
    """A consistent view of a tool and all its versions (ascending by number)."""

    tool: Tool
    versions: tuple[ToolVersion, ...]


def derive_tool_status(tool: Tool, versions: Iterable[ToolVersion]) -> AgentLifecycleStatus:
    """ARCHIVED if archived; PUBLISHED if a published version exists; otherwise DRAFT."""
    if tool.is_archived:
        return AgentLifecycleStatus.ARCHIVED
    if any(v.status is AgentLifecycleStatus.PUBLISHED for v in versions):
        return AgentLifecycleStatus.PUBLISHED
    return AgentLifecycleStatus.DRAFT


@dataclass(frozen=True, slots=True)
class ToolSummary:
    """Listing projection. Display fields come from the highest published version, or from the
    latest version when none is published."""

    tool: Tool
    status: AgentLifecycleStatus
    default_version: int | None
    latest_version: int
    display_name: str
    description: str


def summarize_tool(snapshot: ToolSnapshot) -> ToolSummary:
    versions = snapshot.versions
    published = [v for v in versions if v.status is AgentLifecycleStatus.PUBLISHED]
    default = max(published, key=lambda v: v.number) if published else None
    shown = default or max(versions, key=lambda v: v.number)
    return ToolSummary(
        tool=snapshot.tool,
        status=derive_tool_status(snapshot.tool, versions),
        default_version=(None if snapshot.tool.is_archived or default is None else default.number),
        latest_version=max(v.number for v in versions),
        display_name=shown.config.display_name,
        description=shown.config.description,
    )


@dataclass(frozen=True, slots=True)
class ToolQuery:
    """Filter, sort and pagination. Sorting is always tie-broken by ``tool_id``."""

    text: str | None = None
    status: AgentLifecycleStatus | None = None
    key: str | None = None
    kind: ToolKind | None = None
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


def query_tool_summaries(summaries: Iterable[ToolSummary], query: ToolQuery) -> Page[ToolSummary]:
    """Reference filter/sort/paginate implementation shared by in-memory adapters.

    ``text`` is a case-insensitive substring match over key, display name and description.
    """
    needle = fold_for_search(query.text) if query.text else None

    def matches(item: ToolSummary) -> bool:
        return (
            (query.status is None or item.status is query.status)
            and (query.key is None or item.tool.key == query.key)
            and (query.kind is None or item.tool.kind is query.kind)
            and (
                needle is None
                or needle in fold_for_search(item.tool.key)
                or needle in fold_for_search(item.display_name)
                or needle in fold_for_search(item.description)
            )
        )

    descending = query.sort.startswith("-")
    field_name = query.sort.lstrip("-")

    def sort_key(item: ToolSummary) -> tuple[object, str]:
        return (getattr(item.tool, field_name), str(item.tool.tool_id))

    selected = sorted((s for s in summaries if matches(s)), key=sort_key, reverse=descending)
    page = selected[query.offset : query.offset + query.limit]
    return Page(items=tuple(page), total=len(selected), limit=query.limit, offset=query.offset)


# --- invocation records -------------------------------------------------------------------


class InvocationOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    OUTPUT_INVALID = "output_invalid"
    REJECTED = "rejected"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NOT_DISPATCHED = "not_dispatched"


@dataclass(frozen=True, slots=True)
class ToolInvocationRecord:
    """One ``invoke`` call. ``outcome is None`` means *in flight* (announced, not yet resolved).

    ``tool_version``, ``tool_version_id``, ``kind`` and ``side_effect`` are ``None`` when the
    call was denied before the pinned version was known.
    """

    execution_id: str
    sequence: int
    tool_key: str
    announced_at: datetime
    tool_version: int | None = None
    tool_version_id: UUID | None = None
    kind: ToolKind | None = None
    side_effect: SideEffect | None = None
    outcome: InvocationOutcome | None = None
    dispatched: bool = False
    error_code: str | None = None
    resolved_at: datetime | None = None
    duration_ms: float | None = None
    argument_bytes: int | None = None
    result_bytes: int | None = None

    def __post_init__(self) -> None:
        require_utc(self.announced_at, "announced_at")
        if (self.outcome is None) != (self.resolved_at is None):
            msg = "An outcome and its resolution time are set together."
            raise ValueError(msg)
        if self.outcome is InvocationOutcome.NOT_DISPATCHED and self.dispatched:
            msg = "A not_dispatched invocation cannot be dispatched."
            raise ValueError(msg)

    @property
    def in_flight(self) -> bool:
        return self.outcome is None

    def ensure_announcement(self) -> None:
        """What may be stored before dispatch: in flight, possibly sent, exact version named."""
        named = (self.tool_version, self.tool_version_id, self.kind, self.side_effect)
        if not self.in_flight or not self.dispatched or any(value is None for value in named):
            msg = "An announcement is in flight, dispatched and names the version it calls."
            raise ValueError(msg)


def close_unresolved_call(record: ToolInvocationRecord, now: datetime) -> ToolInvocationRecord:
    """An announced call nobody resolved: it may have reached the tool, and is never replayed."""
    return replace(
        record,
        outcome=InvocationOutcome.OUTCOME_UNKNOWN,
        dispatched=True,
        error_code="TOOL_OUTCOME_UNKNOWN",
        resolved_at=now,
    )
