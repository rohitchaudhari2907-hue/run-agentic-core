"""Agent identity, versioned configuration and lifecycle rules (pure domain, standard library).

Terminology
-----------
* **Agent** - stable identity: ``agent_id`` (UUID) and an immutable unique ``key``. ``runtime_type``
  and ``role`` are fixed for the lifetime of the agent (ADR-0007).
* **AgentVersion** - one numbered, immutable-once-published snapshot of an :class:`AgentConfig`.
  ``number`` is a per-agent monotonically increasing integer and is unrelated to the framework
  release version.
* **Revision** - an optimistic-concurrency counter. ``AgentVersion.revision`` changes on every
  mutation of that version; ``Agent.revision`` changes whenever the set of versions or any
  version's lifecycle status changes (not on draft content edits) and when the agent is archived.

All objects are frozen dataclasses holding deeply frozen JSON, so they can be stored and shared
without defensive copies. Lifecycle transitions are pure functions returning new objects.
"""

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from run_agentic.domain.agents import AgentDefinition
from run_agentic.domain.errors import (
    AgentArchivedError,
    AgentNotExecutableError,
    AgentVersionNotFoundError,
    ErrorIssue,
    InvalidAgentConfigurationError,
    InvalidQueryError,
    VersionImmutableError,
    VersionNotExecutableError,
)
from run_agentic.domain.json_types import (
    JsonObject,
    JsonValueError,
    contains_nul,
    freeze_json_object,
)

# The lifecycle and paging primitives moved to ``domain.lifecycle`` (shared with prompts, M5).
# They are re-exported here so existing imports keep working.
from run_agentic.domain.lifecycle import (  # noqa: F401
    ALLOWED_TRANSITIONS,
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    SORT_FIELDS,
    AgentLifecycleStatus,
    Page,
    ensure_transition_allowed,
    fold_for_search,
    utc_now,
)
from run_agentic.domain.lifecycle import require_utc as _require_utc
from run_agentic.domain.tools import TOOL_KEY_PATTERN, ToolRef

AGENT_KEY_PATTERN: Final = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
RUNTIME_TYPE_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
CONFIG_SCHEMA_VERSION: Final = 1
TOOLS_CONFIG_SCHEMA_VERSION: Final = 2
"""Written only when a configuration pins tools, so others stay readable by v0.4.0."""
DELEGATES_CONFIG_SCHEMA_VERSION: Final = 3
"""Written only when a configuration pins delegates, so others stay readable by v0.5.0."""
MAX_TOOL_PINS: Final = 16
MAX_DELEGATE_PINS: Final = 16
MAX_DISPLAY_NAME_LENGTH: Final = 100
MAX_DESCRIPTION_LENGTH: Final = 1000


class AgentRole(StrEnum):
    """Orchestration role. A supervisor delegates to specialists or other supervisors."""

    STANDALONE = "standalone"
    SUPERVISOR = "supervisor"
    SPECIALIST = "specialist"


def _config_error(
    loc: tuple[str | int, ...], msg: str, kind: str
) -> InvalidAgentConfigurationError:
    return InvalidAgentConfigurationError(details=[ErrorIssue(loc=loc, msg=msg, type=kind)])


def _freeze_field(name: str, value: object) -> JsonObject:
    try:
        frozen = freeze_json_object(value)
    except JsonValueError as exc:
        raise _config_error((name,), exc.reason, f"json_{exc.kind}") from None
    if contains_nul(frozen):
        raise _config_error((name,), "Must not contain the NUL character (U+0000).", "value_error")
    return frozen


def _checked_pins(value: Sequence[ToolRef]) -> tuple[ToolRef, ...]:
    """Shape only: whether a pin resolves is decided at publication."""
    pins = tuple(value)
    if len(pins) > MAX_TOOL_PINS:
        raise _config_error(("tools",), f"At most {MAX_TOOL_PINS} tools.", "limit")
    seen: set[str] = set()
    for index, pin in enumerate(pins):
        if not isinstance(pin.key, str) or not TOOL_KEY_PATTERN.fullmatch(pin.key):
            raise _config_error(("tools", index, "key"), "Not a tool key.", "pattern")
        number = pin.version
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise _config_error(("tools", index, "version"), "Must be 1 or more.", "value_error")
        if pin.key in seen:  # the same version twice, or two versions of one tool
            raise _config_error(
                ("tools", index, "key"), "A tool may be pinned only once.", "duplicate"
            )
        seen.add(pin.key)
    return pins


@dataclass(frozen=True, slots=True)
class AgentRef:
    """An exact pin of a delegate agent version (ADR-0021). There is no ``latest``."""

    key: str
    version: int


def _checked_delegates(value: Sequence[AgentRef]) -> tuple[AgentRef, ...]:
    """Shape only: whether a pin resolves is decided at publication."""
    pins = tuple(value)
    if len(pins) > MAX_DELEGATE_PINS:
        raise _config_error(("delegates",), f"At most {MAX_DELEGATE_PINS} delegates.", "limit")
    seen: set[str] = set()
    for index, pin in enumerate(pins):
        if not isinstance(pin.key, str) or not AGENT_KEY_PATTERN.fullmatch(pin.key):
            raise _config_error(("delegates", index, "key"), "Not an agent key.", "pattern")
        number = pin.version
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            loc = ("delegates", index, "version")
            raise _config_error(loc, "Must be 1 or more.", "value_error")
        if pin.key in seen:
            raise _config_error(
                ("delegates", index, "key"), "An agent may be pinned only once.", "duplicate"
            )
        seen.add(pin.key)
    return pins


@dataclass(frozen=True, slots=True)
class ExecutionConfig:
    """Execution settings that are actually enforced. Only the timeout exists in M2."""

    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        value = self.timeout_seconds
        if value is None:
            return
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise _config_error(("execution", "timeout_seconds"), "Must be a number.", "type_error")
        if not math.isfinite(value) or value <= 0:
            raise _config_error(
                ("execution", "timeout_seconds"), "Must be greater than zero.", "value_error"
            )


@dataclass(frozen=True, slots=True)
class AgentConfig:
    """Immutable, versioned agent configuration. JSON members are deeply frozen on creation.

    New capabilities (model, prompt, tool and workflow references) are added later as optional
    fields with defaults; ``config_schema_version`` allows persisted configurations to be migrated.
    """

    display_name: str
    description: str
    input_schema: JsonObject
    output_schema: JsonObject
    runtime_config: JsonObject
    execution: ExecutionConfig = ExecutionConfig()
    config_schema_version: int = CONFIG_SCHEMA_VERSION
    tools: tuple[ToolRef, ...] = ()
    """Exact tool versions the agent may call (ADR-0018); at most one per key."""
    delegates: tuple[AgentRef, ...] = ()
    """Exact agent versions a supervisor may delegate to (ADR-0021); at most one per key."""

    def __post_init__(self) -> None:
        name = self.display_name.strip() if isinstance(self.display_name, str) else ""
        if not name or len(name) > MAX_DISPLAY_NAME_LENGTH:
            raise _config_error(
                ("display_name",),
                f"Must be 1 to {MAX_DISPLAY_NAME_LENGTH} characters.",
                "string_length",
            )
        if not isinstance(self.description, str) or len(self.description) > MAX_DESCRIPTION_LENGTH:
            raise _config_error(
                ("description",),
                f"Must be at most {MAX_DESCRIPTION_LENGTH} characters.",
                "string_length",
            )
        if "\x00" in name or "\x00" in self.description:
            field_name = "display_name" if "\x00" in name else "description"
            raise _config_error(
                (field_name,), "Must not contain the NUL character (U+0000).", "value_error"
            )
        object.__setattr__(self, "display_name", name)
        for field_name in ("input_schema", "output_schema", "runtime_config"):
            object.__setattr__(
                self, field_name, _freeze_field(field_name, getattr(self, field_name))
            )
        object.__setattr__(self, "tools", _checked_pins(self.tools))
        if self.tools:
            object.__setattr__(self, "config_schema_version", TOOLS_CONFIG_SCHEMA_VERSION)
        object.__setattr__(self, "delegates", _checked_delegates(self.delegates))
        if self.delegates:
            object.__setattr__(self, "config_schema_version", DELEGATES_CONFIG_SCHEMA_VERSION)


@dataclass(frozen=True, slots=True)
class Agent:
    """Stable agent identity."""

    agent_id: UUID
    key: str
    runtime_type: str
    role: AgentRole
    created_at: datetime
    updated_at: datetime
    revision: int = 1
    last_version_number: int = 0
    archived_at: datetime | None = None

    def __post_init__(self) -> None:
        if not AGENT_KEY_PATTERN.fullmatch(self.key):
            raise _config_error(
                ("key",), "Must match ^[a-z][a-z0-9-]{1,62}$ (lowercase slug).", "pattern"
            )
        if not RUNTIME_TYPE_PATTERN.fullmatch(self.runtime_type):
            raise _config_error(("runtime_type",), "Invalid runtime type identifier.", "pattern")
        _require_utc(self.created_at, "created_at")
        _require_utc(self.updated_at, "updated_at")
        if self.archived_at is not None:
            _require_utc(self.archived_at, "archived_at")

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None


@dataclass(frozen=True, slots=True)
class AgentVersion:
    """One numbered version of an agent. Only DRAFT versions may change their configuration."""

    version_id: UUID
    agent_id: UUID
    number: int
    status: AgentLifecycleStatus
    config: AgentConfig
    created_at: datetime
    updated_at: datetime
    revision: int = 1
    published_at: datetime | None = None
    archived_at: datetime | None = None

    def __post_init__(self) -> None:
        _require_utc(self.created_at, "created_at")
        _require_utc(self.updated_at, "updated_at")

    def with_config(self, config: AgentConfig, now: datetime) -> "AgentVersion":
        if self.status is not AgentLifecycleStatus.DRAFT:
            raise VersionImmutableError
        return replace(self, config=config, updated_at=now, revision=self.revision + 1)

    def transition(self, target: AgentLifecycleStatus, now: datetime) -> "AgentVersion":
        """Return this version in ``target`` status or raise ``InvalidStateTransitionError``."""
        ensure_transition_allowed(self.status, target)
        return replace(
            self,
            status=target,
            updated_at=now,
            revision=self.revision + 1,
            published_at=now if target is AgentLifecycleStatus.PUBLISHED else self.published_at,
            archived_at=now if target is AgentLifecycleStatus.ARCHIVED else self.archived_at,
        )

    def definition(self) -> AgentDefinition:
        """Runtime-facing identity (M1 contract): agent UUID plus this version number."""
        return AgentDefinition(
            id=str(self.agent_id),
            name=self.config.display_name,
            version=str(self.number),
            description=self.config.description,
        )


@dataclass(frozen=True, slots=True)
class AgentSnapshot:
    """A consistent view of an agent and all its versions (ascending by number)."""

    agent: Agent
    versions: tuple[AgentVersion, ...]


@dataclass(frozen=True, slots=True)
class ResolvedAgentVersion:
    """The agent and the single immutable version selected for an execution."""

    agent: Agent
    version: AgentVersion


def select_executable_version(
    agent: Agent, versions: Iterable[AgentVersion], requested: int | None = None
) -> AgentVersion:
    """Choose the version to execute from one consistent snapshot.

    * Archived agents never execute.
    * An explicit number must exist and be PUBLISHED.
    * Otherwise the default is the highest-numbered PUBLISHED version. If it is archived the
      next-highest published version becomes the default (version-selection fallback; this is
      not deployment rollback).
    """
    if agent.is_archived:
        raise AgentNotExecutableError
    candidates = list(versions)
    if requested is not None:
        chosen = next((v for v in candidates if v.number == requested), None)
        if chosen is None:
            raise AgentVersionNotFoundError
        if chosen.status is not AgentLifecycleStatus.PUBLISHED:
            raise VersionNotExecutableError
        return chosen
    published = [v for v in candidates if v.status is AgentLifecycleStatus.PUBLISHED]
    if not published:
        raise AgentNotExecutableError
    return max(published, key=lambda v: v.number)


def ensure_agent_mutable(agent: Agent) -> None:
    if agent.is_archived:
        raise AgentArchivedError


def derive_status(agent: Agent, versions: Sequence[AgentVersion]) -> AgentLifecycleStatus:
    """ARCHIVED if archived; PUBLISHED if a published version exists; otherwise DRAFT."""
    if agent.is_archived:
        return AgentLifecycleStatus.ARCHIVED
    if any(v.status is AgentLifecycleStatus.PUBLISHED for v in versions):
        return AgentLifecycleStatus.PUBLISHED
    return AgentLifecycleStatus.DRAFT


@dataclass(frozen=True, slots=True)
class AgentSummary:
    """Listing/search projection of an agent. Display fields come from the default version,
    or from the latest version when no version is published."""

    agent: Agent
    status: AgentLifecycleStatus
    default_version: int | None
    latest_version: int
    display_name: str
    description: str


def summarize(snapshot: AgentSnapshot) -> AgentSummary:
    versions = snapshot.versions
    published = [v for v in versions if v.status is AgentLifecycleStatus.PUBLISHED]
    default = max(published, key=lambda v: v.number) if published else None
    shown = default or max(versions, key=lambda v: v.number)
    return AgentSummary(
        agent=snapshot.agent,
        status=derive_status(snapshot.agent, versions),
        default_version=None if snapshot.agent.is_archived or default is None else default.number,
        latest_version=max(v.number for v in versions),
        display_name=shown.config.display_name,
        description=shown.config.description,
    )


@dataclass(frozen=True, slots=True)
class AgentQuery:
    """Filter, sort and pagination for listing. Sorting is always tie-broken by ``agent_id``."""

    text: str | None = None
    status: AgentLifecycleStatus | None = None
    runtime_type: str | None = None
    role: AgentRole | None = None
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


def query_summaries(summaries: Iterable[AgentSummary], query: AgentQuery) -> Page[AgentSummary]:
    """Reference filter/sort/paginate implementation shared by in-memory adapters.

    ``text`` is a case-insensitive substring match over key, display name and description.
    """
    needle = fold_for_search(query.text) if query.text else None

    def matches(item: AgentSummary) -> bool:
        return (
            (query.status is None or item.status is query.status)
            and (query.runtime_type is None or item.agent.runtime_type == query.runtime_type)
            and (query.role is None or item.agent.role is query.role)
            and (query.key is None or item.agent.key == query.key)
            and (
                needle is None
                or needle in fold_for_search(item.agent.key)
                or needle in fold_for_search(item.display_name)
                or needle in fold_for_search(item.description)
            )
        )

    descending = query.sort.startswith("-")
    field_name = query.sort.lstrip("-")

    def sort_key(item: AgentSummary) -> tuple[object, str]:
        return (getattr(item.agent, field_name), str(item.agent.agent_id))

    selected = sorted((s for s in summaries if matches(s)), key=sort_key, reverse=descending)
    page = selected[query.offset : query.offset + query.limit]
    return Page(items=tuple(page), total=len(selected), limit=query.limit, offset=query.offset)
