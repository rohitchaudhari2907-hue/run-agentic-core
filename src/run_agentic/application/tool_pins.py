"""Eligibility of the tool versions an agent version *newly* pins (ADR-0018).

Checked when an agent version is published: the exact version must exist and be PUBLISHED. A pin
that already exists is never re-checked here: the invoker accepts a published or archived version,
under the operator's current restrictions.
"""

from collections.abc import Sequence

from run_agentic.application.ports import ToolRepository
from run_agentic.domain.errors import ErrorIssue, ToolRegistryUnavailableError
from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.tools import ToolRef


class ToolPinService:
    """``repository`` is ``None`` when the storage backend has no tool storage yet."""

    def __init__(self, repository: ToolRepository | None) -> None:
        self._repository = repository

    async def new_pin_issues(self, pins: Sequence[ToolRef]) -> list[ErrorIssue]:
        """One problem per ineligible pin, located at ``tools.<index>``; empty when all resolve."""
        if self._repository is None:
            raise ToolRegistryUnavailableError
        issues: list[ErrorIssue] = []
        for index, pin in enumerate(pins):
            found = await self._repository.find_version(pin.key, pin.version)
            if found is None:
                # Version 1 exists for every tool: it tells "no such key" from "no such version".
                known = await self._repository.find_version(pin.key, 1) is not None
                field, message = (
                    ("version", "The tool has no such version.")
                    if known
                    else ("key", "No tool has this key.")
                )
                issues.append(ErrorIssue(("tools", index, field), message, "not_found"))
                continue
            tool, version = found
            loc = ("tools", index, "version")
            if tool.is_archived or version.status is AgentLifecycleStatus.ARCHIVED:
                message = "The tool version is archived and cannot be newly pinned."
                issues.append(ErrorIssue(loc, message, "archived"))
            elif version.status is not AgentLifecycleStatus.PUBLISHED:
                issues.append(
                    ErrorIssue(loc, "The tool version is not published.", "not_published")
                )
        return issues
