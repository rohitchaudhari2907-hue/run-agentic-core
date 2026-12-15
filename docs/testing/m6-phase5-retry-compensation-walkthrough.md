# M6 Phase 5 walkthrough: retries and compensation (PostgreSQL test database)

For Windows PowerShell and Swagger. About 15 minutes. You run a supervisor whose second step fails, watch RUN undo the first step, and learn to tell **an original attempt, a retry and a compensation** apart in the history. Only built-in runtimes and the offline `fake` model are used; no remote service is called. `run_agentic_db` is never touched, no `.env` file is read, and no password is typed or printed. The same steps run automatically in `test_the_walkthrough_host_compensates_with_built_in_runtimes_only` (`tests/integration/postgres/test_pg_delegation_retries.py`).

The database must already be at revision `0005`. The test suite leaves it there; the host never migrates.

## Which host, for which scenario

| Scenario | Host | Why |
|---|---|---|
| **B. Compensation after a definite failure** (this page) | the **standard launcher**: `scripts\demo\m6_restart_host.py` (the normal server on `run_agentic_test`, fake provider) | built-in runtimes are enough: a `mock` agent succeeds, an `llm` agent on the offline `bad` model fails |
| **A. A transient failure before the handler, then a retry** | **test only** (`pytest`) | the failure is produced by a labelled test double that makes the delegation store fail once; you cannot make a healthy database fail on demand from Swagger |
| **C. A lost response (one receipt, zero retries, no compensation)** | **test host** `tests/support/pg_tool_host.py` with the loopback receiver | it needs a Python handler that calls a REST tool and an independent receiver that counts requests |
| **D. A host killed during a compensation** | **test only** (`pytest`) | it needs a loopback receiver that holds the request while the process is killed |

Scenarios A, C and D are proven by `test_pg_delegation_retries.py`:

```powershell
cd D:\RadiQ\AI-Framework\run-agentic-core
py -3.12 -m uv run --frozen --all-extras pytest --require-postgres tests/integration/postgres/test_pg_delegation_retries.py -v -p no:cacheprovider
```

## How to tell the records apart

Every entry of `delegations` (in the execute response and in `GET /api/v1/executions/{id}`) has these fields:

| Record | `mode` | `attempt` | `retry_of` | `compensates` |
|---|---|---|---|---|
| **Original attempt** | `forward` | `1` | `null` | `null` |
| **Retry** (own record, linked to the attempt it follows) | `forward` | `2` or `3` | the `sequence` of the previous attempt | `null` |
| **Compensation** (undoing a successful step) | `compensation` | `1` | `null` | the `sequence` of the forward record it undoes |

A retry exists only when the first attempt is `outcome: not_dispatched` (the handler provably never started) and shows `dispatched: false`. A first attempt that is `outcome_unknown`, `timed_out` or `failed` has **no** retry. The execution to save is always the **parent**: the one of the supervisor agent, never one of its children.

## Terminal 1: start the server

```powershell
cd D:\RadiQ\AI-Framework\run-agentic-core
.venv\Scripts\python.exe scripts\demo\m6_restart_host.py --port 8000
```

Open <http://127.0.0.1:8000/docs>. "Register" is `POST /api/v1/agents`; "publish" is `POST /api/v1/agents/{id}/versions/1/publish` with `{"expected_revision": 1}`. The keys below are fixed, so empty the test tables first (running the test suite does that) if you repeat the proof.

## 1. Register and publish four agents

**1.1** Two `mock` specialists, `book-step` and `undo-step` (publish both):

```json
{
  "key": "book-step",
  "runtime_type": "mock",
  "role": "specialist",
  "config": {
    "display_name": "Books something (synthetic)",
    "input_schema": {"type": "object"},
    "output_schema": {"type": "object"}
  }
}
```

Repeat with `"key": "undo-step"`.

**1.2** An `llm` specialist whose offline model always rejects the request (`charge-step`; publish it):

```json
{
  "key": "charge-step",
  "runtime_type": "llm",
  "role": "specialist",
  "config": {
    "display_name": "Charge that is rejected (synthetic)",
    "input_schema": {"type": "object"},
    "output_schema": {"type": "object"},
    "runtime_config": {
      "llm_config_version": 1,
      "instructions": "Rejected.",
      "model": {"provider": "fake", "name": "bad"},
      "generation": {"max_output_tokens": 100}
    }
  }
}
```

**1.3** The supervisor. Save its `agent.id` as **BOSS** and publish it. `book` declares how to undo it; `on_error: compensate` switches compensation on:

```json
{
  "key": "saga-demo",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Book then charge (synthetic)",
    "input_schema": {"type": "object"},
    "output_schema": {"type": "object"},
    "delegates": [
      {"key": "book-step", "version": 1},
      {"key": "undo-step", "version": 1},
      {"key": "charge-step", "version": 1}
    ],
    "runtime_config": {
      "on_error": "compensate",
      "steps": [
        {
          "id": "book",
          "delegate": "book-step",
          "input": {"q": "/input/q"},
          "compensate": {
            "delegate": "undo-step",
            "input": {"booked": "/steps/book/output/echo/q"}
          }
        },
        {"id": "charge", "delegate": "charge-step", "input": {"q": "/input/q"}}
      ],
      "output": {"answer": "/steps/charge/output"}
    },
    "execution": {"timeout_seconds": 20}
  }
}
```

If publication answers 422 `INVALID_AGENT_CONFIGURATION`, the detail names the field, for example `runtime_config.on_error` (`compensation`: `on_error` and `compensate` must appear together) or `delegates` (a compensation delegate must be pinned).

## 2. Run it

`POST /api/v1/agents/{BOSS}/execute` with `{"input": {"q": "hello"}}`. The answer is an **error**: the failure of the `charge` step (the original failure is always the one reported, even though a compensation ran afterwards).

Find the run: `GET /api/v1/executions?agent_id={BOSS}`. Save the item's `execution_id` as **PARENT** (`status: failed`).

## 3. Read the chain

`GET /api/v1/executions/{PARENT}`. `delegations` holds three entries, in this order:

| `sequence` | `step` | `mode` | `attempt` | `retry_of` | `compensates` | `outcome` |
|---|---|---|---|---|---|---|
| 1 | `book` | `forward` | 1 | `null` | `null` | `succeeded` |
| 2 | `charge` | `forward` | 1 | `null` | `null` | `failed` |
| 3 | `book` | `compensation` | 1 | `null` | `1` | `succeeded` |

**The observed compensation call.** Record 3 is a call to `undo-step` (the `mock` agent that echoes its input). Its input was built from the declared mapping, `{"booked": "hello"}`, read from the output of the `book` step; the call is not stored, only that it happened. Its link to the forward step is `compensates: 1`, which names the `book` record (sequence 1) of the same parent; the database enforces that the link points to an earlier record of the same parent. Open its child (`GET /api/v1/executions/{child_execution_id}` of record 3): `agent` is `undo-step`, `status` is `completed` and `parent` shows PARENT and `sequence: 3`. The forward `book` child is a separate execution of `book-step`.

Record 3 is the compensation: it undoes sequence 1 (`compensates: 1`) and has its own child execution (`child_execution_id`; read it with `GET /api/v1/executions/{id}`). The failed `charge` step is **not** compensated (it did not succeed) and **not** retried (a rejection is definite and its handler had started). No input or output is stored in these records.

## 4. A fresh process reads the same chain

Stop the server (Ctrl+C), start it again with the same command, and repeat step 3. Nothing differs: records are never rewritten, and startup recovery replays nothing. The automated test reads the chain from a second server process the same way.

## What the other scenarios show (run the test file above)

- **A (retry):** the delegation store fails once before the specialist starts. Attempt 1 reads `not_dispatched`, `dispatched: false`, `error_code: PERSISTENCE_UNAVAILABLE`; attempt 2 has `attempt: 2`, `retry_of: 1`, `outcome: succeeded`; the handler ran **once**. If attempt 1 cannot even be recorded, no attempt 2 exists (fail closed).
- **C (lost response):** the receiver got the request but the answer was lost. The delegation reads `outcome_unknown`, `TOOL_OUTCOME_UNKNOWN`, attempt 1 only; the receiver counts **one** request; no retry and no compensation follow, and repeated reconciliation changes nothing.
- **D (kill during a compensation):** the compensation reads `outcome_unknown` after recovery, and restarts and reconciliations never send it again.

## Clean up

Ctrl+C in Terminal 1. Running the automated suite empties `run_agentic_test` again.
