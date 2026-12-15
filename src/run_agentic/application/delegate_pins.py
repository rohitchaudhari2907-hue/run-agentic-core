"""Eligibility of the delegates a supervisor version pins (ADR-0021).

Checked when the supervisor version is published. Each direct pin must be an exact PUBLISHED
version of a non-archived specialist or supervisor. The whole pin graph below it is then walked:
the publishing agent's own key must not appear, and the number of delegation levels must be within
the operator's limit. Whether a delegate may still run is checked again before every delegation.
"""

from collections.abc import Sequence

from run_agentic.application.ports import AgentRepository
from run_agentic.domain.agent_registry import (
    AgentRef,
    AgentRole,
    ResolvedAgentVersion,
)
from run_agentic.domain.errors import ErrorIssue
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.lifecycle import AgentLifecycleStatus


class DelegatePinService:
    def __init__(self, repository: AgentRepository, *, max_depth: int) -> None:
        self._repository = repository
        self._max_depth = max_depth

    async def new_pin_issues(self, agent_key: str, pins: Sequence[AgentRef]) -> list[ErrorIssue]:
        """One problem per ineligible pin, located at ``delegates.<index>``."""
        issues: list[ErrorIssue] = []
        heights: dict[AgentRef, int | None] = {}
        for index, pin in enumerate(pins):
            loc = ("delegates", index)
            if pin.key == agent_key:
                msg = "An agent cannot delegate to itself."
                issues.append(ErrorIssue((*loc, "key"), msg, "self_reference"))
                continue
            found = await self._repository.find_version(pin.key, pin.version)
            if found is None:
                # Version 1 exists for every agent: it tells "no such key" from "no such version".
                known = await self._repository.find_version(pin.key, 1) is not None
                field, message = (
                    ("version", "The agent has no such version.")
                    if known
                    else ("key", "No agent has this key.")
                )
                issues.append(ErrorIssue((*loc, field), message, "not_found"))
                continue
            issue = self._eligibility(found, index)
            if issue is not None:
                issues.append(issue)
                continue
            height = await self._height(agent_key, pin, found, heights, frozenset())
            if height is None:
                msg = "This delegate leads back to the publishing agent."
                issues.append(ErrorIssue((*loc, "key"), msg, "self_reference"))
            elif height > self._max_depth:
                msg = f"Delegation would be deeper than {self._max_depth} levels."
                issues.append(ErrorIssue((*loc, "key"), msg, "depth_exceeded"))
        return issues

    async def handoff_issues(
        self, step_index: int, handoff_key: str, pins: Sequence[AgentRef], output_schema: JsonObject
    ) -> list[ErrorIssue]:
        """A handoff's output becomes the supervisor's output, so its schema must be the same.

        Proving that one JSON Schema implies another is not decidable in general, so the rule is
        identity. The output is still validated against the supervisor's schema when it runs.
        """
        pin = next((pin for pin in pins if pin.key == handoff_key), None)
        found = None if pin is None else await self._repository.find_version(pin.key, pin.version)
        if found is None:  # an unpinned or unknown target is reported by the pin checks
            return []
        if found.version.config.output_schema != output_schema:
            msg = "The handoff delegate's output schema must equal this supervisor's."
            return [ErrorIssue(("steps", step_index, "handoff"), msg, "handoff_schema")]
        return []

    @staticmethod
    def _eligibility(found: ResolvedAgentVersion, index: int) -> ErrorIssue | None:
        agent, version = found.agent, found.version
        loc = ("delegates", index, "version")
        if agent.is_archived or version.status is AgentLifecycleStatus.ARCHIVED:
            msg = "The agent version is archived and cannot be newly pinned."
            return ErrorIssue(loc, msg, "archived")
        if version.status is not AgentLifecycleStatus.PUBLISHED:
            return ErrorIssue(loc, "The agent version is not published.", "not_published")
        if agent.role is AgentRole.STANDALONE:
            msg = "Only a specialist or a supervisor can be a delegate."
            return ErrorIssue(("delegates", index, "key"), msg, "wrong_role")
        return None

    async def _height(
        self,
        root_key: str,
        pin: AgentRef,
        found: ResolvedAgentVersion,
        heights: dict[AgentRef, int | None],
        path: frozenset[AgentRef],
    ) -> int | None:
        """Delegation levels needed to run ``pin``; ``None`` if ``root_key`` is reachable."""
        if pin in heights:
            return heights[pin]
        height: int | None = 1
        for child in found.version.config.delegates:
            # Published pins cannot form a cycle; the path check only guards stored data.
            if child.key == root_key or child in path:
                height = None
                break
            below = await self._repository.find_version(child.key, child.version)
            if below is None:
                continue  # versions are never deleted; execution checks each delegate again
            nested = await self._height(root_key, child, below, heights, path | {pin})
            if nested is None:
                height = None
                break
            height = max(height, nested + 1)
        heights[pin] = height
        return height
