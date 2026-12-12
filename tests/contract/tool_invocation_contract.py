"""Reusable ToolInvocationRepository contract suite (record before dispatch, resolve once).

Subclass and provide an ``invocations`` fixture returning a fresh, empty repository. The
PostgreSQL adapter (M5 Phase 8) must pass this exact suite unchanged.
"""

from dataclasses import replace
from uuid import uuid4

import pytest
from support.tools import NOW

from run_agentic.application.ports import ToolInvocationRepository
from run_agentic.domain.errors import ToolInvocationConflictError
from run_agentic.domain.tools import InvocationOutcome, ToolInvocationRecord


def started(execution_id: str, sequence: int = 1) -> ToolInvocationRecord:
    return ToolInvocationRecord(
        execution_id=execution_id, sequence=sequence, tool_key="add-numbers", announced_at=NOW
    )


def finished(record: ToolInvocationRecord, outcome: InvocationOutcome) -> ToolInvocationRecord:
    return replace(
        record,
        outcome=outcome,
        resolved_at=NOW,
        dispatched=outcome is not InvocationOutcome.NOT_DISPATCHED,
    )


class ToolInvocationContract:
    @pytest.fixture
    def invocations(self) -> ToolInvocationRepository:
        raise NotImplementedError

    @pytest.fixture
    def execution_id(self) -> str:
        return str(uuid4())

    async def test_announcement_is_in_flight_then_resolved_once(
        self, invocations: ToolInvocationRepository, execution_id: str
    ) -> None:
        record = started(execution_id)
        await invocations.record_started(record)
        assert (await invocations.list_for_execution(execution_id))[0].in_flight
        done = finished(record, InvocationOutcome.SUCCEEDED)
        await invocations.record_resolved(done)
        assert await invocations.list_for_execution(execution_id) == (done,)
        with pytest.raises(ToolInvocationConflictError):
            await invocations.record_resolved(finished(record, InvocationOutcome.OUTCOME_UNKNOWN))
        with pytest.raises(ToolInvocationConflictError):
            await invocations.record_denied(finished(record, InvocationOutcome.NOT_DISPATCHED))
        assert await invocations.list_for_execution(execution_id) == (done,)

    async def test_a_sequence_is_announced_only_once(
        self, invocations: ToolInvocationRepository, execution_id: str
    ) -> None:
        await invocations.record_started(started(execution_id))
        with pytest.raises(ToolInvocationConflictError):
            await invocations.record_started(started(execution_id))

    async def test_resolving_an_unannounced_call_is_refused(
        self, invocations: ToolInvocationRepository, execution_id: str
    ) -> None:
        with pytest.raises(ToolInvocationConflictError):
            await invocations.record_resolved(
                finished(started(execution_id), InvocationOutcome.SUCCEEDED)
            )

    async def test_a_denial_is_a_new_row_or_closes_the_announcement(
        self, invocations: ToolInvocationRepository, execution_id: str
    ) -> None:
        await invocations.record_denied(
            finished(started(execution_id, 2), InvocationOutcome.NOT_DISPATCHED)
        )
        await invocations.record_started(started(execution_id, 1))
        await invocations.record_denied(
            finished(started(execution_id, 1), InvocationOutcome.NOT_DISPATCHED)
        )
        records = await invocations.list_for_execution(execution_id)
        assert [(r.sequence, r.outcome, r.dispatched) for r in records] == [
            (1, InvocationOutcome.NOT_DISPATCHED, False),
            (2, InvocationOutcome.NOT_DISPATCHED, False),
        ]

    async def test_executions_do_not_see_each_other(
        self, invocations: ToolInvocationRepository, execution_id: str
    ) -> None:
        await invocations.record_started(started(execution_id))
        assert await invocations.list_for_execution(str(uuid4())) == ()
