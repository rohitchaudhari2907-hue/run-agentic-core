# ADR-0014: Execution history and stale-run recovery

Status: Accepted (M3)

## Decision
- History records outcomes only (IDs, exact version, runtime type, status, timestamps, duration, token counts, a stable error code) - never inputs, outputs, prompts or stack traces. It is not checkpointing (M6).
- The start record is written before the runtime runs and **fails closed** (503, nothing executed). The terminal write is shielded and bounded; if it fails the caller still receives the result and the row stays `running`.
- Finalisation is a compare-and-swap on `status = 'running'`. Statuses: running, completed, failed, timed_out, cancelled, interrupted. `interrupted` means **the outcome is unknown**; the agent is never replayed and no result or duration is invented.
- Stale `running` rows (deadline plus a grace period, default 300 s, on the database clock) are marked interrupted by one conditional UPDATE, at application startup and by the operator command `python -m run_agentic reconcile-executions [--dry-run]`. The two paths are independent and repeatable; candidates lock in id order, so concurrent reconcilers cannot deadlock. A late finalisation of a reconciled row matches nothing.
- The legacy M1 mock endpoint is not recorded (no registered version to reference).

## Consequences
+ Crash recovery needs no scheduler and is safe from several instances. − A run that finished but could not record its outcome also appears as `interrupted`.
