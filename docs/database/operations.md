# Operating the PostgreSQL backend (Windows)

Run every command from the repository root. `run_agentic_db` is the development database; `run_agentic_test` is the disposable test database. Credentials stay in the ignored files `.env` (runtime role), `.env.migrations` (migration role) and `.env.test` (test roles); never type or print them.

## Choosing the database and the role

| Purpose | Settings read | Role | Database |
|---|---|---|---|
| Serve / operator commands | `.env` or `RUN_AGENTIC_DATABASE_*` | `run_agentic_app` | `RUN_AGENTIC_DATABASE_NAME` |
| Migrations (`alembic`) | `.env.migrations` or `RUN_AGENTIC_MIGRATION_*` | `run_agentic_migrator` (then `SET ROLE` owner) | `RUN_AGENTIC_MIGRATION_DATABASE_NAME` |
| Tests and the demo | `.env.test` or `RUN_AGENTIC_TEST_DB_*` | `run_agentic_test_app` / `_migrator` | `run_agentic_test` only |

The database that a command targets is the one named in the settings it reads. Check `RUN_AGENTIC_DATABASE_NAME` before starting the server; the server's startup refuses an over-privileged role and a schema that is not revision `0001`, but it cannot know whether you meant the development or the test database.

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
