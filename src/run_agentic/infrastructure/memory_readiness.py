"""Readiness probe for memory mode: proves the in-process stores are usable."""

from run_agentic.application.ports import (
    AgentRepository,
    ExecutionHistoryRepository,
    ReadinessReport,
)
from run_agentic.domain.agent_registry import AgentQuery
from run_agentic.domain.executions import ExecutionQuery


class MemoryReadinessProbe:
    """No database exists in memory mode, so ``database`` and ``schema`` are not applicable."""

    def __init__(self, repository: AgentRepository, history: ExecutionHistoryRepository) -> None:
        self._repository = repository
        self._history = history

    async def check(self) -> ReadinessReport:
        await self._repository.list_agents(AgentQuery(limit=1))
        await self._history.list(ExecutionQuery(limit=1))
        return ReadinessReport(
            ready=True,
            checks={"repository": "ok", "database": "not_applicable", "schema": "not_applicable"},
        )
