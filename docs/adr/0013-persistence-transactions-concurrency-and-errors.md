# ADR-0013: Persistence transactions, concurrency and error semantics

Status: Accepted (M3). Extends ADR-0008.

## Decision
- One transaction per port method (`write_tx`: READ COMMITTED; `read_tx`: REPEATABLE READ, READ ONLY, so page items and totals share one snapshot). Nothing is held while an agent runs.
- Writers lock the agent row first (`FOR NO KEY UPDATE`), then version rows by ascending number, so mutations of one agent serialise and cannot deadlock; losers re-read the committed row and see the winner's revision. Unique indexes are only a backstop.
- Error distinctions, with fixed messages and no driver text (`from None`): stale client revision `VersionConflictError` (409); SQLSTATE 40001/40P01 `TransactionAbortedError` (409, retry-safe); connection lost during COMMIT `CommitOutcomeUnknownError` (503, outcome unknown: reload); lock/statement/idle timeouts, pool exhaustion and connection failures `PersistenceUnavailableError` (503); anything else `PersistenceError` (500). Logs carry the exception class and SQLSTATE only.
- No automatic retries: every mutation is a compare-and-swap that clients can safely repeat after a conflict.
- Cancellation (client disconnect, shutdown, timeout) invalidates the connection in a shielded cleanup: no leaked connection, the server rolls back immediately, the pool stays usable.

## Consequences
+ Races are decided by lock order and are tested with independent engines and a deterministic lock queue. − Throughput is limited per agent (intended), not globally.
