# ADR-0015: Startup verification, readiness and the Windows launcher

Status: Accepted (M3)

## Decision
- In PostgreSQL mode the lifespan verifies, in order: connectivity and credentials, that the runtime role is not over-privileged (no superuser, CREATEDB, CREATEROLE, REPLICATION, BYPASSRLS, or CREATE on the database, `public` or `run_core`), and that the schema revision equals the build's revision exactly. Only then does it reconcile stale executions and serve. Failures stop startup with one fixed reason (`DATABASE_UNAVAILABLE`, `DATABASE_AUTH_FAILED`, `DATABASE_SCHEMA_MISSING`, `DATABASE_SCHEMA_INCOMPATIBLE`, `DATABASE_ROLE_TOO_PRIVILEGED`); no driver text, host, user or password is surfaced. There is no fallback to memory and no automatic migration. The whole check is bounded by an overall timeout.
- Shutdown (also after a partial startup failure) drains outstanding history writes (bounded), stops the validation executor and disposes the engine; each step runs even if an earlier one fails.
- `GET /api/v1/health` stays liveness only. `GET /api/v1/health/ready` runs a bounded probe and answers 200, or 503 `NOT_READY` in the standard envelope; it recovers by itself when the database returns.
- psycopg's async mode does not run on the Windows default `ProactorEventLoop` (verified by a spike), so `python -m run_agentic serve` runs uvicorn with `run_agentic.loops:selector_loop_factory`; plain uvicorn needs `--loop run_agentic.loops:selector_loop_factory`. Production and non-Windows deployments are unaffected.
- Memory mode is rejected when `ENVIRONMENT=production`; production also requires `sslmode=verify-full`.

## Consequences
+ Operators get a precise, safe reason instead of a traceback. − A mismatched schema needs a deliberate migration; rolling upgrades with mixed revisions are a later (M10) concern.
