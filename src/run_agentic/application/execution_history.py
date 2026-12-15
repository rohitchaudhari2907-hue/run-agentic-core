"""Execution history use cases: queries and stale-run reconciliation."""

import logging
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from run_agentic.application.ports import (
    DelegationRepository,
    ExecutionHistoryRepository,
    RunRepository,
    ToolInvocationRepository,
)
from run_agentic.domain.agent_registry import Page
from run_agentic.domain.delegation import DelegationRecord
from run_agentic.domain.errors import ExecutionNotFoundError
from run_agentic.domain.executions import ExecutionQuery, ExecutionRecord
from run_agentic.domain.llm import AttemptRecord
from run_agentic.domain.runs import RunRecord
from run_agentic.domain.tools import ToolInvocationRecord

logger = logging.getLogger(__name__)


class ExecutionHistoryService:
    """Read-only access to execution history."""

    def __init__(
        self,
        history: ExecutionHistoryRepository,
        invocations: ToolInvocationRepository | None = None,
        delegations: DelegationRepository | None = None,
        runs: RunRepository | None = None,
    ) -> None:
        self._history = history
        self._invocations = invocations
        self._delegations = delegations
        self._runs = runs

    async def get_run(self, execution_id: UUID) -> RunRecord | None:
        """The run a root execution belongs to (metadata only; never a payload)."""
        return None if self._runs is None else await self._runs.run_of(execution_id)

    async def get_delegations(self, execution_id: UUID) -> tuple[DelegationRecord, ...]:
        """What one execution delegated or was refused, in call order."""
        if self._delegations is None:
            return ()
        return await self._delegations.list_delegations(execution_id)

    async def get_tool_calls(self, execution_id: UUID) -> tuple[ToolInvocationRecord, ...]:
        """Ordered tool calls and refusals of one execution (metadata only)."""
        if self._invocations is None:
            return ()
        return await self._invocations.list_calls(str(execution_id))

    async def list(self, query: ExecutionQuery) -> Page[ExecutionRecord]:
        return await self._history.list(query)

    async def get(self, execution_id: UUID) -> ExecutionRecord:
        record = await self._history.get(execution_id)
        if record is None:
            raise ExecutionNotFoundError
        return record

    async def get_attempts(self, execution_id: UUID) -> tuple[AttemptRecord, ...]:
        """Ordered attempts of one execution (empty for non-LLM executions)."""
        return await self._history.get_attempts(execution_id)


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """``stale`` records were found; ``reconciled`` were marked INTERRUPTED (0 on a dry run)."""

    stale: int
    reconciled: int
    dry_run: bool
    grace_seconds: float
    expired_runs: int = 0
    """Resumable runs past their expiry whose checkpoints were cleared by this pass."""


class ReconcileStaleExecutionsUseCase:
    """Marks executions that stayed RUNNING past deadline plus grace as INTERRUPTED.

    INTERRUPTED means **the outcome is unknown** - the process may have crashed, or the terminal
    write may have failed after the agent finished. The agent is never replayed and no result is
    invented. The operation is repeatable and safe to run concurrently from several processes. It
    runs automatically at application startup and can also be invoked by an operator at any time
    (``python -m run_agentic reconcile-executions``); there is no background scheduler.
    """

    def __init__(
        self,
        history: ExecutionHistoryRepository,
        *,
        default_grace_seconds: float,
        runs: RunRepository | None = None,
    ) -> None:
        self._history = history
        self._runs = runs
        self._default_grace = default_grace_seconds

    async def run(
        self, *, dry_run: bool = False, grace_seconds: float | None = None
    ) -> ReconciliationReport:
        grace = self._default_grace if grace_seconds is None else grace_seconds
        if grace < 0:
            msg = "grace_seconds must not be negative."
            raise ValueError(msg)
        window = timedelta(seconds=grace)
        if dry_run:
            stale = await self._history.count_stale(window)
            return ReconciliationReport(stale, 0, True, grace)
        reconciled = await self._history.reconcile_stale(window)
        if reconciled:
            logger.warning(
                "stale executions marked interrupted (outcome unknown)",
                extra={"count": reconciled, "grace_seconds": grace},
            )
        # Cleanup follows reconciliation: a run whose owner has just been interrupted is settled
        # first, so a still-resumable run is never expired by the same pass for being unsettled.
        expired = 0 if self._runs is None else await self._runs.expire_runs()
        if expired:
            logger.info("resumable runs expired; checkpoints cleared", extra={"count": expired})
        return ReconciliationReport(reconciled, reconciled, False, grace, expired)
