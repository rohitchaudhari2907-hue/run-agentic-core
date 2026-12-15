# M6 Phase 4 walkthrough: a supervisor survives a process crash (PostgreSQL)

For Windows PowerShell and Swagger. You start the server on the disposable database `run_agentic_test`, run a supervisor whose child never answers, **kill the server process with no shutdown hook**, start it again, and read what recovery recorded. It takes about 10 minutes. Only the offline `fake` model is used; no remote service is called, so there is nothing to double-send here (the automated test `test_a_host_killed_while_the_child_runs...` proves that part with a real loopback service and a request counter). `run_agentic_db` is never touched, no `.env` file is read and no password is typed or printed.

The same flow runs automatically in `tests/integration/postgres/test_pg_delegation_restart.py` (`test_the_walkthrough_host_proves_the_restart_with_built_in_runtimes_only`).

## Which host

Both workflows use built-in runtimes only: a `workflow` supervisor and an `llm` child on the offline `hang` model. So the **normal server** is enough; no demo handlers are registered. `scripts\demo\m6_restart_host.py` is that normal server with three settings fixed for the proof (the test database with the test application role, loaded the way the tests load it and never printed; the `fake` provider; recovery grace 0) and a PID file. A workflow that needs a registered Python handler (the order lookup of the automated test) would need a demo host; this one does not.

The database must already be at revision `0004`. The test suite leaves it there; this host never migrates.

## Terminal 1: start the server

```powershell
cd D:\RadiQ\AI-Framework\run-agentic-core
.venv\Scripts\python.exe scripts\demo\m6_restart_host.py --port 8000
```

Open <http://127.0.0.1:8000/docs>. "Register" is `POST /api/v1/agents`; "publish" is `POST /api/v1/agents/{id}/versions/1/publish` with `{"expected_revision": 1}`. The keys are fixed, so if you repeat the proof on a database that already holds them, empty the test tables first (running the test suite does that), or change the keys.

## 1. Register the two agents

**1.1** Register and publish the child. Its model never answers; its own timeout is 40 seconds.

```json
{
  "key": "hang-child",
  "runtime_type": "llm",
  "role": "specialist",
  "config": {
    "display_name": "Child that never answers (synthetic)",
    "input_schema": {"type": "object"},
    "output_schema": {"type": "object"},
    "runtime_config": {
      "llm_config_version": 1,
      "instructions": "Never answers.",
      "model": {"provider": "fake", "name": "hang"},
      "generation": {"max_output_tokens": 100}
    },
    "execution": {"timeout_seconds": 40}
  }
}
```

**1.2** Register and publish the supervisor. Save its `agent.id` as **BOSS**. Its deadline is 45 seconds.

```json
{
  "key": "proof-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Proof supervisor (synthetic)",
    "input_schema": {"type": "object"},
    "output_schema": {"type": "object"},
    "delegates": [{"key": "hang-child", "version": 1}],
    "runtime_config": {
      "steps": [{"id": "ask", "delegate": "hang-child", "input": {"q": "/input/q"}}],
      "output": {"answer": "/steps/ask/output"}
    },
    "execution": {"timeout_seconds": 45}
  }
}
```

## 2. Start the run and save the IDs

**2.1** In Swagger, `POST /api/v1/agents/{BOSS}/execute` with `{"input": {"q": "hello"}}`. The request stays open. Leave that tab alone.

**2.2** In a **second** browser tab (or Terminal 2) read `GET /api/v1/executions?agent_id={BOSS}`. Save the one item's `execution_id` as **PARENT** (`status` is `running`).

**2.3** `GET /api/v1/executions/{PARENT}`. In `delegations` there is one entry, `dispatched: true`, `outcome: null`, with a `child_execution_id`. Save that as **CHILD**. `GET /api/v1/executions/{CHILD}` shows `status: running` and `parent.execution_id` equal to PARENT.

Do not execute anything else yet.

## 3. Kill the server (Terminal 2)

```powershell
$id = [int](Get-Content "$env:TEMP\m6-restart-host.pid")
Get-Process -Id $id | Select-Object Id, ProcessName      # confirm it is the python of Terminal 1
Stop-Process -Id $id -Force                              # no shutdown handler runs: this is a crash
```

The execute tab in Swagger now fails with a network error. That is expected. Wait **until 60 seconds after step 2.1** so that both deadlines have passed (recovery grace is 0).

## 4. Start the server again (Terminal 1)

```powershell
.venv\Scripts\python.exe scripts\demo\m6_restart_host.py --port 8000
```

Startup recovery runs before the server accepts requests.

## 5. Read before executing anything else

Read these with the IDs you saved. Reading sends nothing and changes nothing.

| Request | Expected |
|---|---|
| `GET /api/v1/executions/{PARENT}` | `status: interrupted`; one delegation with `dispatched: true`, `outcome: outcome_unknown`, `error_code: EXECUTION_INTERRUPTED` |
| `GET /api/v1/executions/{CHILD}` | `status: interrupted`; `parent.execution_id` is PARENT, `sequence` 1, `depth` 1 |
| `GET /api/v1/executions?parent_execution_id={PARENT}` | exactly one item, CHILD |
| `GET /api/v1/executions?parent_execution_id={CHILD}` | no items |
| `GET /api/v1/executions?agent_id={BOSS}` | one item, PARENT (nothing was started by recovery) |

`outcome_unknown` is the point: the child had started, so RUN cannot know whether it did work, and it does not guess "failed" or replay it. A delegation that had **not** started when the process died would instead read `not_dispatched` with `DELEGATION_NOT_STARTED`, its child `failed`.

**Do not execute BOSS again until you have read the table above.** A new run is a new request, never a resume of the old one (resume arrives in a later phase); executing before reading would add a second tree and make the listing ambiguous.

## 6. Restart again

Stop the server (Ctrl+C) and start it once more (step 4). Recovery runs again; re-read the table of step 5. Nothing differs: a resolved delegation and an interrupted execution are never rewritten. The automated test also repeats the `reconcile-executions` command and a third start, and compares the stored rows each time.

## Clean up

Ctrl+C in Terminal 1. Running the automated suite empties `run_agentic_test` again.
