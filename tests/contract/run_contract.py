"""Reusable RunRepository contract suite (M6 Phase 6).

Subclass :class:`RunContract` and provide a ``history`` fixture: a fresh, empty repository that is
an ``ExecutionHistoryRepository``, a ``DelegationRepository`` **and** a ``RunRepository``. The
in-memory and PostgreSQL adapters pass this exact suite; the subclass name states which one.

Times are real (``now``): PostgreSQL decides expiry with the database clock.
"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from delegation_contract import child_of
from support.executions import S, completed, failed, make_record

from run_agentic.domain.executions import ExecutionRecord, StepCheckpoint
from run_agentic.domain.json_types import freeze_json_object
from run_agentic.domain.llm import AttemptOutcome, AttemptRecord, ModelRef, UsageReport
from run_agentic.domain.runs import (
    AttemptReservation,
    ClaimKind,
    NewRun,
    RequestClaim,
    RootStartKind,
    RunState,
    request_fingerprint,
    request_key_hash,
)

MODEL = ModelRef("fake", "echo")


def now() -> datetime:
    return datetime.now(UTC)


def new_run(record: ExecutionRecord, *, minutes: float = 60, budget: int | None = None) -> NewRun:
    return NewRun(
        expires_at=record.started_at + timedelta(minutes=minutes),
        max_depth=3,
        max_delegations=16,
        max_parallel=4,
        budget_micros=budget,
        input_payload=freeze_json_object({"q": "hello"}),
    )


def claim_of(
    key: str, record: ExecutionRecord, *, body: str = "a", seconds: float = 3600
) -> RequestClaim:
    return RequestClaim(
        request_key_hash(key),
        request_fingerprint(None, {"q": body}),
        record.started_at + timedelta(seconds=seconds),
    )


class RunContract:
    @pytest.fixture
    def history(self) -> Any:
        raise NotImplementedError

    async def start_run(
        self, history: Any, *, agent_id: UUID | None = None, **run: Any
    ) -> ExecutionRecord:
        record = make_record(agent_id=agent_id, started_at=now())
        started = await history.start_root(record, run=new_run(record, **run))
        assert started.kind is RootStartKind.NEW
        return record

    async def step(self, history: Any, root: ExecutionRecord, sequence: int, *, done: bool = True):  # type: ignore[no-untyped-def]
        """A child of ``root`` that started and (by default) succeeded, retaining its output."""
        child, delegation = child_of(root, sequence, started_at=now())
        assert await history.create_child(child, delegation)
        assert await history.mark_delegation_started(child.execution_id, now())
        if done:
            run = await history.get_run(root.execution_id)
            checkpoint = StepCheckpoint(
                run.run_id, run.fencing, delegation.step, freeze_json_object({"answer": sequence})
            )
            outcome = replace(completed(), checkpoint=checkpoint)
            assert await history.record_finished(child.execution_id, outcome)
        return child

    # --- the first write -------------------------------------------------------------------

    async def test_the_first_request_stores_its_run_and_the_input_checkpoint(
        self, history: Any
    ) -> None:
        record = await self.start_run(history)
        run = await history.get_run(record.execution_id)
        assert (run.state, run.fencing, run.ordinal, run.owner_execution_id) == (
            RunState.RUNNING,
            1,
            1,
            record.execution_id,
        )
        assert run.resumed_from is None
        assert (await history.run_of(record.execution_id)) == run
        checkpoints = await history.load_checkpoints(run.run_id)
        assert checkpoints.run_input == {"q": "hello"}
        assert dict(checkpoints.outputs) == {}

    async def test_a_repeated_key_and_request_returns_the_original_and_stores_nothing(
        self, history: Any
    ) -> None:
        first = make_record(started_at=now())
        second = make_record(agent_id=first.agent_id, started_at=now())
        one = await history.start_root(first, request=claim_of("key-12345678", first))
        again = await history.start_root(second, request=claim_of("key-12345678", second))
        assert one.kind is RootStartKind.NEW
        assert (again.kind, again.execution_id, again.status) == (
            RootStartKind.DUPLICATE,
            first.execution_id,
            S.RUNNING,  # whatever the original's status, including still running
        )
        assert await history.get(second.execution_id) is None  # no second execution exists
        await history.record_finished(first.execution_id, completed())
        later = await history.start_root(
            make_record(agent_id=first.agent_id, started_at=now()),
            request=claim_of("key-12345678", first),
        )
        assert (later.kind, later.execution_id, later.status) == (
            RootStartKind.DUPLICATE,
            first.execution_id,
            S.COMPLETED,
        )

    async def test_the_same_key_with_another_request_conflicts_without_disclosing_it(
        self, history: Any
    ) -> None:
        first = make_record(started_at=now())
        await history.start_root(first, request=claim_of("key-12345678", first))
        other = make_record(agent_id=first.agent_id, started_at=now())
        clash = await history.start_root(other, request=claim_of("key-12345678", other, body="b"))
        assert clash.kind is RootStartKind.CONFLICT
        assert clash.execution_id is None  # the original is not disclosed
        assert await history.get(other.execution_id) is None

    async def test_a_key_is_scoped_to_its_agent(self, history: Any) -> None:
        one, two = make_record(started_at=now()), make_record(started_at=now())
        assert (
            await history.start_root(one, request=claim_of("key-12345678", one))
        ).kind is RootStartKind.NEW
        assert (
            await history.start_root(two, request=claim_of("key-12345678", two))
        ).kind is RootStartKind.NEW

    async def test_simultaneous_first_requests_start_exactly_one_execution(
        self, history: Any
    ) -> None:
        agent = uuid4()
        records = [make_record(agent_id=agent, started_at=now()) for _ in range(8)]
        results = await asyncio.gather(
            *(history.start_root(r, request=claim_of("key-12345678", r)) for r in records)
        )
        winners = [r for r in results if r.kind is RootStartKind.NEW]
        assert len(winners) == 1
        assert {r.execution_id for r in results if r.kind is RootStartKind.DUPLICATE} == {
            winners[0].execution_id
        }
        stored = [r for r in records if await history.get(r.execution_id) is not None]
        assert [r.execution_id for r in stored] == [winners[0].execution_id]

    async def test_an_expired_key_is_new_but_a_running_original_still_holds_it(
        self, history: Any
    ) -> None:
        old = make_record(started_at=now() - timedelta(hours=1))
        await history.start_root(old, request=claim_of("key-12345678", old, seconds=60))
        fresh = make_record(agent_id=old.agent_id, started_at=now())
        held = await history.start_root(fresh, request=claim_of("key-12345678", fresh))
        assert held.kind is RootStartKind.DUPLICATE  # expired, but the original is still running
        await history.record_finished(old.execution_id, completed())
        taken = await history.start_root(fresh, request=claim_of("key-12345678", fresh))
        assert taken.kind is RootStartKind.NEW  # after expiry the key is new
        again = make_record(agent_id=old.agent_id, started_at=now())
        assert (
            await history.start_root(again, request=claim_of("key-12345678", again))
        ).execution_id == fresh.execution_id

    # --- checkpoints and the end of a run --------------------------------------------------

    async def test_a_steps_output_is_stored_with_its_success_or_not_at_all(
        self, history: Any
    ) -> None:
        root = await self.start_run(history)
        child = await self.step(history, root, 1)
        run = await history.get_run(root.execution_id)
        assert dict((await history.load_checkpoints(run.run_id)).outputs) == {
            "step-1": {"answer": 1}
        }
        assert (await history.get(child.execution_id)).status is S.COMPLETED
        stale, delegation = child_of(root, 2, started_at=now())
        await history.create_child(stale, delegation)
        await history.mark_delegation_started(stale.execution_id, now())
        wrong = StepCheckpoint(run.run_id, run.fencing + 1, "step-2", {"answer": 2})
        outcome = replace(completed(), checkpoint=wrong)
        assert not await history.record_finished(stale.execution_id, outcome)
        assert (await history.get(stale.execution_id)).status is S.RUNNING  # nothing was written
        assert "step-2" not in (await history.load_checkpoints(run.run_id)).outputs

    async def test_a_completed_run_clears_its_checkpoints(self, history: Any) -> None:
        root = await self.start_run(history)
        await self.step(history, root, 1)
        await history.record_finished(root.execution_id, completed())
        run = await history.get_run(root.execution_id)
        assert run.state is RunState.COMPLETED
        checkpoints = await history.load_checkpoints(run.run_id)
        assert checkpoints.run_input is None
        assert dict(checkpoints.outputs) == {}

    async def test_a_definitive_failure_fails_the_run_and_clears_it(self, history: Any) -> None:
        root = await self.start_run(history)
        await self.step(history, root, 1)
        await history.record_finished(root.execution_id, failed())
        run = await history.get_run(root.execution_id)
        assert run.state is RunState.FAILED
        assert (await history.load_checkpoints(run.run_id)).run_input is None

    async def test_a_timeout_after_only_successful_steps_suspends_and_keeps_the_checkpoints(
        self, history: Any
    ) -> None:
        root = await self.start_run(history)
        await self.step(history, root, 1)
        await history.record_finished(root.execution_id, failed(status=S.TIMED_OUT))
        run = await history.get_run(root.execution_id)
        assert run.state is RunState.SUSPENDED
        checkpoints = await history.load_checkpoints(run.run_id)
        assert checkpoints.run_input == {"q": "hello"}
        assert dict(checkpoints.outputs) == {"step-1": {"answer": 1}}

    async def test_a_started_step_without_success_blocks_the_run_and_clears_it(
        self, history: Any
    ) -> None:
        root = await self.start_run(history)
        await self.step(history, root, 1)
        await self.step(history, root, 2, done=False)  # started, never finished
        await history.record_finished(root.execution_id, failed(status=S.TIMED_OUT))
        run = await history.get_run(root.execution_id)
        assert run.state is RunState.BLOCKED
        assert (await history.load_checkpoints(run.run_id)).run_input is None

    async def test_reconciliation_settles_a_crashed_run_by_what_started(self, history: Any) -> None:
        past = now() - timedelta(hours=1)
        safe = make_record(started_at=past)
        await history.start_root(safe, run=new_run(safe))
        done, delegation = child_of(safe, 1, started_at=past)
        await history.create_child(done, delegation)
        await history.mark_delegation_started(done.execution_id, past)
        run = await history.get_run(safe.execution_id)
        checkpoint = StepCheckpoint(run.run_id, 1, delegation.step, {"answer": 1})
        await history.record_finished(
            done.execution_id,
            replace(completed(), checkpoint=checkpoint),
        )
        unstarted, pending = child_of(safe, 2, started_at=past)
        await history.create_child(unstarted, pending)  # created, never started: not dispatched
        unsafe = make_record(started_at=past)
        await history.start_root(unsafe, run=new_run(unsafe))
        running, started = child_of(unsafe, 1, started_at=past)
        await history.create_child(running, started)
        await history.mark_delegation_started(running.execution_id, past)  # may have run
        assert await history.reconcile_stale(timedelta(0)) >= 3
        assert (await history.get_run(safe.execution_id)).state is RunState.SUSPENDED
        assert (await history.get_run(unsafe.execution_id)).state is RunState.BLOCKED
        assert dict((await history.load_checkpoints(safe.execution_id)).outputs) == {
            "step-1": {"answer": 1}
        }
        assert await history.reconcile_stale(timedelta(0)) == 0  # repeating changes nothing
        assert (await history.get_run(safe.execution_id)).state is RunState.SUSPENDED

    # --- resume ----------------------------------------------------------------------------

    async def suspended(self, history: Any, **run: Any) -> ExecutionRecord:
        root = await self.start_run(history, **run)
        await self.step(history, root, 1)
        await history.record_finished(root.execution_id, failed(status=S.TIMED_OUT))
        assert (await history.get_run(root.execution_id)).state is RunState.SUSPENDED
        return root

    def resumer(self, root: ExecutionRecord) -> ExecutionRecord:
        return make_record(agent_id=root.agent_id, started_at=now())

    async def test_one_resume_wins_and_the_others_are_told_why(self, history: Any) -> None:
        root = await self.suspended(history)
        records = [self.resumer(root) for _ in range(6)]
        claims = await asyncio.gather(
            *(history.claim_resume(root.execution_id, r, now()) for r in records)
        )
        won = [(r, c) for r, c in zip(records, claims, strict=True) if c.kind is ClaimKind.CLAIMED]
        assert len(won) == 1
        winner, claim = won[0]
        assert (claim.run.fencing, claim.run.ordinal, claim.run.owner_execution_id) == (
            2,
            2,
            winner.execution_id,
        )
        assert claim.run.resumed_from == root.execution_id
        assert {c.kind for c in claims} == {ClaimKind.CLAIMED, ClaimKind.IN_PROGRESS}
        assert all(
            c.run.owner_execution_id == winner.execution_id
            for c in claims
            if c.kind is ClaimKind.IN_PROGRESS
        )
        stored = [r for r in records if await history.get(r.execution_id) is not None]
        assert [r.execution_id for r in stored] == [winner.execution_id]  # only the winner exists
        assert (await history.run_of(winner.execution_id)).run_id == root.execution_id
        assert (await history.run_of(root.execution_id)).run_id == root.execution_id
        assert (await history.get(winner.execution_id)).status is S.RUNNING

    async def test_a_resume_counts_the_delegations_already_made(self, history: Any) -> None:
        root = await self.suspended(history)
        claim = await history.claim_resume(root.execution_id, self.resumer(root), now())
        assert claim.run.delegations_used == 1

    async def test_a_run_that_is_not_waiting_cannot_be_claimed(self, history: Any) -> None:
        running = await self.start_run(history)
        kind = (await history.claim_resume(running.execution_id, self.resumer(running), now())).kind
        assert kind is ClaimKind.NOT_READY
        await history.record_finished(running.execution_id, completed())
        kind = (await history.claim_resume(running.execution_id, self.resumer(running), now())).kind
        assert kind is ClaimKind.COMPLETED
        blocked = await self.start_run(history)
        await self.step(history, blocked, 1, done=False)
        await history.record_finished(blocked.execution_id, failed(status=S.TIMED_OUT))
        kind = (await history.claim_resume(blocked.execution_id, self.resumer(blocked), now())).kind
        assert kind is ClaimKind.BLOCKED
        absent = await history.claim_resume(uuid4(), self.resumer(blocked), now())
        assert absent.kind is ClaimKind.NOT_RESUMABLE

    async def test_a_stale_owner_can_start_and_store_nothing(self, history: Any) -> None:
        root = await self.suspended(history)
        old_fencing = (await history.get_run(root.execution_id)).fencing
        winner = self.resumer(root)
        assert (await history.claim_resume(root.execution_id, winner, now())).kind is (
            ClaimKind.CLAIMED
        )
        late, delegation = child_of(root, 5, started_at=now())
        assert not await history.create_child(late, delegation)  # the old owner is not running
        assert await history.get(late.execution_id) is None
        # an owner that still believes it is running (an injected record) is fenced all the same
        straggler, other = child_of(winner, 1, started_at=now())
        assert await history.create_child(straggler, other)
        await history.mark_delegation_started(straggler.execution_id, now())
        old = StepCheckpoint(root.execution_id, old_fencing, other.step, {"answer": 9})
        outcome = replace(completed(), checkpoint=old)
        assert not await history.record_finished(straggler.execution_id, outcome)
        assert "step-1" in (await history.load_checkpoints(root.execution_id)).outputs
        assert (await history.load_checkpoints(root.execution_id)).outputs["step-1"] == {
            "answer": 1
        }

    async def test_an_expired_run_cannot_be_resumed_and_its_checkpoints_are_cleared(
        self, history: Any
    ) -> None:
        root = make_record(started_at=now() - timedelta(hours=2))
        await history.start_root(root, run=new_run(root, minutes=30))  # expired an hour ago
        await history.record_finished(root.execution_id, failed(status=S.TIMED_OUT))
        assert (await history.get_run(root.execution_id)).state is RunState.SUSPENDED
        assert await history.expire_runs() == 1
        run = await history.get_run(root.execution_id)
        assert run.state is RunState.EXPIRED
        assert (await history.load_checkpoints(run.run_id)).run_input is None
        kind = (await history.claim_resume(root.execution_id, self.resumer(root), now())).kind
        assert kind is ClaimKind.NOT_RESUMABLE
        assert await history.expire_runs() == 0  # repeating changes nothing

    async def test_cleanup_never_touches_a_running_or_unexpired_run(self, history: Any) -> None:
        running = make_record(started_at=now() - timedelta(hours=2))
        await history.start_root(running, run=new_run(running, minutes=30))
        suspended = await self.suspended(history)
        assert await history.expire_runs() == 0
        assert (await history.get_run(running.execution_id)).state is RunState.RUNNING
        assert (await history.load_checkpoints(running.execution_id)).run_input == {"q": "hello"}
        assert (await history.get_run(suspended.execution_id)).state is RunState.SUSPENDED

    async def test_an_expired_suspended_run_is_refused_by_the_claim_itself(
        self, history: Any
    ) -> None:
        root = make_record(started_at=now() - timedelta(hours=2))
        await history.start_root(root, run=new_run(root, minutes=30))
        await history.record_finished(root.execution_id, failed(status=S.TIMED_OUT))
        claim = await history.claim_resume(root.execution_id, self.resumer(root), now())
        assert claim.kind is ClaimKind.NOT_RESUMABLE  # no cleanup had run
        assert (await history.get_run(root.execution_id)).state is RunState.EXPIRED

    async def test_a_suspended_run_can_be_blocked_once_and_its_payloads_are_cleared(
        self, history: Any
    ) -> None:
        root = await self.suspended(history)
        assert await history.roots(root.execution_id) == (root.execution_id,)
        assert await history.block_run(root.execution_id)
        run = await history.get_run(root.execution_id)
        assert run.state is RunState.BLOCKED
        loaded = await history.load_checkpoints(root.execution_id)
        assert (loaded.run_input, dict(loaded.outputs)) == (None, {})
        assert not await history.block_run(root.execution_id)  # final: nothing more to change
        claim = await history.claim_resume(root.execution_id, self.resumer(root), now())
        assert claim.kind is ClaimKind.BLOCKED

    async def test_the_roots_of_a_run_are_listed_oldest_first(self, history: Any) -> None:
        root = await self.suspended(history)
        resumer = self.resumer(root)
        await history.claim_resume(root.execution_id, resumer, now())
        assert await history.roots(root.execution_id) == (root.execution_id, resumer.execution_id)

    # --- budget reservations ---------------------------------------------------------------

    async def attempt(self, history: Any, owner: ExecutionRecord, number: int, micros: int) -> bool:
        return bool(
            await history.record_attempt_started(
                owner.execution_id,
                number,
                MODEL,
                now(),
                reservation=AttemptReservation(owner.execution_id, micros),
            )
        )

    async def test_reservations_are_durable_conserved_and_bounded(self, history: Any) -> None:
        root = await self.start_run(history, budget=1000)
        assert await self.attempt(history, root, 1, 600)
        assert not await self.attempt(history, root, 2, 600)  # 1200 > 1000: not dispatched
        assert await self.attempt(history, root, 2, 400)  # exactly the budget
        held = await history.reservations(root.execution_id)
        assert held == {(str(root.execution_id), 1): 600, (str(root.execution_id), 2): 400}
        assert await self.attempt(history, root, 1, 600)  # the same attempt again: idempotent
        assert await history.reservations(root.execution_id) == held

    async def test_a_reservation_is_replaced_by_the_estimate_or_released(
        self, history: Any
    ) -> None:
        root = await self.start_run(history, budget=1000)
        assert await self.attempt(history, root, 1, 600)
        assert await self.attempt(history, root, 2, 300)
        attempts = (
            AttemptRecord(
                number=1,
                model=MODEL,
                dispatched=True,
                outcome=AttemptOutcome.SUCCEEDED,
                started_at=now(),
                duration_ms=1.0,
                usage=UsageReport(input_tokens=5, output_tokens=5),
                estimated_cost_micros=250,
                price_table_id="test-prices",
            ),
            AttemptRecord(
                number=2,
                model=MODEL,
                dispatched=False,
                outcome=AttemptOutcome.REFUSED,
                error_code="LLM_BUDGET_EXCEEDED",
                started_at=now(),
                duration_ms=0.0,
            ),
        )
        outcome = replace(failed(), attempts=attempts)
        await history.record_finished(root.execution_id, outcome)
        assert await history.reservations(root.execution_id) == {
            (str(root.execution_id), 1): 250,
            (str(root.execution_id), 2): 0,
        }

    async def test_an_unknown_outcome_keeps_the_worst_case(self, history: Any) -> None:
        root = await self.start_run(history, budget=1000)
        assert await self.attempt(history, root, 1, 600)
        await history.record_finished(root.execution_id, failed())  # the attempt never resolved
        assert await history.reservations(root.execution_id) == {(str(root.execution_id), 1): 600}

    async def test_a_reservation_for_a_run_that_is_not_running_is_refused(
        self, history: Any
    ) -> None:
        root = await self.start_run(history, budget=1000)
        await self.step(history, root, 1)
        child = (await history.list_delegations(root.execution_id))[0].child_execution_id
        assert child is not None
        await history.record_finished(root.execution_id, failed(status=S.TIMED_OUT))
        record = (await history.get(root.execution_id)).status
        assert record is S.TIMED_OUT
        assert not await history.record_attempt_started(
            root.execution_id,
            1,
            MODEL,
            now(),
            reservation=AttemptReservation(root.execution_id, 10),
        )
