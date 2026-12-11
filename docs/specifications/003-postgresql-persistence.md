# Specification 003 - PostgreSQL Persistence and Execution History (M3)

Status: **Accepted and released as v0.3.0 (verified on PostgreSQL 17 using `run_agentic_test`).**
Outstanding operator items, marked *outstanding* in section 5a: a restore rehearsal and deployment
to the development database. This document records each phase's verified results.

Baseline preserved: M2 (v0.2.0, 394 tests). The in-memory repository stays for tests and demos.
Public API contracts, `AgentRepository`, runtime and execution contracts do not change.

## 1. Scope and architecture (summary of the approved plan)

* PostgreSQL 17 schema `run_core` in database `run_agentic_db` (tests: `run_agentic_test`),
  SQLAlchemy 2 async + psycopg 3 + Alembic. Tables: `agents`, `agent_versions`, `agent_executions`
  (+ `run_core.alembic_version`). No other tables.
* Clean Architecture: SQLAlchemy lives only in `infrastructure/postgres/` (architecture tests);
  psycopg and Alembic are never imported from `src/`; no ORM entity crosses into application/API.
* One transaction per repository port method; lock order `agents` row, then `agent_versions` rows by
  ascending number; revision compare-and-swap; no transaction is open during agent execution.
* Migrations are explicit commands, never run at startup. Startup verifies schema revision equality.
* Memory mode needs no credentials. PostgreSQL mode never falls back to memory.

## 2. Decisions and amendments recorded so far

### Approved at plan review (this step)

| Topic | Decision |
|---|---|
| Table privileges | **Explicit** per-table grants for the runtime role: `SELECT, INSERT, UPDATE` on `agents`, `agent_versions`, `agent_executions`; `SELECT` only on `alembic_version`. No `ALTER DEFAULT PRIVILEGES`. Granted by each migration for the tables it creates and re-applied/verified by `scripts/db/bootstrap.sql`. |
| `pg_signal_backend` | **Not granted.** Pool-recovery and cancellation tests terminate backends by connecting as the *same* role (a role may terminate its own sessions) or through the test migrator's own sessions. |
| Destructive test operations | Allowed only when the **connected database name** (ends `_test` and equals the configured one), the **login role** (`session_user`, unaffected by `SET ROLE`) and the **disposable marker comment** all agree (`tests/support/database_identity.py`; the same rule will back `migrations/_safety.py`). |
| Development downgrades | The `-x confirm_destructive=<db>` override is **removed**. Downgrades run only against a database that satisfies the guard above, i.e. never against `run_agentic_db`. Rollback of the development database = restore a backup into a new database (see `docs/database/setup.md`). |
| Backups | Taken as the **owner role**: log in as the migrator and `pg_dump --role=run_agentic_owner`. The migrator itself has no table privileges. |

### Deviations from the approved plan (all resolved)

1. **D12 is enforced (Phase 2).** `environment="production"` with the memory backend is rejected
   when settings are constructed ("RUN_AGENTIC_REPOSITORY_BACKEND must be postgresql when
   environment is production"). The interim "not durable" startup warning was removed. The two
   affected M2 tests (`test_apps_do_not_share_settings`,
   `test_docs_default_off_in_production_and_overridable`) now build a PostgreSQL-configured
   production `Settings` (`tests/support/production.py`) and keep their original production docs
   and logging assertions; `test_apps_do_not_share_settings` injects memory storage through
   `create_app(persistence=...)` so no database is touched. New tests assert the rejection.
2. **`MigrationCredentials` became `MigrationSettings` and is self-contained** (host, port, database,
   TLS, login role, owner role, runtime role), so Alembic never needs the runtime `.env` and the
   application never sees DDL credentials.
3. **`env_ignore_empty=True`** on all settings classes: a blank `KEY=` is "unset". This lets
   `.env.example` list every key (required by the existing config test) with empty secrets.
4. **Settings validation errors are rebuilt without input values** (`ValidationError.errors()` would
   otherwise carry the whole input, including the password, for any cross-field failure).
5. The superuser name `postgres` is rejected for the runtime, migration and owner roles.

### Review decisions (approved before Phase 2)

1. **Search semantics: keep Python `casefold()` in both adapters.** `query_summaries` is not
   changed. The PostgreSQL adapter must match it exactly, including `ß`, final sigma and `İ`.
   Planned approach (confirmed at the Phase 3 schema review): write-time folded columns
   (`display_name_folded`, `description_folded`, plain `text`, because `casefold()` can expand a
   string) computed by one shared domain function that both adapters use; `key` is already
   lower-case ASCII. Contract tests use a curated non-ASCII set against both adapters.
2. **Consistent page and total, including empty pages.** Items and `total` are read from one
   snapshot (`REPEATABLE READ, READ ONLY` in PostgreSQL; a single non-awaiting call in memory).
   An empty page past the end reports the true total. Computing `total` with `count(*) OVER ()`
   is not used because it returns no rows when `offset >= total`. Applies to agents and executions.
3. **Three different write-failure outcomes**, never merged:

   | Error | Meaning | HTTP | Client action |
   |---|---|---|---|
   | `VersionConflictError` (`VERSION_CONFLICT`) | stale revision | 409 | reload, then retry |
   | `TransactionAbortedError` (`TRANSACTION_ABORTED`) | rolled back (deadlock, serialization failure); nothing applied | 409 | retry is safe |
   | `CommitOutcomeUnknownError` (`COMMIT_OUTCOME_UNKNOWN`) | connection lost during COMMIT; may or may not be applied | 503 | reload before retrying |

   `PersistenceUnavailableError` (503, `PERSISTENCE_UNAVAILABLE`) covers unreachable storage,
   lock/statement timeouts and pool exhaustion. No automatic retries of non-idempotent writes.
   The error classes and HTTP mappings exist since Phase 2; the SQLSTATE mapping arrives in Phase 4.
4. **Stale-run reconciliation: startup plus repeatable operator command.** One conditional update
   marks records that stayed `running` past `deadline_at + grace` as `interrupted`. It runs at
   application startup and on demand with `python -m run_agentic reconcile-executions
   [--dry-run] [--grace-seconds N]`. It is idempotent, safe to run concurrently and while serving,
   and has no scheduler. **`interrupted` means the outcome is unknown. The agent is never
   replayed**, and a late finaliser loses the compare-and-swap and only logs. Reads never mutate.

## 3. Phase 0 findings (decision D1 - Windows event loop) - **verified**

Spike: `scripts/spikes/windows_event_loop_spike.py`, run against a throwaway PostgreSQL 17 cluster
(Windows, Python 3.12.10, psycopg 3.3.10, SQLAlchemy 2.1.10, uvicorn 0.56.0, pytest-asyncio 1.x).
It opens one psycopg connection and one SQLAlchemy async connection per path.

| Path | Event loop | Result |
|---|---|---|
| `asyncio.run`, default | `ProactorEventLoop` | **rejected** (`InterfaceError`) |
| Starlette `TestClient`, default | `ProactorEventLoop` | **rejected** |
| `uvicorn ...` default flags | `ProactorEventLoop` | **rejected** |
| pytest-asyncio, default | `ProactorEventLoop` | **rejected** |
| `uvicorn --reload` | selector | works |
| `uvicorn --loop <selector factory>` | selector | works |
| `TestClient(..., backend_options={"loop_factory": SelectorEventLoop})` | selector | works |
| pytest-asyncio + `WindowsSelectorEventLoopPolicy` in conftest | selector | works |

Consequences (D1 is **triggered**): uvicorn 0.56 passes an explicit `loop_factory`, so setting an
event-loop *policy* does not help the server. Phase 6 added a launcher
(`python -m run_agentic`, using `uvicorn.run(..., loop=<selector factory path>)`) and documents
`uvicorn --loop run_agentic.loops:selector_loop_factory`; the PostgreSQL test conftest sets the
selector policy, and `TestClient` users pass the `loop_factory` backend option. **D1 verified:** the spike was re-run against `run_agentic_test` (application role, `--source env-test`);
psycopg and SQLAlchemy both worked on all three selector-loop paths. Async PostgreSQL tests use the
explicit selector factory (`tests/support/postgres.py: run_async`); the launcher was delivered in Phase 6.

## 4. Phase 0-1 deliverables (implemented and verified)

* Dependencies (uv): `sqlalchemy[asyncio]` 2.1.10, `psycopg[binary]` 3.3.10, `alembic` 1.20.1
  (plus greenlet, mako, markupsafe, tzdata). Runtime-dependency test updated accordingly.
* `scripts/db/bootstrap.sql`; `.env.example` (extended), `.env.migrations.example`,
  `.env.test.example`; `.gitignore` exceptions; `docs/database/setup.md`.
* `Settings` database fields and validation, `MigrationSettings`, `PostgresConfig`
  (`infrastructure/postgres/config.py`), `postgres_config_from_settings`, `core/redaction.py`
  (`Redactor`, `RedactingFormatter`), `RepositoryBackendUnavailableError` guard (no silent fallback),
  `tests/support/database_identity.py`, `database_settings.py`.

### Phase 2 deliverables (implemented; verified with memory-backed tests only)

* Domain: `domain/executions.py` (`ExecutionRecord`, `ExecutionOutcome`, `ExecutionQuery`,
  statuses; validation mirrors the planned CHECK constraints) and the persistence error classes.
* Port `ExecutionHistoryRepository` (`record_started`, `record_finished` compare-and-swap,
  `get`, `list`, `count_stale`, `reconcile_stale`), `ReadinessProbe`; adapter
  `InMemoryExecutionHistory`; `MemoryReadinessProbe`.
* Recording in `ExecuteRegisteredAgentUseCase`: the RUNNING record is written before the runtime
  starts and **fails closed** (503, runtime not started). The terminal write is shielded, bounded
  by `history_write_timeout`, and never changes the caller's result or error; if it fails the record
  stays `running` and reconciliation marks it `interrupted`. The single execution deadline,
  cancellation propagation and the M1 mock endpoint (not recorded) are unchanged. No record exists
  when the agent cannot be resolved.
* In-memory capacity policy: terminal records are evicted oldest-first; **running records are never
  evicted**; if every slot is running, stale ones are reconciled first; if none is stale the start
  is refused with `EXECUTION_HISTORY_FULL` (503) and the execution does not start.
* API: `GET /executions`, `GET /executions/{id}`, `GET /health/ready`; `PersistenceBundle`
  injection through `create_app(persistence=...)`; startup reconciliation in the lifespan; CLI
  `python -m run_agentic reconcile-executions`.
* Not verified yet: anything against PostgreSQL. No Phase 2 check touched a database.

### Phase 3 deliverables (implemented; verified on the PostgreSQL test database)

* `infrastructure/postgres/models.py` (SQLAlchemy models, naming convention, schema `run_core`),
  `alembic.ini`, `migrations/env.py` (sync psycopg; migration login then `SET ROLE` owner; target from
  `MigrationSettings` or `Config.attributes["migration_target"]`), migration `0001_m3_initial_schema`
  (reviewed SQL), `schema_version.py` (`EXPECTED_SCHEMA_REVISION = "0001"`), `migration_target.py`.
* The destructive-operation guard moved into `infrastructure/postgres/disposable_guard.py` so the
  migration's `downgrade()` uses the same rule as the tests (`tests/support/database_identity.py`
  re-exports it). Offline (`--sql`) downgrades are refused.
* Schema as specified: UUID identities; unique key (`C` collation); at most one draft per agent;
  `(agent_id, number)` unique; lifecycle-timestamp CHECKs; `jsonb` config shape CHECK; execution
  terminal-state CHECKs; **exact-version reference** by composite FK
  `(version_id, agent_id, agent_version) -> agent_versions(version_id, agent_id, number)`; all FKs
  `RESTRICT`; three `BEFORE UPDATE` triggers (identity immutability, one-way archival, forward-only
  version lifecycle, immutable published content, immutable finished executions); explicit grants:
  runtime role `SELECT, INSERT, UPDATE` on the business tables and `SELECT` on `alembic_version`.
* Additions beyond the plan text, to confirm: (a) `display_name_folded` and `description_folded`
  `text` columns for casefold search parity (Phase 2 review decision 1; the shared fold function and
  its tests arrive with the Phase 4 repository); (b) a third trigger protecting finished execution
  records; (c) extra execution CHECKs (`error_code` format, `agent_version >= 1`, tokens recorded
  together); (d) the exact-version FK constraint is named `fk_agent_executions_exact_version`
  because the generated name would exceed PostgreSQL's 63-byte limit.
* Findings: the migration login role has no schema usage without `SET ROLE` (by design, so catalog
  reads of `run_core` objects in tests use the owner role); `GRANT` by the runtime role only
  produces a warning, so the test asserts nothing was granted instead of expecting an error.

### Phase 4 deliverables (implemented; verified on the PostgreSQL test database)

`PostgresAgentRepository` (`infrastructure/postgres/agent_repository.py`) implements the **unchanged**
M2 `AgentRepository` port. It passes the shared `AgentRepositoryContract` (32 tests, assertions
untouched), plus a new additive `AgentSearchContract` (13 tests) that runs against **both**
adapters and compares every result with the domain reference (`summarize` + `query_summaries`).

* **Transactions.** `PostgresDatabase` (`database.py`): one transaction per port method;
  `write_tx` (READ COMMITTED, commit) and `read_tx` (REPEATABLE READ, READ ONLY: items and total in
  one snapshot). Domain objects are returned after the transaction closed. Nothing connects at
  construction.
* **Locking.** Every write locks the agent row first (`FOR NO KEY UPDATE`, so execution-history
  foreign-key checks are not blocked) and then version rows in ascending number order. Version
  numbers are allocated from `last_version_number` under that lock. Check order is the M2 order:
  not found -> archived -> lifecycle -> revision. Unique indexes are only a backstop.
* **Search.** `fold_for_search` (= `str.casefold`) is the single definition; the repository writes
  `display_name_folded` / `description_folded` from the original strings on every write and matches
  with `strpos` on the folded text (so `%`, `_` and `\` are literal). Displayed version, derived
  status, filters, the six sort orders (tie-break `agent_id`, same direction) and offset paging match
  M2. The total is a separate `count(*)` in the same snapshot, so an offset past the end still
  reports the true total.
* **Error distinctions** (`errors.py`, no driver imports, fixed messages, `from None`): stale client
  revision -> `VersionConflictError` (409); SQLSTATE `40001`/`40P01` -> `TransactionAbortedError`
  (409, safe to retry); connection loss during COMMIT -> `CommitOutcomeUnknownError` (503);
  lock/statement/idle timeouts, pool exhaustion, connection and authentication failures ->
  `PersistenceUnavailableError` (503); anything else -> `PersistenceError` (500). Logs carry the
  exception class and SQLSTATE only.
* **Cancellation.** A cancelled operation (for example blocked on a row lock) invalidates its
  connection in a shielded cleanup: no connection is leaked, the server session ends and the pool
  stays usable.
* **Domain changes (both adapters).** D3: U+0000 is rejected in agent configuration strings, object
  keys and nested JSON values (`INVALID_AGENT_CONFIGURATION`, 422), because PostgreSQL `text` and
  `jsonb` cannot store it; a NUL in a search/filter text matches nothing.
  `PostgresConfig.application_name` was added (diagnostics, tests).

**Behavioural differences between the adapters** (found and documented, none affects the contract):
1. JSONB normalises object key order and numeric spelling (`1e20` -> `100000000000000000000`,
   `-0.0` -> `0`); values stay equal, but the order of keys read back may differ from the input.
2. Under contention PostgreSQL waits on the agent row lock (bounded by `lock_timeout`, then 503);
   the in-memory adapter queues behind an `asyncio.Lock` indefinitely.
3. PostgreSQL can fail in ways memory cannot (`TransactionAbortedError`, `CommitOutcomeUnknownError`,
   `PersistenceUnavailableError`); callers must handle those (API mapping exists since Phase 2).
4. Search has no index (a sequential `strpos` scan): fine for the expected registry sizes, to be
   revisited with a trigram index if registries grow large.
Not tested for lack of a deterministic trigger: a real server restart mid-transaction (covered by
fault injection and by terminating the backend before COMMIT).

### Phase 5 deliverables (implemented; verified on the PostgreSQL test database)

`PostgresExecutionHistoryRepository` (`infrastructure/postgres/execution_history.py`) implements the
`ExecutionHistoryRepository` port on `run_core.agent_executions` (revision `0001`, unchanged). It
reuses the Phase 4 `PostgresDatabase` transactions and error translation; the constraint-to-domain
mapping of writes was extracted to `writes.py` (`execute_write`) and is shared with the agent
repository.

* **Writes are short, single-statement transactions.** `record_started` inserts a RUNNING row (a
  duplicate id -> `ExecutionIdConflictError`; a missing agent/version violates the composite
  exact-version foreign key -> opaque `PersistenceError`). `record_finished` is
  `UPDATE ... WHERE execution_id = :id AND status = 'running'` and returns `rowcount == 1`.
* **Unknown vs zero usage.** `usage=None` is stored as NULL/NULL and `TokenUsage(0, 0)` as 0/0; both
  read back unchanged. Timestamps keep microseconds and are returned as UTC.
* **Atomic finalisation.** A second finaliser or a reconciler waits on the row lock, re-evaluates
  `status = 'running'` on the committed row and matches nothing, so exactly one transition wins and
  the terminal result is never changed. The loser reports `False` (finish) or does not count the
  row (reconcile).
* **Stale reconciliation.** One conditional `UPDATE`: `status = 'running' AND deadline_at < now -
  grace` (strict). Default time is the **database clock** (skew-safe across instances); an optional
  injected clock exists for exact boundary tests. Result: `interrupted`, `EXECUTION_INTERRUPTED`,
  `completed_at = now`, `duration_ms` and usage stay NULL (outcome unknown, nothing invented).
  Candidates are locked in ascending id order (`FOR UPDATE` subquery), so concurrent reconcilers
  cannot deadlock. `count_stale` is a read-only count. Reconciliation touches only history rows; it
  has no reference to agents or runtimes and never replays an execution.
* **Reads.** `get` joins `agents.key` for `agent_key`. `list` filters by agent, version and status,
  orders `started_at DESC, execution_id DESC`, and reads items and total in one REPEATABLE READ
  snapshot (a commit between the two statements is invisible to both; an empty page past the end
  keeps the true total).
* **Archiving an agent** never touches history (RESTRICT foreign keys, no DELETE grant); verified.

Verification: the unchanged shared `ExecutionHistoryContract` (12 tests) passes on both adapters.
Test fixtures (`tests/support/pg_history.py`) create the real agent and PUBLISHED version rows a
record refers to; `make_record` now derives `agent_key` from the agent id and `version_id` from
(agent, number) so that records are foreign-key-valid. Phase 2 assertions were not changed.

| Check | Real PostgreSQL | Fake / fault injection |
|---|---|---|
| Contract (12), field and usage preservation, error codes, exact version, FK refusal | yes | |
| Completion vs reconciliation, both lock orders (independent engines, lock queue) and 20 unsynchronised rounds; 4 concurrent reconcilers over 40 rows | yes | |
| Deadline + grace boundary (injected clock), database-clock reconciliation, repeat calls | yes | injected clock only |
| Never invokes the agent (handler call counter), recording through the use case | yes | |
| Get/list/filters/ordering/paging/empty-page total; single snapshot | yes | |
| Close and reopen the database, history readable; archived agent keeps history | yes | |
| Lock timeout, cancellation of a blocked write, connection lost during COMMIT (backend terminated) | yes | |
| Translation of `08006`, `55P03`, `40001`, `40P01`, `42501`, `57014` and no leakage; failed writes leave state unchanged | | yes (fake driver errors raised before the statement) |

Mutation checks: `<` -> `<=` in the stale predicate fails the boundary test; removing
`status = 'running'` from `record_finished` fails six tests.

### Phase 6 deliverables (implemented; verified on the PostgreSQL test database and with live processes)

* **Backend selection** (`api/container.py`). `build_persistence` returns the in-memory bundle or, for
  `postgresql`, one `PostgresDatabase` (one engine, pool and session factory) shared by
  `PostgresAgentRepository` and `PostgresExecutionHistoryRepository`, plus a readiness probe, a
  startup check and a close hook. `REPOSITORY_BACKEND_UNAVAILABLE` was removed. The PostgreSQL
  modules are imported lazily, so memory mode still imports no database library and needs no
  credentials; production still rejects memory mode (D12). API and domain contracts are unchanged.
* **Lifespan** (`main.py`). Order: verify -> reconcile stale executions -> serve -> on exit (also after a
  failed startup) `Container.aclose()`: drain outstanding history writes (bounded), stop the
  validation executor, dispose the engine. Each step runs even if an earlier one fails.
* **Startup verification** (`infrastructure/postgres/startup.py`): connectivity and credentials,
  role privileges (not superuser, no CREATEDB/CREATEROLE/REPLICATION/BYPASSRLS, no CREATE on the
  database, `public` or `run_core`), then exact revision `0001`. Failure raises `StartupFailedError`
  with one reason (`DATABASE_UNAVAILABLE`, `DATABASE_AUTH_FAILED`, `DATABASE_SCHEMA_MISSING`,
  `DATABASE_SCHEMA_INCOMPATIBLE`, `DATABASE_ROLE_TOO_PRIVILEGED`), logged as `startup failed` with
  that `reason` only. No driver text, host, user, database name or password appears. No fallback to
  memory; no migration is ever run by the application.
* **Readiness**: `/health/ready` runs `PostgresReadinessProbe` (one pooled read, bounded by
  `READINESS_TIMEOUT_SECONDS`) and reports `repository`/`database`/`schema`; `/health` stays pure
  liveness. A cancelled (timed-out) probe releases its connection.
* **Launcher** (`python -m run_agentic serve`, `run_agentic/loops.py`): uvicorn with
  `loop="run_agentic.loops:selector_loop_factory"` (D1). `reconcile-executions [--dry-run]
  [--grace-seconds N]` is unchanged, now closes the engine, and is independent of startup recovery.

| Evidence | Real PostgreSQL | In-process TestClient | Live OS process | Fake / injected |
|---|---|---|---|---|
| Wiring, full register -> publish -> execute -> history flow, legacy M1 endpoint unrecorded, restart, shutdown releases every connection (`pg_stat_activity`) | yes | yes | | |
| Launcher on 127.0.0.1 with the test app role: register, publish, execute, read history by execution ID, graceful stop, fresh process returns the same agent, version and execution; recorded `version_id` equals the executed one; process output contains no credentials | yes | | **yes** | |
| Startup refusal: wrong password, unreachable port, newer/older/absent revision | yes | yes | yes (auth, unreachable, newer) | |
| Overprivileged role (connection acting as the owner role via `SET ROLE`) | yes | yes | | |
| Verification precedes recovery (stale row untouched on refusal); grace period respected | yes | yes | | |
| Outage after healthy start (TCP proxy: reset and silent partition): liveness 200, readiness 503 `NOT_READY` within timeout, recovery to 200 without restart; partition at startup bounded by connect timeout | yes (real network failure) | yes | | |
| Readiness with an incompatible schema, recovery after restoring it | yes | yes | | |
| `reconcile-executions`: dry run counts and changes nothing, real run reconciles once, repeat is 0, works with no application running | yes | in-process `cli.main` | yes (subprocess) | |
| Reason/privilege classification tables, launcher arguments | | | | yes (unit tests, no I/O) |

Notes. (1) Under Windows, uvicorn finishes its graceful shutdown and then re-raises Ctrl+Break, so
a graceful stop exits with code 3 (0 elsewhere); the test asserts the lifespan's `application
stopped` log as the evidence of completion. (2) A pooled connection that died during an outage is
detected by pre-ping; the first readiness probe after recovery can still fail once before the pool
heals, so recovery is awaited, not instantaneous (bounded retry in the test, 15 s).
(3) The `TimeoutError` branch of the startup check (overall bound) and a role row that does not exist
are not exercised by a test.

### Phase 7 deliverables (demonstration and review)

* `scripts/demo/m3_demo.ps1` (+ `m3_demo_tools.py`) and `tests/integration/postgres/test_pg_demo.py`
  run the 18 steps over real HTTP with the real launcher, a mock agent and `run_agentic_test`: the
  connected database identity (name `*_test`, expected login role, disposable marker) is verified
  before any change; Alembic runs as the test **migrator**; the servers run as the test **app**
  role; each run uses a unique agent key; only processes the demo started are stopped (by recorded
  pid). Steps: 1 migrate/revision 0001; 2-3 start and readiness; 4-5 register, publish v1; 6-7
  execute v1 and read its history record (exact version); 8 draft and publish v2; 9 graceful stop;
  10 fresh process; 11 both versions; 12 original execution still references v1; 13 default
  execution runs v2 (result and history); 14 archive v2; 15 default falls back to v1; 16 archive the
  agent; 17 execute -> 409 `AGENT_NOT_EXECUTABLE`; 18 records v1, v2, v1 readable by ID, the rejected
  request added no run. Both the script and the test (which also runs the script) pass 18/18; the
  script was also run repeatedly against the same database.
* **Graceful stop** is judged by (a) lifecycle completion (`application stopped` log), (b) the
  process having exited without being killed, and (c) the listening port being released (connection
  refused *and* the port can be bound again); the Windows exit code 3 is not accepted on its own.
* **Overall startup timeout** is verified deterministically
  (`test_the_overall_startup_timeout_bounds_startup_and_cleans_up`): a real silent network
  partition, a driver connect timeout of 30 s and an overall bound of 0.5 s; startup fails in under
  5 s with `DATABASE_UNAVAILABLE`, nothing sensitive in the error or logs, the validation executor
  stopped, the engine disposed and no connection checked out.
* **No transaction while an agent runs** (`test_pg_no_open_transaction.py`): while a handler is held
  open, `pg_stat_activity` shows no open transaction for the application and the history row is
  already committed as `running`.
* **Backup**: the documented `pg_dump --role` command works against the test database
  (`test_pg_backup.py`). **A restore has not been demonstrated**: it needs a separate empty
  database, creating one needs the superuser/administrator, and the test roles lack CREATEDB. No
  database was created, dropped or overwritten. Rehearse a restore before relying on the procedure.
* ADRs 0012-0015, `docs/api/README.md`, `docs/database/operations.md`; README, setup and roadmap updated.

## 5. Settings reference (Phase 1)

See `.env.example` for every `RUN_AGENTIC_*` key and default. Cross-field rules, enforced in every
mode: `lock_timeout < statement_timeout <= idle_in_transaction_timeout`; `readiness_timeout <=
connect_timeout + 1`. PostgreSQL mode additionally requires name, user and password, forbids the
`postgres` user, requires `sslmode` verify-ca/verify-full when `SSLROOTCERT` is set (and the file to
exist), and requires `verify-full` in production.

## 5a. Acceptance review (plan section 23)

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | M2 tests pass; no assertion weakened | Met, with approved amendments | Memory suite 669 passed. Pre-existing tests changed only where an approved decision required it: operation count (3 new endpoints), production settings (D12), packaging dependency rule (approved dependencies), architecture/config tests extended additively. |
| 2 | `PostgresAgentRepository` passes the unchanged `AgentRepositoryContract` and the additive search contract | Met | `test_pg_agent_repository_contract.py`, `test_pg_agent_search_contract.py`, `test_pg_agent_repository_behaviour.py` (real PostgreSQL) |
| 3 | Both history adapters pass `ExecutionHistoryContract` | Met | `test_in_memory_execution_history.py`, `test_pg_execution_history_contract.py` |
| 4 | Migration creates the schema; no drift; downgrade/upgrade round trip on the test DB | Met on the test DB | `test_migration_0001.py`, `test_migration_downgrade.py` (programmatic Alembic). **Outstanding:** `alembic upgrade head` on `run_agentic_db` is an explicit operator step (back up first) and was not run. |
| 5 | App connects as the app role; superuser/DDL roles refused; app role cannot DELETE/TRUNCATE/CREATE | Met | `test_migration_0001.py` (privileges), `test_pg_application.py` (role refused, via `SET ROLE` owner) |
| 6 | Startup fails fast with a sanitised reason; never falls back | Met | `test_pg_application.py`, `test_startup_modes.py`; live process in `test_pg_live_server.py` (auth, unreachable, schema) |
| 7 | Readiness 200/503 within its timeout; `/health` unchanged | Met | `test_pg_application.py` (reset and silent partition, recovery, schema), live process |
| 8 | Exact-version terminal records; no transaction open during execution | Met | `test_pg_execution_history_behaviour.py`, `test_pg_no_open_transaction.py`, demo steps 6-7, 12-13, 15, 18 |
| 9 | Stale runs become `interrupted` only after deadline + grace; nothing re-run | Met | Boundary, race and never-invokes-agent tests (Phase 5); CLI tests; startup grace test |
| 10 | No secret in logs, error bodies or reprs | Met | Redaction tests (Phase 1), sanitised-failure assertions in Phases 4-7, live process output checked, demo output checked |
| 11 | Full `--require-postgres` run passes with >=90% statement and branch coverage; skips reported | Met | 928 passed, 0 failed, 0 skipped; coverage 99% (3135 statements, 34 missed; 544 branches, 9 partial) |
| 12 | The 18-step demo runs manually and as a test | Met | Script and `test_pg_demo.py`, 18/18 each |
| 13 | Docs, ADR-0012..0015, spec, roadmap updated; items marked done only after verification | Met | This document, `docs/adr/0012-0015`, `docs/api/`, `docs/database/operations.md`, `docs/ROADMAP.md` |

Residual limitations (tracked, not hidden): restore not demonstrated; `run_agentic_db` not yet
migrated or served (operator step); Windows needs the selector loop; search is a sequential scan;
offset pagination only; history has no automatic retention; recovery marks a finished-but-unrecorded
run `interrupted`; an exact-revision startup check makes rolling upgrades an M10 concern; TLS
verification, authentication, authorization, rate limiting and the other production-readiness gate
items remain open (M8-M10).

## 6. Known limitations (current)

See the residual limitations after the acceptance table (5a). The interactive password prompts of the
bootstrap script (`\password`) require a real terminal and have not been exercised by automated checks.
