"""Lifecycle and paging primitives shared by every versioned artifact (standard library only).

Agents (M2) and prompts (M5) use the same three-state lifecycle, the same case-folding rule for
search and the same page container. They were defined in ``agent_registry``, which still
re-exports every name here, so existing imports keep working.

The enum keeps its original name ``AgentLifecycleStatus``: it appears in the published OpenAPI
schema and renaming it would change a public contract. New code may use the alias
:data:`LifecycleStatus`, which is the same object.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final

from run_agentic.domain.errors import InvalidStateTransitionError


class AgentLifecycleStatus(StrEnum):
    # The docstring below is published as the OpenAPI schema description: keep it unchanged.
    """Lifecycle of a version. The agent's own status is derived (see :func:`derive_status`)."""

    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


LifecycleStatus = AgentLifecycleStatus

ALLOWED_TRANSITIONS: Final[Mapping[AgentLifecycleStatus, frozenset[AgentLifecycleStatus]]] = {
    AgentLifecycleStatus.DRAFT: frozenset(
        {AgentLifecycleStatus.PUBLISHED, AgentLifecycleStatus.ARCHIVED}
    ),
    AgentLifecycleStatus.PUBLISHED: frozenset({AgentLifecycleStatus.ARCHIVED}),
    AgentLifecycleStatus.ARCHIVED: frozenset(),
}


def ensure_transition_allowed(current: AgentLifecycleStatus, target: AgentLifecycleStatus) -> None:
    """Raise ``InvalidStateTransitionError`` unless ``current`` may move to ``target``."""
    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidStateTransitionError


def require_utc(value: datetime, field_name: str) -> None:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        msg = f"{field_name} must be a timezone-aware UTC datetime."
        raise ValueError(msg)


def utc_now() -> datetime:
    return datetime.now(UTC)


def fold_for_search(text: str) -> str:
    """The single definition of case-insensitive matching: ``str.casefold()``.

    Search compares folded text with a folded needle. The PostgreSQL adapter stores the folded
    form of every searchable string on each write, so both adapters match identically (including
    ``ss`` for ``ß``).
    """
    return text.casefold()


MAX_PAGE_SIZE: Final = 100
DEFAULT_PAGE_SIZE: Final = 20
SORT_FIELDS: Final = ("key", "-key", "created_at", "-created_at", "updated_at", "-updated_at")


@dataclass(frozen=True, slots=True)
class Page[T]:
    """One page of results together with the total number of matches."""

    items: tuple[T, ...]
    total: int
    limit: int
    offset: int
