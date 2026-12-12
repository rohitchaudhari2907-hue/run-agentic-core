"""In-memory :class:`ToolInvocationRepository`.

**Data is lost when the process stops.** It exists so that record-before-dispatch behaves the same
in memory mode; the PostgreSQL table arrives with revision 0003 (M5 Phase 8) and must pass the same
contract suite (``tests/contract/tool_invocation_contract.py``). Holds at most ``capacity``
executions; when full it refuses new ones, which fails the call closed (nothing is dispatched).
"""

import asyncio

from run_agentic.domain.errors import PersistenceUnavailableError, ToolInvocationConflictError
from run_agentic.domain.tools import InvocationOutcome, ToolInvocationRecord


class InMemoryToolInvocations:
    def __init__(self, capacity: int = 1000) -> None:
        self._capacity = capacity
        self._lock = asyncio.Lock()
        self._records: dict[str, dict[int, ToolInvocationRecord]] = {}

    def _bucket(self, execution_id: str) -> dict[int, ToolInvocationRecord]:
        bucket = self._records.get(execution_id)
        if bucket is None:
            if len(self._records) >= self._capacity:
                raise PersistenceUnavailableError
            bucket = self._records[execution_id] = {}
        return bucket

    async def record_started(self, record: ToolInvocationRecord) -> None:
        if not record.in_flight:
            msg = "An announcement is in flight."
            raise ValueError(msg)
        async with self._lock:
            bucket = self._bucket(record.execution_id)
            if record.sequence in bucket:
                raise ToolInvocationConflictError
            bucket[record.sequence] = record

    async def record_resolved(self, record: ToolInvocationRecord) -> None:
        if record.in_flight:
            msg = "A resolution has an outcome."
            raise ValueError(msg)
        async with self._lock:
            current = self._records.get(record.execution_id, {}).get(record.sequence)
            if current is None or not current.in_flight:
                raise ToolInvocationConflictError
            self._records[record.execution_id][record.sequence] = record

    async def record_denied(self, record: ToolInvocationRecord) -> None:
        if record.outcome is not InvocationOutcome.NOT_DISPATCHED:
            msg = "A denial is not_dispatched."
            raise ValueError(msg)
        async with self._lock:
            bucket = self._bucket(record.execution_id)
            current = bucket.get(record.sequence)
            if current is not None and not current.in_flight:
                raise ToolInvocationConflictError
            bucket[record.sequence] = record

    async def list_for_execution(self, execution_id: str) -> tuple[ToolInvocationRecord, ...]:
        bucket = self._records.get(execution_id, {})
        return tuple(bucket[sequence] for sequence in sorted(bucket))
