"""Reusable DelegationRepository contract suite (M6).

Subclass :class:`DelegationContract` and provide a ``history`` fixture: a fresh, empty repository
that is **both** an ``ExecutionHistoryRepository`` and a ``DelegationRepository``. The in-memory
and PostgreSQL adapters pass this exact suite; the subclass name states which one.
"""

from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from support.executions import T0, S, completed, failed, make_record

from run_agentic.domain.agents import ParentLink
from run_agentic.domain.delegation import (
    ERROR_NOT_STARTED,
    DelegationMode,
    DelegationOutcome,
    DelegationRecord,
    DelegationState,
)
from run_agentic.domain.errors import ExecutionIdConflictError
from run_agentic.domain.executions import ExecutionQuery, ExecutionRecord

Outcome = DelegationOutcome


def child_of(
    parent: ExecutionRecord,
    sequence: int = 1,
    *,
    started_at: Any = T0,
    deadline_seconds: float = 30,
) -> tuple[ExecutionRecord, DelegationRecord]:
    child = replace(
        make_record(started_at=started_at, deadline_seconds=deadline_seconds),
        correlation_id=parent.correlation_id,  # inherited, as in a real run
        parent=ParentLink(parent.execution_id, sequence, 1),
    )
    delegation = DelegationRecord(
        parent_execution_id=parent.execution_id,
        sequence=sequence,
        depth=1,
        agent_key=child.agent_key,
        created_at=T0,
        step=f"step-{sequence}",
        version=child.version_number,
        child_execution_id=child.execution_id,
    )
    return child, delegation


def refusal_of(parent: ExecutionRecord, sequence: int, code: str = "DELEGATE_NOT_PERMITTED"):  # type: ignore[no-untyped-def]
    draft = DelegationRecord(
        parent_execution_id=parent.execution_id,
        sequence=sequence,
        depth=1,
        agent_key="stranger",
        created_at=T0,
        step="lookup",
    )
    return draft.refused(code, T0 + timedelta(seconds=1))


class DelegationContract:
    @pytest.fixture
    def history(self) -> Any:
        raise NotImplementedError

    async def running_parent(self, history: Any, **kwargs: Any) -> ExecutionRecord:
        parent = make_record(**kwargs)
        await history.record_started(parent)
        return parent

    # --- creation and links ------------------------------------------------------------------

    async def test_a_child_and_its_link_are_created_together(self, history: Any) -> None:
        parent = await self.running_parent(history)
        child, delegation = child_of(parent)

        assert await history.create_child(child, delegation) is True

        stored = await history.get(child.execution_id)
        assert stored == child
        assert stored.parent == ParentLink(parent.execution_id, 1, 1)
        assert stored.status is S.RUNNING
        assert (await history.get(parent.execution_id)).parent is None
        (listed,) = await history.list_delegations(parent.execution_id)
        assert listed == delegation
        assert (listed.state, listed.dispatched) == (DelegationState.CREATED, False)

    async def test_the_parent_filter_follows_the_link_never_the_correlation_id(
        self, history: Any
    ) -> None:
        parent = await self.running_parent(history)
        child, delegation = child_of(parent)
        await history.create_child(child, delegation)
        stranger = replace(make_record(), correlation_id=parent.correlation_id)  # same correlation
        await history.record_started(stranger)
        other = await self.running_parent(history)

        found = await history.list(ExecutionQuery(parent_execution_id=parent.execution_id))
        assert [r.execution_id for r in found.items] == [child.execution_id]
        assert found.total == 1
        assert (await history.get(stranger.execution_id)).parent is None
        empty = await history.list(ExecutionQuery(parent_execution_id=other.execution_id))
        assert (empty.items, empty.total) == ((), 0)
        everything = await history.list(ExecutionQuery(limit=100))
        assert everything.total == 4  # parent, child, stranger, other

    async def test_a_child_is_not_created_under_a_parent_that_has_ended(self, history: Any) -> None:
        parent = await self.running_parent(history)
        await history.record_finished(parent.execution_id, completed())
        child, delegation = child_of(parent)

        assert await history.create_child(child, delegation) is False

        assert await history.get(child.execution_id) is None
        assert await history.list_delegations(parent.execution_id) == ()

    async def test_a_sequence_is_allocated_once_and_the_loser_leaves_nothing(
        self, history: Any
    ) -> None:
        parent = await self.running_parent(history)
        first, first_link = child_of(parent, 1)
        second, second_link = child_of(parent, 1)  # the same sequence again
        await history.create_child(first, first_link)

        with pytest.raises(ExecutionIdConflictError):
            await history.create_child(second, second_link)

        assert await history.get(second.execution_id) is None  # all or nothing
        assert len(await history.list_delegations(parent.execution_id)) == 1

    async def test_a_child_belongs_to_one_delegation(self, history: Any) -> None:
        parent = await self.running_parent(history)
        child, delegation = child_of(parent, 1)
        await history.create_child(child, delegation)
        again = replace(delegation, sequence=2)
        again_child = replace(child, parent=ParentLink(parent.execution_id, 2, 1))

        with pytest.raises(ExecutionIdConflictError):
            await history.create_child(again_child, again)

        assert len(await history.list_delegations(parent.execution_id)) == 1

    @pytest.mark.parametrize(
        "mismatch", ["no-link", "wrong-child", "wrong-sequence", "not-running"]
    )
    async def test_a_child_must_match_its_delegation(self, history: Any, mismatch: str) -> None:
        parent = await self.running_parent(history)
        child, delegation = child_of(parent)
        if mismatch == "no-link":
            child = replace(child, parent=None)
        elif mismatch == "wrong-child":
            delegation = replace(delegation, child_execution_id=uuid4())
        elif mismatch == "wrong-sequence":
            child = replace(child, parent=ParentLink(parent.execution_id, 9, 1))
        else:
            child = child.finish(completed())
        with pytest.raises(ValueError, match="child"):
            await history.create_child(child, delegation)
        assert await history.get(child.execution_id) is None

    # --- the start mark ----------------------------------------------------------------------

    async def test_the_start_mark_is_stored_once(self, history: Any) -> None:
        parent = await self.running_parent(history)
        child, delegation = child_of(parent)
        await history.create_child(child, delegation)
        mark = T0 + timedelta(seconds=2)

        assert await history.mark_delegation_started(child.execution_id, mark) is True
        assert await history.mark_delegation_started(child.execution_id, mark) is False

        (stored,) = await history.list_delegations(parent.execution_id)
        assert (stored.state, stored.started_at, stored.dispatched) == (
            DelegationState.STARTED,
            mark,
            True,
        )

    async def test_an_unknown_or_ended_child_cannot_be_marked(self, history: Any) -> None:
        assert await history.mark_delegation_started(uuid4(), T0) is False
        parent = await self.running_parent(history)
        child, delegation = child_of(parent)
        await history.create_child(child, delegation)
        await history.record_finished(child.execution_id, failed())
        assert await history.mark_delegation_started(child.execution_id, T0) is False

    # --- resolution --------------------------------------------------------------------------

    @pytest.mark.parametrize(
        ("started", "outcome", "expected", "code"),
        [
            (True, completed(), Outcome.SUCCEEDED, None),
            (True, failed(), Outcome.FAILED, "AGENT_EXECUTION_FAILED"),
            (True, failed(status=S.TIMED_OUT, code="AGENT_TIMEOUT"), Outcome.TIMED_OUT,
             "AGENT_TIMEOUT"),
            (True, failed(status=S.CANCELLED, code="REQUEST_CANCELLED"), Outcome.CANCELLED,
             "REQUEST_CANCELLED"),
            (False, failed(), Outcome.NOT_DISPATCHED, "AGENT_EXECUTION_FAILED"),
        ],
    )  # fmt: skip
    async def test_the_childs_terminal_write_resolves_its_delegation(
        self, history: Any, started: bool, outcome: Any, expected: Outcome, code: str | None
    ) -> None:
        parent = await self.running_parent(history)
        child, delegation = child_of(parent)
        await history.create_child(child, delegation)
        if started:
            await history.mark_delegation_started(child.execution_id, T0)

        assert await history.record_finished(child.execution_id, outcome) is True

        (stored,) = await history.list_delegations(parent.execution_id)
        assert (stored.state, stored.outcome, stored.error_code) == (
            DelegationState.RESOLVED,
            expected,
            code,
        )
        assert stored.completed_at is not None
        assert stored.child_execution_id == child.execution_id

    async def test_a_second_finish_changes_nothing(self, history: Any) -> None:
        parent = await self.running_parent(history)
        child, delegation = child_of(parent)
        await history.create_child(child, delegation)
        await history.mark_delegation_started(child.execution_id, T0)
        await history.record_finished(child.execution_id, completed())
        before = await history.list_delegations(parent.execution_id)

        assert await history.record_finished(child.execution_id, failed()) is False

        assert await history.list_delegations(parent.execution_id) == before

    # --- refusals ----------------------------------------------------------------------------

    async def test_a_refusal_belongs_to_the_parent_and_creates_no_child(self, history: Any) -> None:
        parent = await self.running_parent(history)
        refusal = refusal_of(parent, 1)

        assert await history.record_refusal(refusal) is True

        (stored,) = await history.list_delegations(parent.execution_id)
        assert stored == refusal
        assert (stored.child_execution_id, stored.dispatched, stored.outcome) == (
            None,
            False,
            Outcome.NOT_DISPATCHED,
        )
        assert stored.error_code == "DELEGATE_NOT_PERMITTED"
        listed = await history.list(ExecutionQuery(parent_execution_id=parent.execution_id))
        assert listed.total == 0
        assert (await history.list(ExecutionQuery(limit=100))).total == 1  # only the parent

    async def test_a_refusal_after_the_parent_ended_is_not_recorded(self, history: Any) -> None:
        parent = await self.running_parent(history)
        await history.record_finished(parent.execution_id, failed())
        assert await history.record_refusal(refusal_of(parent, 1)) is False
        assert await history.list_delegations(parent.execution_id) == ()

    async def test_refusals_and_children_share_one_sequence(self, history: Any) -> None:
        parent = await self.running_parent(history)
        child, delegation = child_of(parent, 2)
        await history.record_refusal(refusal_of(parent, 1))
        await history.create_child(child, delegation)
        with pytest.raises(ExecutionIdConflictError):
            await history.record_refusal(refusal_of(parent, 2))
        assert [d.sequence for d in await history.list_delegations(parent.execution_id)] == [1, 2]

    async def test_a_refusal_cannot_name_a_child(self, history: Any) -> None:
        parent = await self.running_parent(history)
        child, delegation = child_of(parent)
        with pytest.raises(ValueError, match="refusal"):
            await history.record_refusal(delegation)
        assert child is not None

    # --- reconciliation ----------------------------------------------------------------------

    def stale_family(self) -> dict[str, Any]:
        return {"started_at": T0 - timedelta(hours=1), "deadline_seconds": 30}

    async def test_a_started_child_that_was_interrupted_has_an_unknown_outcome(
        self, history: Any
    ) -> None:
        parent = await self.running_parent(history, **self.stale_family())
        child, delegation = child_of(parent, **self.stale_family())
        await history.create_child(child, delegation)
        await history.mark_delegation_started(child.execution_id, T0)

        assert await history.reconcile_stale(timedelta(seconds=60)) == 2  # child and parent

        (stored,) = await history.list_delegations(parent.execution_id)
        assert (stored.state, stored.outcome, stored.error_code) == (
            DelegationState.RESOLVED,
            Outcome.OUTCOME_UNKNOWN,
            "EXECUTION_INTERRUPTED",
        )
        assert (await history.get(child.execution_id)).status is S.INTERRUPTED
        assert await history.reconcile_stale(timedelta(seconds=60)) == 0  # repeatable

    async def test_a_child_that_never_started_is_not_dispatched(self, history: Any) -> None:
        parent = await self.running_parent(history, **self.stale_family())
        child, delegation = child_of(parent, **self.stale_family())
        await history.create_child(child, delegation)

        await history.reconcile_stale(timedelta(seconds=60))

        (stored,) = await history.list_delegations(parent.execution_id)
        assert (stored.outcome, stored.error_code, stored.dispatched) == (
            Outcome.NOT_DISPATCHED,
            ERROR_NOT_STARTED,
            False,
        )
        record = await history.get(child.execution_id)
        assert (record.status, record.error_code) == (S.FAILED, ERROR_NOT_STARTED)

    async def test_a_late_write_never_overwrites_a_reconciled_record(self, history: Any) -> None:
        parent = await self.running_parent(history, **self.stale_family())
        child, delegation = child_of(parent, **self.stale_family())
        await history.create_child(child, delegation)
        await history.mark_delegation_started(child.execution_id, T0)
        await history.reconcile_stale(timedelta(seconds=60))
        before = (
            await history.get(child.execution_id),
            await history.list_delegations(parent.execution_id),
        )

        assert await history.record_finished(child.execution_id, completed()) is False
        assert await history.mark_delegation_started(child.execution_id, T0) is False
        assert await history.record_refusal(refusal_of(parent, 5)) is False  # parent ended too

        assert (
            await history.get(child.execution_id),
            await history.list_delegations(parent.execution_id),
        ) == before

    async def test_a_late_start_mark_cannot_follow_reconciliation_of_an_unstarted_child(
        self, history: Any
    ) -> None:
        parent = await self.running_parent(history, **self.stale_family())
        child, delegation = child_of(parent, **self.stale_family())
        await history.create_child(child, delegation)
        await history.reconcile_stale(timedelta(seconds=60))

        assert await history.mark_delegation_started(child.execution_id, T0) is False
        (stored,) = await history.list_delegations(parent.execution_id)
        assert stored.outcome is Outcome.NOT_DISPATCHED

    async def test_unrelated_records_are_not_reconciled_with_a_running_family(
        self, history: Any
    ) -> None:
        parent = await self.running_parent(history, started_at=T0 + timedelta(days=3650))
        child, delegation = child_of(parent, started_at=T0 + timedelta(days=3650))
        await history.create_child(child, delegation)
        assert await history.reconcile_stale(timedelta(seconds=60)) == 0
        assert (await history.get(child.execution_id)).status is S.RUNNING

    # --- retries and compensation (M6 Phase 5) -----------------------------------------------

    async def first_attempt(
        self, history: Any, parent: ExecutionRecord, second: DelegationRecord
    ) -> DelegationRecord:
        """Attempt 1 of the step that ``second`` retries: refused, so it has no child."""
        failed_attempt = DelegationRecord(
            parent_execution_id=parent.execution_id,
            sequence=1,
            depth=1,
            agent_key=second.agent_key,
            created_at=T0,
            step=second.step,
            version=second.version,
        ).refused("PERSISTENCE_UNAVAILABLE", T0 + timedelta(seconds=1))
        assert await history.record_refusal(failed_attempt) is True
        return failed_attempt

    async def test_a_retry_is_its_own_record_linked_to_the_attempt_it_follows(
        self, history: Any
    ) -> None:
        parent = await self.running_parent(history)
        child, second = child_of(parent, 2)
        first = await self.first_attempt(history, parent, second)  # a refusal has no child
        retry = replace(second, attempt=2, retry_of=1)

        assert await history.create_child(child, retry) is True

        original, again = await history.list_delegations(parent.execution_id)
        assert original == first
        assert (original.attempt, original.retry_of, original.child_execution_id) == (1, None, None)
        assert (again.attempt, again.retry_of, again.mode) == (2, 1, DelegationMode.FORWARD)
        assert again.child_execution_id == child.execution_id

    @pytest.mark.parametrize(
        "change",
        [
            {"retry_of": 7},  # names nothing
            {"retry_of": 1, "step": "other-step"},  # a different step
            {"retry_of": 1, "agent_key": "other-agent"},  # a different agent
            {"retry_of": 1, "attempt": 3},  # skips an attempt
        ],
        ids=["missing", "step", "agent", "skipped"],
    )
    async def test_a_retry_that_does_not_follow_its_attempt_is_refused_and_leaves_nothing(
        self, history: Any, change: dict[str, Any]
    ) -> None:
        parent = await self.running_parent(history)
        child, second = child_of(parent, 2)
        await self.first_attempt(history, parent, second)

        with pytest.raises(ValueError, match=r"retry|compensation"):  # at construction or storage
            await history.create_child(child, replace(second, **({"attempt": 2} | change)))

        assert await history.get(child.execution_id) is None
        assert len(await history.list_delegations(parent.execution_id)) == 1

    async def test_a_compensation_names_the_forward_delegation_it_undoes(
        self, history: Any
    ) -> None:
        parent = await self.running_parent(history)
        forward, forward_link = child_of(parent, 1)
        await history.create_child(forward, forward_link)
        await history.mark_delegation_started(forward.execution_id, T0)
        await history.record_finished(forward.execution_id, completed())
        undo, undo_link = child_of(parent, 2)
        undo_link = replace(undo_link, mode=DelegationMode.COMPENSATION, compensates=1)

        assert await history.create_child(undo, undo_link) is True

        _, stored = await history.list_delegations(parent.execution_id)
        assert (stored.mode, stored.compensates, stored.attempt) == (
            DelegationMode.COMPENSATION,
            1,
            1,
        )
        again, third = child_of(parent, 3)
        with pytest.raises(ValueError, match=r"retry|compensation"):
            await history.create_child(
                again, replace(third, mode=DelegationMode.COMPENSATION, compensates=2)
            )  # names a delegation that is itself a compensation: not a forward one

    async def test_a_compensation_may_undo_a_forward_delegation_of_another_parent(
        self, history: Any
    ) -> None:
        """After a resume the new root undoes a step the earlier root completed (M6 Phase 6)."""
        earlier = await self.running_parent(history)
        forward, forward_link = child_of(earlier, 1)
        await history.create_child(forward, forward_link)
        await history.mark_delegation_started(forward.execution_id, T0)
        await history.record_finished(forward.execution_id, completed())
        later = await self.running_parent(history)
        undo, undo_link = child_of(later, 1)
        link = replace(
            undo_link,
            mode=DelegationMode.COMPENSATION,
            compensates=1,
            compensates_execution_id=earlier.execution_id,
        )

        assert await history.create_child(undo, link) is True

        (stored,) = await history.list_delegations(later.execution_id)
        assert (stored.mode, stored.compensates, stored.compensates_execution_id) == (
            DelegationMode.COMPENSATION,
            1,
            earlier.execution_id,
        )
        again, second = child_of(later, 2)
        for wrong in (
            {"compensates": 9},  # no such delegation under that parent
            {"compensates_execution_id": later.execution_id},  # "elsewhere" is another parent
            {"compensates": 1, "compensates_execution_id": UUID(int=77)},  # an unknown parent
        ):
            change = {
                "mode": DelegationMode.COMPENSATION,
                "compensates": 1,
                "compensates_execution_id": earlier.execution_id,
            } | wrong
            with pytest.raises(ValueError, match=r"retry|compensation|inconsistent"):
                await history.create_child(again, replace(second, **change))
        assert len(await history.list_delegations(later.execution_id)) == 1

    async def test_a_retry_chain_is_reconciled_without_starting_anything(
        self, history: Any
    ) -> None:
        parent = await self.running_parent(history, **self.stale_family())
        child, second = child_of(parent, 2, **self.stale_family())
        first = await self.first_attempt(history, parent, second)
        await history.create_child(child, replace(second, attempt=2, retry_of=1))
        await history.mark_delegation_started(child.execution_id, T0)

        await history.reconcile_stale(timedelta(seconds=60))
        once = await history.list_delegations(parent.execution_id)
        assert await history.reconcile_stale(timedelta(seconds=60)) == 0  # repeat: nothing changes
        assert await history.list_delegations(parent.execution_id) == once

        assert once[0] == first  # the earlier attempt keeps its own outcome
        assert (once[1].attempt, once[1].retry_of, once[1].outcome) == (
            2,
            1,
            Outcome.OUTCOME_UNKNOWN,
        )

    def test_uuid_is_used(self) -> None:
        assert UUID(int=1)
