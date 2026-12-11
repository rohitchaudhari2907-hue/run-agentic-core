# ADR-0017: Durable model attempts, usage semantics and the crash boundary (revision 0002)

Status: Accepted (M4 Phase 2)

## Context
Execution history (ADR-0014) recorded one row per run and forbade usage on failed runs. A model run
can involve several provider calls (retries, fallback), a call can be billed although the run fails,
and a crash can leave a call outstanding. History must stay truthful: unknown is not zero, an
estimate is not a measurement, and a missing response never proves that a call was not sent.

## Decision
- **Revision 0002** adds nullable model columns to `agent_executions` (provider, model, response model, attempt count, fallback flag, usage status, estimated cost and its price table), widens the token CHECK to every terminal status, and adds `agent_execution_attempts`. All revision-0001 rows stay valid and are not backfilled.
- **Usage** columns hold provider-reported counts (`NULL` = not reported). **Cost** is an estimate from an operator price table, always stored with the table identifier, present only when usage is known; a partial sum is never stored as the cost. Execution `usage_status` is `reported`, `partial`, `unknown` or `none`.
- **Crash boundary.** The attempt is inserted `in_flight` in its own short transaction **before** the provider is called (fail closed: no durable record, no call). No transaction spans the call. Attempt *results* become durable at finalisation, in the same transaction as the compare-and-swap that ends the execution; only the swap winner writes attempts, so repeated or racing finalisation cannot duplicate attempts or charges. A trigger allows exactly one `in_flight` -> resolved transition.
- **After a crash** reconciliation resolves unresolved attempts as `outcome_unknown` with `dispatched = true` ("sent or possibly sent"), unknown usage, no cost and no invented duration, and totals come only from durable data. `dispatched = false` exists only for positive evidence (pre-flight refusal, or the announcement could not be stored). Nothing is replayed.
- **The window between announcement and invocation.** The announcement is committed before the provider is called, so a process that dies after the commit but before the request leaves leaves exactly the history of one that died while the provider was answering. Reconciliation cannot tell them apart and does not try: both attempts become `outcome_unknown`, `dispatched = true`, usage and cost unknown, no duration (tested identically on both adapters). Choosing "not dispatched" would risk hiding a billable call; choosing "dispatched" only over-reports possibility.
- **Two different "unknowns".** The *execution* is `interrupted`: nobody knows how the run ended. Its *attempt* is `outcome_unknown`: nobody knows whether that call was sent, what it returned or what it cost. An execution can also fail with `LLM_OUTCOME_UNKNOWN` after a live process saw the connection break, in which case the execution is `failed` and the attempt is `outcome_unknown`. Neither is ever replayed.
- **Compatibility.** The application requires exactly `0002`; an M3 database is refused until migrated explicitly. Downgrade drops the attempts and failed-run usage and runs only behind the disposable-database guard.
- Attempts hold identifiers, numbers, outcomes and safe codes only: no prompt, input, output, refusal text or provider error message.

## Consequences
+ A crash never hides that a billable call may have happened, and never fabricates its result.
+ History can answer "which model, how many calls, what was reported, what is it estimated to cost".
- Results of earlier attempts of a crashed execution are lost (read as unknown): persisting each result immediately would cost one more write per attempt and can be added later without a schema change.
- One extra short write before every provider call.
