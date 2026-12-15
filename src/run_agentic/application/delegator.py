"""Delegation from a supervisor execution to its pinned delegates (M6, ADR-0021).

:class:`AgentDelegator` is created for one supervisor execution and is the only way it starts a
child. It decides whether a delegation may be dispatched and records every refusal on the parent;
the child itself runs through the ordinary execution use case, which creates the child record and
the parent link in one step. There are no retries here and none of model calls: the LLM gateway
keeps sole ownership of those.

Keys and versions are logged; inputs and outputs never are.
"""

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import count
from typing import Final, NoReturn, Protocol
from uuid import UUID, uuid4

from run_agentic.application.ports import AgentRepository, DelegationRepository
from run_agentic.domain.agent_registry import (
    AGENT_KEY_PATTERN,
    AgentRef,
    AgentRole,
    ResolvedAgentVersion,
)
from run_agentic.domain.agents import ExecutionContext, ParentLink, RunTree
from run_agentic.domain.delegation import DelegationRecord
from run_agentic.domain.errors import (
    AgentTimeoutError,
    DelegateDisabledError,
    DelegateInputInvalidError,
    DelegateNotExecutableError,
    DelegateNotPermittedError,
    DelegationLimitExceededError,
    ErrorIssue,
    RunAgenticError,
)
from run_agentic.domain.executions import normalise_error_code
from run_agentic.domain.json_types import JsonObject
from run_agentic.domain.lifecycle import AgentLifecycleStatus

logger = logging.getLogger(__name__)

_ENDED: Final = "The execution that may delegate has ended."
_UNRECORDABLE_KEY: Final = "invalid-key"
_RECORDED_PER_ALLOWED: Final = 4  # refusals are recorded too, but never without bound


@dataclass(frozen=True, slots=True)
class DelegationPolicy:
    """The operator's limits (specification 006, section 10)."""

    max_depth: int = 3
    max_delegations: int = 16
    max_parallel: int = 4
    max_run_cost_micros: int | None = None
    disabled_agents: frozenset[str] = frozenset()
    reserve_seconds: float = 0.25
    """Time a parent keeps back from its deadline to finish after a child."""
    min_slice_seconds: float = 0.1
    """No child starts with less than this."""


@dataclass(slots=True)
class ChildStart:
    """What the execution use case needs to start one child."""

    execution_id: UUID
    delegation: DelegationRecord
    correlation_id: str
    call_stack: tuple[str, ...]
    tree: RunTree
    deadline: float
    """``time.monotonic()`` timestamp the child must not outlive."""
    created: bool = False
    """Set once the child record and the parent link are stored."""

    @property
    def link(self) -> ParentLink:
        record = self.delegation
        return ParentLink(record.parent_execution_id, record.sequence, record.depth)


class DelegateRunner(Protocol):
    """The execution use case, as far as delegation needs it."""

    async def check_delegate_input(
        self, resolved: ResolvedAgentVersion, raw_input: Mapping[str, object]
    ) -> tuple[JsonObject, tuple[ErrorIssue, ...]]: ...

    async def run_delegate(
        self, resolved: ResolvedAgentVersion, data: JsonObject, start: ChildStart
    ) -> JsonObject: ...


class AgentDelegator:
    def __init__(
        self,
        *,
        runner: DelegateRunner,
        repository: AgentRepository,
        delegations: DelegationRepository,
        policy: DelegationPolicy,
        context: ExecutionContext,
        pins: Sequence[AgentRef],
        clock: Callable[[], datetime],
        write_timeout_seconds: float,
    ) -> None:
        if context.tree is None:
            msg = "Delegation needs the run's tree."
            raise ValueError(msg)
        self._runner = runner
        self._repository = repository
        self._delegations = delegations
        self._policy = policy
        self._context = context
        self._tree = context.tree
        self._pins = {pin.key: pin.version for pin in pins}
        self._clock = clock
        self._write_timeout = write_timeout_seconds
        self._sequence = count(1)
        self._tasks: set[asyncio.Task[JsonObject]] = set()
        self._active = 0
        self._closed = False

    async def close(self) -> None:
        """Nothing not yet dispatched is sent, and no child outlives its parent."""
        self._closed = True
        running = [task for task in self._tasks if not task.done()]
        for task in running:
            task.cancel()
        if running:
            await asyncio.wait(running)

    async def refuse(
        self, key: str, error: RunAgenticError, *, step: str | None = None
    ) -> NoReturn:
        record = self._draft(key, step)
        await self._record_refusal(replace(record, version=self._pins.get(record.agent_key)), error)
        raise error

    async def invoke(
        self, key: str, arguments: Mapping[str, object], *, step: str | None = None
    ) -> JsonObject:
        record = self._draft(key, step)
        self._active += 1  # taken before the first await, so concurrent calls are counted
        try:
            return await self._invoke(record, key, arguments)
        finally:
            self._active -= 1

    # --- internals ---------------------------------------------------------------------------

    def _draft(self, key: str, step: str | None) -> DelegationRecord:
        if self._closed:
            raise DelegateNotPermittedError(_ENDED)
        sequence = next(self._sequence)
        if sequence > self._tree.max_delegations * _RECORDED_PER_ALLOWED:
            raise DelegationLimitExceededError  # a runaway loop must not grow history
        recordable = isinstance(key, str) and AGENT_KEY_PATTERN.fullmatch(key) is not None
        return DelegationRecord(
            parent_execution_id=UUID(self._context.execution_id),
            sequence=sequence,
            depth=len(self._context.call_stack),
            agent_key=key if recordable else _UNRECORDABLE_KEY,
            step=step,
            created_at=self._clock(),
        )

    async def _invoke(
        self, record: DelegationRecord, key: str, arguments: Mapping[str, object]
    ) -> JsonObject:
        holds_slot = False
        try:
            record, resolved, data = await self._authorise(record, key, arguments)
            if resolved.agent.role is not AgentRole.SUPERVISOR:
                await self._take_slot()
                holds_slot = True
            start = self._dispatchable(record)
        except RunAgenticError as error:  # includes a delegate that could not be read
            if holds_slot:
                self._tree.work_ended()
            pinned = self._pins.get(record.agent_key)
            await self._record_refusal(replace(record, version=pinned), error)
            raise
        except BaseException:  # cancelled while waiting for a slot
            if holds_slot:
                self._tree.work_ended()
            raise
        task = asyncio.get_running_loop().create_task(
            self._runner.run_delegate(resolved, data, start)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if holds_slot:
            task.add_done_callback(lambda _: self._tree.work_ended())
        logger.info(
            "delegating",
            extra={
                "execution_id": self._context.execution_id,
                "correlation_id": self._context.correlation_id,
                "child_execution_id": str(start.execution_id),
                "delegate": record.agent_key,
                "delegate_version": record.version,
            },
        )
        try:
            return await task  # cancelling the parent cancels the child
        except RunAgenticError as error:
            if not start.created:  # the child never existed: the parent says why
                self._tree.delegations -= 1
                await self._record_refusal(record, error)
            raise

    async def _authorise(
        self, record: DelegationRecord, key: str, arguments: Mapping[str, object]
    ) -> tuple[DelegationRecord, ResolvedAgentVersion, JsonObject]:
        pinned = self._pins.get(key) if isinstance(key, str) else None
        if pinned is None:
            raise DelegateNotPermittedError
        record = replace(record, version=pinned)
        if self._active > self._tree.max_parallel:
            raise DelegationLimitExceededError(
                details=[ErrorIssue(("delegates",), "Too many concurrent delegations.", "parallel")]
            )
        resolved = await self._repository.find_version(key, pinned)
        if (
            resolved is None
            or resolved.agent.is_archived
            or resolved.version.status is not AgentLifecycleStatus.PUBLISHED
            or resolved.agent.role is AgentRole.STANDALONE
        ):
            raise DelegateNotExecutableError
        if key in self._policy.disabled_agents:
            raise DelegateDisabledError
        if key in self._context.call_stack:
            raise DelegationLimitExceededError(
                details=[ErrorIssue(("delegates",), "The agent is already running.", "recursion")]
            )
        if len(self._context.call_stack) > self._tree.max_depth:
            raise DelegationLimitExceededError(
                details=[ErrorIssue(("delegates",), "Delegation is too deep.", "depth")]
            )
        data, issues = await self._runner.check_delegate_input(resolved, arguments)
        if issues:
            raise DelegateInputInvalidError(details=issues)
        return record, resolved, data

    async def _take_slot(self) -> None:
        """Wait for one of the tree's work slots, but never past what a child could still use.

        Only delegates that do work hold a slot. A supervisor waiting for its own children holds
        none, so nested supervisors make progress even when the cap is one.
        """
        tree = self._tree
        usable = self._context.remaining_seconds() - self._policy.reserve_seconds
        if usable < self._policy.min_slice_seconds:
            raise AgentTimeoutError
        try:
            async with asyncio.timeout(usable - self._policy.min_slice_seconds):
                await tree.slots.acquire()
        except TimeoutError:
            raise AgentTimeoutError from None
        tree.work_started()

    def _dispatchable(self, record: DelegationRecord) -> ChildStart:
        """The last checks, with no ``await`` between them and the launch."""
        if self._closed:
            raise DelegateNotPermittedError(_ENDED)
        if self._tree.delegations >= self._tree.max_delegations:
            raise DelegationLimitExceededError(
                details=[ErrorIssue(("delegates",), "Too many delegations.", "count")]
            )
        deadline = self._context.deadline - self._policy.reserve_seconds
        if self._context.remaining_seconds() - self._policy.reserve_seconds < (
            self._policy.min_slice_seconds
        ):
            raise AgentTimeoutError
        self._tree.delegations += 1
        child_id = uuid4()
        return ChildStart(
            execution_id=child_id,
            delegation=replace(record, child_execution_id=child_id),
            correlation_id=self._context.correlation_id,
            call_stack=self._context.call_stack,
            tree=self._tree,
            deadline=deadline,
        )

    async def _record_refusal(self, record: DelegationRecord, error: RunAgenticError) -> None:
        code = normalise_error_code(error.code)
        fields = {
            "execution_id": self._context.execution_id,
            "correlation_id": self._context.correlation_id,
            "delegate": record.agent_key,
            "error_code": code,
        }
        logger.warning("delegation refused", extra=fields)
        refused = replace(record, child_execution_id=None).refused(code, self._clock())
        try:
            async with asyncio.timeout(self._write_timeout):
                await self._delegations.record_refusal(refused)
        except Exception as exc:  # the caller still gets the refusal itself
            logger.warning(
                "delegation refusal could not be recorded",
                extra={**fields, "error_type": type(exc).__name__},
            )
