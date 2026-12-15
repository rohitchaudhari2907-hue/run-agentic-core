"""Durable workflow runs, checkpoints and request keys (specification 006, sections 8, 9 and 11).

A *run* groups the root executions of one declarative ``workflow``: the original and each resume.
It owns the checkpoints (the run input and the output of each step that succeeded), a fencing
number that only the current owner holds, and the fixed limits the run was created with. Nothing
here holds a payload except :class:`NewRun.input_payload` and :class:`StepCheckpoint.payload`,
which only a checkpoint store ever persists: they never reach history, logs or errors.
"""

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from run_agentic.domain.delegation import DelegationMode, DelegationOutcome, DelegationRecord
from run_agentic.domain.executions import ExecutionRecordStatus
from run_agentic.domain.json_types import JsonObject

INPUT_CHECKPOINT: Final = "$input"
"""The checkpoint key of the run input; a step id can never contain ``$``."""
MAX_RETENTION_SECONDS: Final = 7 * 86400
KEY_PATTERN: Final = r"^[A-Za-z0-9._-]{8,128}$"


class RunState(StrEnum):
    RUNNING = "running"
    SUSPENDED = "suspended"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"


CLEARED_STATES: Final = frozenset(
    {RunState.COMPLETED, RunState.FAILED, RunState.BLOCKED, RunState.EXPIRED}
)
"""States whose checkpoint payloads are cleared (set to ``NULL``)."""


@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: UUID
    """The first root execution's ID."""
    agent_id: UUID
    version_id: UUID
    state: RunState
    owner_execution_id: UUID
    """The root execution that may write for the run now."""
    fencing: int
    """Incremented by every resume claim; every owner write is conditional on it."""
    created_at: datetime
    expires_at: datetime
    max_depth: int
    max_delegations: int
    max_parallel: int
    budget_micros: int | None
    delegations_used: int = 0
    """Delegations made by earlier owners; the limit accumulates across resumes."""
    resumed_from: UUID | None = None
    """The previous owner execution of the current owner (``None`` for the original)."""
    ordinal: int = 1
    """1 for the original execution, then one more for each resume."""


@dataclass(frozen=True, slots=True)
class NewRun:
    """Created together with the original root execution."""

    expires_at: datetime
    max_depth: int
    max_delegations: int
    max_parallel: int
    budget_micros: int | None
    input_payload: JsonObject = field(repr=False)


@dataclass(frozen=True, slots=True)
class RequestClaim:
    """A scoped request key. The key and the input are stored only as hashes."""

    key_hash: str
    fingerprint: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class AttemptReservation:
    """The worst-case cost an attempt holds in the run's durable budget (stored with the attempt
    announcement, in the same atomic step)."""

    run_id: UUID
    micros: int


class RootStartKind(StrEnum):
    NEW = "new"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class RootStart:
    kind: RootStartKind
    execution_id: UUID | None = None
    """For a duplicate: the original execution. Never set for a conflict."""
    status: ExecutionRecordStatus | None = None
    run: RunRecord | None = None


class ClaimKind(StrEnum):
    CLAIMED = "claimed"
    NOT_READY = "not_ready"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    NOT_RESUMABLE = "not_resumable"


@dataclass(frozen=True, slots=True)
class ResumeClaim:
    kind: ClaimKind
    run: RunRecord | None = None
    """The run as it is after the claim (``CLAIMED``) or as it was found."""


@dataclass(frozen=True, slots=True)
class RunCheckpoints:
    """What a resume reads: ``None`` when nothing is retained (cleared or expired)."""

    run_input: JsonObject | None = field(default=None, repr=False)
    outputs: Mapping[str, JsonObject] = field(default_factory=dict, repr=False)


def request_key_hash(key: str) -> str:
    return hashlib.sha256(b"run-agentic/request-key/" + key.encode()).hexdigest()


def request_fingerprint(requested_version: int | None, data: Mapping[str, object]) -> str:
    """Hash of the version as sent and the input. Key order does not matter."""
    canonical = json.dumps(
        {"v": requested_version, "i": data}, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(b"run-agentic/request/" + canonical.encode()).hexdigest()


_CLOSED = frozenset({DelegationOutcome.SUCCEEDED, DelegationOutcome.FAILED})


def settle_state(
    status: ExecutionRecordStatus,
    delegations: Sequence[DelegationRecord],
    retained: Collection[str],
) -> RunState:
    """What a root execution's end means for its run (specification 006, section 8).

    * completed -> ``completed``;
    * any started delegation (a step, a retry or a compensation) that did not end definitively,
      or a succeeded step whose output is not retained -> ``blocked``: it may have done its work,
      or its result cannot be recovered. Blocked is final;
    * a definitive error -> ``failed``;
    * a crash, cancellation or timeout with every started step succeeded -> ``suspended``.
    """
    if status is ExecutionRecordStatus.COMPLETED:
        return RunState.COMPLETED
    final: dict[str, DelegationRecord] = {}
    for record in delegations:
        if record.mode is DelegationMode.FORWARD and record.step is not None:
            held = final.get(record.step)
            if held is None or record.attempt > held.attempt:
                final[record.step] = record
    for record in final.values():
        if record.outcome is DelegationOutcome.SUCCEEDED:
            if record.step not in retained:
                return RunState.BLOCKED
        elif record.dispatched and record.outcome not in _CLOSED:
            return RunState.BLOCKED
    for record in delegations:
        undo = record.mode is DelegationMode.COMPENSATION
        if undo and record.dispatched and record.outcome not in _CLOSED:
            return RunState.BLOCKED
    if status is ExecutionRecordStatus.FAILED:
        return RunState.FAILED
    return RunState.SUSPENDED


def blocked_steps(delegations: Sequence[DelegationRecord], retained: Collection[str]) -> list[str]:
    """The steps that make a run blocked, in call order (for the error details)."""
    found: list[str] = []
    final: dict[str, DelegationRecord] = {}
    for record in delegations:
        if record.mode is DelegationMode.FORWARD and record.step is not None:
            held = final.get(record.step)
            if held is None or record.attempt > held.attempt:
                final[record.step] = record
    for step, record in final.items():
        succeeded = record.outcome is DelegationOutcome.SUCCEEDED
        unresolved = record.dispatched and record.outcome not in _CLOSED
        if (succeeded and step not in retained) or (not succeeded and unresolved):
            found.append(step)
    return found
