# ADR-0020: Orchestration engine: evaluation of LangGraph

Status: Accepted (M6 Phase 0)

## Context
The roadmap requires LangGraph to be evaluated at the start of M6 and adopted only if justified. M6 needs sequential, parallel, conditional and nested execution, handoffs, retries, resume and protection against duplicate side effects, under RUN's existing execution records, deadline, usage accounting, PostgreSQL role model and "never replay what may have been delivered" rule.

## Evaluation
`scripts/spikes/m6_langgraph_spike.py`, run on 2026-12-14 on Windows with Python 3.12, in a separate virtual environment (`langgraph` 1.3.3, `langgraph-checkpoint-sqlite` 3.2.0, `langgraph-checkpoint-postgres` 3.3.0). The project's `pyproject.toml` and `uv.lock` were not changed. The packages were downloaded from PyPI; the run itself refused non-loopback connections and used no model or project database.

One workflow, `lookup` (read) then `record` (write), with a real process kill. `native` is a prototype of the protocol in specification 006, not existing RUN code.

| Scenario | LangGraph | Native prototype | LangGraph nodes over the same ledger |
|---|---|---|---|
| Kill after the write, then resume | completed; **write performed twice** | blocked; one write | blocked; one write |
| Kill before the write, inside the node | completed; one write | **blocked** (cannot prove no delivery) | not run |
| Kill after child creation, before handler start | no such distinction | resumed; one write | not run |
| Two processes resume at once | both completed; **write performed twice** | one refused; one write | not run |
| Node writes then raises `ConnectionError`, `RetryPolicy(max_attempts=3)` | **three writes** (one without a policy) | no retry after start | - |
| Two parallel branches, one fails, then resume | successful branch not repeated | same rule in specification 006 | - |

| Who owns | With LangGraph | What RUN would still need |
|---|---|---|
| Execution IDs | caller supplies `thread_id`; checkpoint IDs are generated | RUN execution, child and run IDs |
| Checkpoints | the saver stores the graph state after each step, readable (the test input was found in it), until `delete_thread` | payload bounds, retention, and history without payloads |
| Recovery | invoking again re-runs any node without a checkpoint; no claim or owner | reconciliation, resume ownership, fencing |
| Retries | per-node policy; its default treats `ConnectionError` as retryable | it must stay off, or it multiplies gateway retries and repeats writes |
| Usage and cost | checkpoint metadata holds `parents`, `source` and `step` only | `AttemptLog`, reservations and budgets, unchanged |

From the installed source (not executed against PostgreSQL): the PostgreSQL saver creates its own four tables with `setup()`, including `CREATE INDEX CONCURRENTLY`, and removes runs with `DELETE`. RUN migrates only through Alembic, and its runtime role has neither DDL nor `DELETE`.

Dependencies brought in include `langchain-core`, `langgraph-sdk` and `langsmith` (a tracing client that is switched on by environment variables; RUN would have to force it off).

## Decision
Do **not** adopt LangGraph in M6. Build the `workflow` runtime on RUN's own execution records.

The part of M6 that is hard is the ledger: proving what started, claiming a resume, refusing to repeat a write, and accounting for cost. The third column shows that LangGraph neither provides it nor conflicts with it: with a ledger added, what remains for LangGraph is scheduling a small, acyclic step list, which `asyncio` covers.

## Consequences
+ No new dependency; one execution model, one history, one retry owner per concern.
- RUN writes and tests its own scheduler for steps, parallel groups and nesting.
- The native rule is stricter: a crash inside a handler blocks the run even when nothing was sent (row 2), where LangGraph would have finished correctly.

## Limits of this evaluation
The open-source library only, synchronous API, SQLite checkpointer. The hosted LangGraph Platform, `AsyncPostgresSaver` on the selector event loop, `interrupt()` and the functional API were not tested. The native column passes partly by construction: it shows what must be owned, not that a finished implementation exists.

## Revisit when
RUN needs cyclic graphs, mid-step human interrupts or a model-driven loop, or graph scheduling grows beyond a step list. An adapter would then be one `RuntimeProvider` behind RUN's records.
