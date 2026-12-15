# Operating the PostgreSQL backend (Windows)

Run every command from the repository root. `run_agentic_db` is the development database; `run_agentic_test` is the disposable test database. Credentials stay in the ignored files `.env` (runtime role), `.env.migrations` (migration role) and `.env.test` (test roles); never type or print them.

## Choosing the database and the role

| Purpose | Settings read | Role | Database |
|---|---|---|---|
| Serve / operator commands | `.env` or `RUN_AGENTIC_DATABASE_*` | `run_agentic_app` | `RUN_AGENTIC_DATABASE_NAME` |
| Migrations (`alembic`) | `.env.migrations` or `RUN_AGENTIC_MIGRATION_*` | `run_agentic_migrator` (then `SET ROLE` owner) | `RUN_AGENTIC_MIGRATION_DATABASE_NAME` |
| Tests and the demo | `.env.test` or `RUN_AGENTIC_TEST_DB_*` | `run_agentic_test_app` / `_migrator` | `run_agentic_test` only |

The database that a command targets is the one named in the settings it reads. Check `RUN_AGENTIC_DATABASE_NAME` before starting the server; the server's startup refuses an over-privileged role and a schema that is not revision `0006`, but it cannot know whether you meant the development or the test database.

## Start, check, reconcile

```powershell
uv run alembic upgrade head                                # explicit, as the migration role; back up first
uv run python -m run_agentic serve --host 127.0.0.1 --port 8000
curl.exe http://127.0.0.1:8000/api/v1/health/ready         # 200 when database and schema are ok
uv run python -m run_agentic reconcile-executions --dry-run   # count stale RUNNING executions, change nothing
uv run python -m run_agentic reconcile-executions             # mark them interrupted (outcome unknown; never re-run)
```

Startup reconciles automatically after verification (grace `RUN_AGENTIC_EXECUTION_RECOVERY_GRACE_SECONDS`, default 300 s); the command is independent of it, repeatable, and accepts `--grace-seconds`. Stop the server with Ctrl+C (Ctrl+Break when started in a separate window): it finishes its shutdown, closes the database and releases the port. On Windows the exit code after such a stop is 3 (uvicorn re-raises the signal); judge a stop by the `application stopped` log line, process exit and a released port.

If startup fails, the log shows one `reason`: `DATABASE_UNAVAILABLE` (server down, wrong host/port, network), `DATABASE_AUTH_FAILED` (credentials), `DATABASE_SCHEMA_MISSING` / `DATABASE_SCHEMA_INCOMPATIBLE` (run the migration, or deploy the matching build), `DATABASE_ROLE_TOO_PRIVILEGED` (the runtime role must not be a superuser or hold CREATE rights).

## Upgrading an M3 database to revision 0002 (M4)

Revision `0002` adds nullable columns to `agent_executions`, widens the token CHECK and adds `agent_execution_attempts`. Existing rows are untouched and not backfilled. The v0.4 application refuses to start on `0001` (`DATABASE_SCHEMA_INCOMPATIBLE`) and v0.3 refuses `0002`, so deploy in this order:

1. Stop the application. 2. Back up the database as the owner role. 3. `uv run alembic upgrade head` (explicit, migration role). 4. Start the new build; `GET /api/v1/health/ready` must report `schema: ok`.

Rollback: restore the backup into a new database, then start the old build. `alembic downgrade 0001` exists but is destructive (attempt history and the usage of failed runs are lost) and is refused anywhere except a disposable `_test` database. `run_agentic_db` has **not** been migrated by this milestone work; that remains an explicit operator step.

A process that died with a model call outstanding leaves an `in_flight` attempt on a `running` execution; `reconcile-executions` (also run at startup) resolves it as `outcome_unknown` and the execution as `interrupted`. Nothing is replayed.

## Upgrading to revision 0006 (M6 Phase 6)

Revision `0006` adds five tables and **one column pair to `agent_delegations`** (`compensates_execution_id` and the generated `compensates_parent`, so a compensation after a resume can name a step an earlier execution completed; no existing row changes and every existing link still validates). The guarded downgrade removes only the delegation records that name another parent. The tables are: `workflow_runs`, `workflow_run_executions`, `workflow_checkpoints`, `execution_requests` and `run_budget_reservations` (with two trigger functions that keep identity columns, closed runs and cleared checkpoints from being rewritten). Rows written under `0004` and `0005` are untouched; a supervisor execution from before the upgrade simply has no run and cannot be resumed. The runtime role gets `SELECT, INSERT, UPDATE` on the new tables and no `DELETE`. This build refuses to start on `0005` (`DATABASE_SCHEMA_INCOMPATIBLE`) and the previous build refuses `0006`: stop the application, back up as the owner role, `uv run alembic upgrade head` with the migration role, start the new build, check `GET /api/v1/health/ready`. The downgrade is destructive (runs, checkpoints, request keys and reservations are lost) and runs on the disposable test database only. `run_agentic_db` has not been upgraded.

**Cleanup, and what happens to expired data.**

- *Checkpoints.* A run closes (`completed`, `failed`, `blocked`) with its payloads set to `NULL` in the same transaction. A `suspended` run is kept until its expiry (fixed at creation: `RUN_AGENTIC_ORCHESTRATION_CHECKPOINT_RETENTION_SECONDS`, default 86400); then `reconcile-executions` (and the startup pass, after reconciliation) marks it `expired` and sets its payloads to `NULL`. A resume of an expired run is refused even if no cleanup has run. Run the command from a scheduled task if expired bytes must not wait for the next restart. Clearing is logical: write-ahead log, dead tuples and backups may still hold the bytes (the row remains with its size and times, never its content).
- *Request keys.* `execution_requests` holds only hashes. After `RUN_AGENTIC_IDEMPOTENCY_RETENTION_SECONDS` a key is treated as new, **whether or not the old row has been purged**: when the key is reused the existing row is taken over in the same transaction that creates the new execution (updated, not duplicated; never while the original is `running`), for the same request or a different one. The runtime role cannot delete, so unused expired rows stay until the owner role purges them, for example (as the owner role, on the database you are cleaning, after taking a backup):

  ```sql
  DELETE FROM run_core.execution_requests WHERE expires_at < now() - interval '7 days';
  ```

  Dropping an expired row only means that a repeat of that very request is treated as new. Closed `workflow_runs`, `workflow_run_executions` and `run_budget_reservations` rows are history and are kept.
- A run left `running` by a crash is closed by reconciliation (suspended, or blocked when a step started without a confirmed success) and then follows the rules above.

## Upgrading to revision 0005 (M6 Phase 5)

Revision `0005` adds four columns to `agent_delegations` (`attempt`, `retry_of`, `mode`, `compensates`), backfills existing rows (attempt 1, forward, no links), adds same-parent foreign keys and checks, and replaces the trigger function so the new columns are immutable. No other table changes. This build refuses to start on `0004` (`DATABASE_SCHEMA_INCOMPATIBLE`) and the previous build refuses `0005`: stop the application, back up as the owner role, `uv run alembic upgrade head` with the migration role, start the new build, check `GET /api/v1/health/ready`. The downgrade is destructive (it drops the columns) and runs on the disposable test database only. `run_agentic_db` has not been upgraded.

## Upgrading to revision 0004 (M6 Phase 4)

Revision `0004` only adds the table `agent_delegations` (and its trigger function) with `SELECT, INSERT, UPDATE` for the runtime role; no existing row changes and nothing is backfilled, so executions made before the upgrade simply have no parent. This build refuses to start on `0003` (`DATABASE_SCHEMA_INCOMPATIBLE`) and v0.5.0 refuses `0004`: stop the application, back up as the owner role, `uv run alembic upgrade head` with the migration role, start the new build, check `GET /api/v1/health/ready`. `run_agentic_db` has not been upgraded.

Rollback: restore the backup into a new database. `alembic downgrade 0003` drops every delegation record (executions keep their rows but lose their parent link) and is refused anywhere except a disposable `_test` database that carries the marker. After a crash, `reconcile-executions` (also run at startup) resolves each open delegation: from the child's status when the child already ended; `not_dispatched` when it never started; `outcome_unknown` when it had started. Nothing is replayed.

## Upgrading to revision 0003 (M5)

Revision `0003` only adds tables: `prompts`, `prompt_versions`, `tools`, `tool_versions` and `tool_invocations`, with `SELECT, INSERT, UPDATE` for the runtime role. Existing rows are untouched and not backfilled. This build refuses to start on `0002` (`DATABASE_SCHEMA_INCOMPATIBLE`) and v0.4.0 refuses `0003`, so deploy in this order: stop the application, back up as the owner role, `uv run alembic upgrade head` with the migration role, start the new build, check `GET /api/v1/health/ready`.

Rollback: restore the backup into a new database, then start the old build. `alembic downgrade 0002` drops every prompt, tool and tool-call record (agents keep their pins, which then resolve to nothing) and is refused anywhere except a disposable `_test` database. `run_agentic_db` has **not** been migrated by this milestone work.

A process that died during a tool call leaves an `in_flight` row on a `running` execution; `reconcile-executions` (also run at startup) records it as `outcome_unknown` and the execution as `interrupted`. The tool is not called again. Whether the remote system acted must be checked there.

**Privilege checks after upgrading.** `scripts/db/bootstrap.sql` re-verifies the table privileges of `agents`, `agent_versions`, `agent_executions` and `alembic_version` only. The grants on `agent_execution_attempts` (`0002`) and on the `0003` tables come from the migrations and are tested on the test database, not re-checked by the script (specification 005 section 22.4).

## Enabling an LLM provider (M4)

1. **Install only what you enable.** `uv sync --extra openai` / `--extra anthropic` / `--extra bedrock` (combine as needed). The base install imports no vendor SDK; enabling a provider whose extra is missing fails at startup with a clear message naming the extra.
2. **Credentials, outside the repository.** `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` in the process environment or the untracked `.env`; Bedrock uses the AWS default chain (profile, SSO, role) plus an explicit `RUN_AGENTIC_LLM_BEDROCK_REGION`. A provider without credentials reports `configured: false` in the `llm` entry of `GET /api/v1/runtimes` and executions are refused (`LLM_PROVIDER_NOT_CONFIGURED`, 503) before anything is sent.
3. **Allowlist and caps.** `RUN_AGENTIC_LLM_PROVIDERS`, `RUN_AGENTIC_LLM_ALLOWED_MODELS` (`provider:model`), `RUN_AGENTIC_LLM_MAX_ATTEMPTS`, `RUN_AGENTIC_LLM_MAX_OUTPUT_TOKENS`, optional `RUN_AGENTIC_LLM_MAX_COST_PER_EXECUTION_USD` (needs a price table).
4. **Prices.** `RUN_AGENTIC_LLM_PRICE_TABLE_PATH` (format in the price-table module docstring and spec 004 section 4.1). Without a price a model's cost is `null`, never `0`; costs are estimates, not invoices.
5. **Fallback** needs both routes in the published agent and `RUN_AGENTIC_LLM_FALLBACK_ENABLED=true`, and applies only after rate limit, quota exhaustion or outage. An ambiguous call (connection lost or timed out after sending) is never retried and never replaced.
6. **Timeouts and cancellation.** When the execution deadline expires RUN cancels the call **locally** (it stops waiting and closes its connection). Whether the provider finished the work, and whether it is billed, cannot be known from this side; the attempt is recorded `outcome_unknown` with usage and cost `null`. For Amazon Bedrock this is untested against the real service (spec 004 section 8.2).
7. **After a crash**, `reconcile-executions` (also at startup) turns a leftover `in_flight` attempt into `outcome_unknown`. Nothing is replayed.

Troubleshooting: `LLM_ROUTE_NOT_ALLOWED` (409) means the provider or model left the allowlist since publishing; `LLM_BUDGET_EXCEEDED` (422) means the worst-case cost of the next attempt exceeded the cap (nothing was sent); `LLM_RATE_LIMITED` / `LLM_PROVIDER_UNAVAILABLE` (503) are upstream conditions. Messages never contain provider error bodies. Provider calls from this milestone are verified offline only.

## The M4 demonstration (test database or memory)

```powershell
.venv\Scripts\python.exe scripts\demo\m4_demo.py                      # run_agentic_test at revision 0005
.venv\Scripts\python.exe scripts\demo\m4_demo.py --backend memory     # no database; skips the restart step
```

Part A runs the normal launcher with the offline `fake` provider; part B (needs all three extras) runs
the real OpenAI, Anthropic and Bedrock adapters over mocked transports inside a demo host and reports the
transport request count and fallback-call count of each flow. Nothing contacts a provider.

## The 18-step demonstration (test database only)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\demo\m3_demo.ps1
uv run pytest tests/integration/postgres/test_pg_demo.py --require-postgres -s   # the same flow, automated
```

It verifies the connected database is the disposable test database, migrates with the test migrator role, serves with the test application role, uses a unique agent key per run (repeatable without cleaning), and stops only the server processes it started. Credentials are loaded through the project settings and are never printed.

## Backups and restore

See `setup.md` ("Backups and recovery"). The dump command is verified on the test database; a restore into a separate database has **not** been demonstrated.

## Retention

Nothing deletes history automatically (no DELETE grant for the runtime role). To prune, the owner/migration role may run a reviewed statement, for example `DELETE FROM run_core.agent_executions WHERE started_at < now() - interval '90 days' AND status <> 'running';`. A formal retention policy belongs to M8.
