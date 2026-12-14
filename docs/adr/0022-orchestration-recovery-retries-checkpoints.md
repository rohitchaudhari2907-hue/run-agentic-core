# ADR-0022: Orchestration recovery, retries, idempotency and checkpoints

Status: Accepted (M6 Phase 0)

## Context
ADR-0017 and ADR-0019 record model attempts and tool calls before dispatch and never replay an ambiguous one. M6 adds child runs, retries and resume. Trusted Python code can perform I/O that RUN never records, and history deliberately holds no payloads.

## Decision
- **Three separate durable events:** child created, handler started, external delivery announced. The handler runs only after the start mark is committed, so a missing mark proves it never ran. A missing tool or model record proves nothing.
- **Reconcile from knowledge first:** a terminal child decides its delegation; an unstarted one is `not_dispatched`; only a started child with no terminal state is `outcome_unknown`.
- **Retries:** delegations are retried only for transient failures before the handler started. The M4 gateway retry contract is unchanged; tools are not retried. An idempotent flag or an idempotency key alone never justifies replay.
- **Resume** is for `workflow` runs whose started leaf steps all succeeded with retained output; anything else is `blocked`, and blocked is final in M6. One caller claims a run by compare-and-swap; a fencing number guards every later write.
- **Checkpoints** hold the root input and successful step outputs only, in their own tables, bounded, and never in history or logs. They are **kept** while a run is `running`, or `suspended` and therefore eligible for resume, and **cleared** when it becomes `completed`, `failed`, `blocked` or `expired`. A run expires a fixed retention after it was created.
- **A failed parallel branch** stops new branches from starting. Branches already started are bounded by the execution's shared deadline.
- **Tree budget** uses a durable reservation per attempt, made with the attempt announcement.
- **Three separate mechanisms**, never treated as one another:
  1. *request deduplication*: the same scoped key and fingerprint returns the original execution ID and its current status, also while it is running, and starts nothing; a different fingerprint conflicts;
  2. *completed-step reuse*: a resume does not execute a step that already succeeded;
  3. *external side-effect deduplication*: only the target can refuse a second delivery. RUN does not provide it in M6 (specification 006, section 11.3 holds the contract).
- **Blocked is final.** An operator inspects the target. A fresh submission is a new run and can repeat a side effect.

## Consequences
+ A crash never leads to a silent second write, and concurrent resumes run a step once.
+ Payload storage is small, temporary and separate.
- Some runs that were in fact safe are blocked.
- A blocked run has to be restarted as a new execution after a manual check.
- A duplicate request learns the execution ID and status, never the output: a client that lost the response cannot get it back.
- Neither mechanism 1 nor 2 protects a target against a fresh submission, an expired key or a blocked run that is restarted.
- Checkpoint clearing is logical only; backups and the write-ahead log may retain payloads.
- Every delegation costs two or three short transactions.
