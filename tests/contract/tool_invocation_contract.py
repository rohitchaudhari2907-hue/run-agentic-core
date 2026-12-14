"""Reusable ToolInvocationRepository contract suite (record before dispatch, resolve once).

Subclass and provide an ``invocations`` fixture returning a fresh, empty adapter that is also the
execution history (records belong to an execution), and a ``pinned`` fixture naming a stored tool
version. Announcements are shaped as the invoker writes them: possibly sent, exact version named.
"""

from dataclasses import dataclass, replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from support.tools import NOW, start_execution

from run_agentic.application.ports import ToolInvocationRepository
from run_agentic.domain.errors import ToolInvocationConflictError
from run_agentic.domain.executions import ExecutionOutcome, ExecutionRecordStatus
from run_agentic.domain.lifecycle import utc_now
from run_agentic.domain.tools import (
    InvocationOutcome,
    SideEffect,
    ToolInvocationRecord,
    ToolKind,
)


@dataclass(frozen=True)
class PinnedTool:
    version_id: UUID
    number: int = 1
    key: str = "add-numbers"


def started(execution_id: str, pin: PinnedTool, sequence: int = 1) -> ToolInvocationRecord:
    return ToolInvocationRecord(
        execution_id=execution_id,
        sequence=sequence,
        tool_key=pin.key,
        announced_at=NOW,
        tool_version=pin.number,
        tool_version_id=pin.version_id,
        kind=ToolKind.PYTHON,
        side_effect=SideEffect.NONE,
        dispatched=True,
        argument_bytes=13,
    )


def unpinned_denial(execution_id: str, sequence: int = 1) -> ToolInvocationRecord:
    """A refusal made before any version was known."""
    return ToolInvocationRecord(
        execution_id=execution_id,
        sequence=sequence,
        tool_key="delete-everything",
        announced_at=NOW,
        outcome=InvocationOutcome.NOT_DISPATCHED,
        error_code="TOOL_NOT_PERMITTED",
        resolved_at=NOW,
    )


def finished(record: ToolInvocationRecord, outcome: InvocationOutcome) -> ToolInvocationRecord:
    return replace(
        record,
        outcome=outcome,
        resolved_at=NOW,
        dispatched=outcome is not InvocationOutcome.NOT_DISPATCHED,
        error_code=None if outcome is InvocationOutcome.SUCCEEDED else "TOOL_TEST_OUTCOME",
    )


class ToolInvocationContract:
    @pytest.fixture
    def invocations(self) -> ToolInvocationRepository:
        raise NotImplementedError

    @pytest.fixture
    def pinned(self) -> PinnedTool:
        raise NotImplementedError

    @pytest.fixture
    async def execution_id(self, invocations: ToolInvocationRepository) -> str:
        value = str(uuid4())
        await start_execution(invocations, value)  # type: ignore[arg-type]
        return value

    async def test_announcement_is_in_flight_then_resolved_once(
        self, invocations: ToolInvocationRepository, execution_id: str, pinned: PinnedTool
    ) -> None:
        record = started(execution_id, pinned)
        await invocations.record_call_started(record)
        assert (await invocations.list_calls(execution_id))[0].in_flight
        done = finished(record, InvocationOutcome.SUCCEEDED)
        await invocations.record_call_resolved(done)
        assert await invocations.list_calls(execution_id) == (done,)
        with pytest.raises(ToolInvocationConflictError):
            await invocations.record_call_resolved(
                finished(record, InvocationOutcome.OUTCOME_UNKNOWN)
            )
        with pytest.raises(ToolInvocationConflictError):
            await invocations.record_call_denied(finished(record, InvocationOutcome.NOT_DISPATCHED))
        assert await invocations.list_calls(execution_id) == (done,)

    async def test_a_sequence_is_announced_only_once(
        self, invocations: ToolInvocationRepository, execution_id: str, pinned: PinnedTool
    ) -> None:
        await invocations.record_call_started(started(execution_id, pinned))
        with pytest.raises(ToolInvocationConflictError):
            await invocations.record_call_started(started(execution_id, pinned))

    async def test_resolving_an_unannounced_call_is_refused(
        self, invocations: ToolInvocationRepository, execution_id: str, pinned: PinnedTool
    ) -> None:
        with pytest.raises(ToolInvocationConflictError):
            await invocations.record_call_resolved(
                finished(started(execution_id, pinned), InvocationOutcome.SUCCEEDED)
            )

    async def test_a_denial_is_a_new_row_or_closes_the_announcement(
        self, invocations: ToolInvocationRepository, execution_id: str, pinned: PinnedTool
    ) -> None:
        await invocations.record_call_denied(
            finished(started(execution_id, pinned, 2), InvocationOutcome.NOT_DISPATCHED)
        )
        await invocations.record_call_started(started(execution_id, pinned, 1))
        await invocations.record_call_denied(
            finished(started(execution_id, pinned, 1), InvocationOutcome.NOT_DISPATCHED)
        )
        records = await invocations.list_calls(execution_id)
        assert [(r.sequence, r.outcome, r.dispatched) for r in records] == [
            (1, InvocationOutcome.NOT_DISPATCHED, False),
            (2, InvocationOutcome.NOT_DISPATCHED, False),
        ]

    async def test_every_stored_field_reads_back(
        self, invocations: ToolInvocationRepository, execution_id: str, pinned: PinnedTool
    ) -> None:
        record = started(execution_id, pinned)
        await invocations.record_call_started(record)
        assert await invocations.list_calls(execution_id) == (record,)
        done = replace(
            finished(record, InvocationOutcome.SUCCEEDED), duration_ms=12.5, result_bytes=9
        )
        await invocations.record_call_resolved(done)
        refusal = unpinned_denial(execution_id, 2)
        unread = replace(unpinned_denial(execution_id, 3), tool_key=pinned.key, tool_version=7)
        assert await invocations.record_call_denied(refusal)
        assert await invocations.record_call_denied(unread)
        assert await invocations.list_calls(execution_id) == (done, refusal, unread)

    async def test_an_announcement_must_be_sendable_and_name_its_version(
        self, invocations: ToolInvocationRepository, execution_id: str, pinned: PinnedTool
    ) -> None:
        record = started(execution_id, pinned)
        for bad in (replace(record, dispatched=False), replace(record, tool_version_id=None)):
            with pytest.raises(ValueError, match="announcement"):
                await invocations.record_call_started(bad)
        assert await invocations.list_calls(execution_id) == ()

    async def test_executions_do_not_see_each_other(
        self, invocations: ToolInvocationRepository, execution_id: str, pinned: PinnedTool
    ) -> None:
        await invocations.record_call_started(started(execution_id, pinned))
        assert await invocations.list_calls(str(uuid4())) == ()

    async def test_nothing_is_added_for_an_execution_that_is_not_running(
        self, invocations: ToolInvocationRepository, execution_id: str, pinned: PinnedTool
    ) -> None:
        unknown = str(uuid4())
        assert not await invocations.record_call_started(started(unknown, pinned))
        await finish(invocations, execution_id)
        assert not await invocations.record_call_started(started(execution_id, pinned))
        denial = finished(started(execution_id, pinned, 2), InvocationOutcome.NOT_DISPATCHED)
        assert not await invocations.record_call_denied(denial)
        assert await invocations.list_calls(execution_id) == ()
        assert await invocations.list_calls(unknown) == ()

    @pytest.mark.parametrize("how", ["finished", "reconciled"])
    async def test_an_unresolved_call_becomes_outcome_unknown_and_stays_so(
        self,
        invocations: ToolInvocationRepository,
        execution_id: str,
        pinned: PinnedTool,
        how: str,
    ) -> None:
        record = started(execution_id, pinned)
        assert await invocations.record_call_started(record)
        if how == "finished":
            await finish(invocations, execution_id)
        else:  # a crash: the record is stale once its deadline has passed
            assert await invocations.reconcile_stale(timedelta(seconds=-60)) == 1  # type: ignore[attr-defined]
        (closed,) = await invocations.list_calls(execution_id)
        assert (closed.outcome, closed.dispatched, closed.error_code) == (
            InvocationOutcome.OUTCOME_UNKNOWN,
            True,
            "TOOL_OUTCOME_UNKNOWN",
        )
        with pytest.raises(ToolInvocationConflictError):
            await invocations.record_call_resolved(finished(record, InvocationOutcome.SUCCEEDED))
        assert await invocations.list_calls(execution_id) == (closed,)


async def finish(invocations: ToolInvocationRepository, execution_id: str) -> None:
    outcome = ExecutionOutcome(status=ExecutionRecordStatus.COMPLETED, completed_at=utc_now())
    await invocations.record_finished(UUID(execution_id), outcome)  # type: ignore[attr-defined]
