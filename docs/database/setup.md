# PostgreSQL setup on Windows (local development and tests)

Applies to M3 and later. You run the administrative steps yourself; **no password is ever typed
into the Claude conversation, committed, or stored in a script.** Claude Code never reads your
`.env*` files unless you explicitly ask it to.

## What gets created

| Object | Development | Integration tests |
|---|---|---|
| Database | `run_agentic_db` | `run_agentic_test` (disposable; carries a marker comment) |
| Owner role (`NOLOGIN`, owns database, schema `run_core`, tables) | `run_agentic_owner` | `run_agentic_test_owner` |
| Migration login role (Alembic; reaches the owner only through `SET ROLE`) | `run_agentic_migrator` | `run_agentic_test_migrator` |
| Runtime login role (the application) | `run_agentic_app` | `run_agentic_test_app` |

Runtime role privileges: `CONNECT`, `USAGE` on schema `run_core`, `SELECT/INSERT/UPDATE` on the
business tables (granted per table by migrations), `SELECT` on `alembic_version`. It has **no**
`DELETE`, `TRUNCATE`, `CREATE`, `TEMP`, `REFERENCES`, `TRIGGER`, no role memberships and cannot
`SET ROLE`. The application refuses to start as a superuser (checked at startup, Phase 6).

## Prerequisites

PostgreSQL 17 is installed as the Windows service `postgresql-x64-17`. In PowerShell:

```powershell
$psql = "C:\Program Files\PostgreSQL\17\bin\psql.exe"
Get-Service postgresql-x64-17                       # Status should be Running
& $psql --version                                   # psql (PostgreSQL) 17.x
```

Confirm the server only listens locally (run as `postgres`; it prompts for that password):

```powershell
& $psql -h 127.0.0.1 -U postgres -d postgres -c "SHOW listen_addresses;" -c "SHOW password_encryption;"
```

Expect `localhost` (or `127.0.0.1`) and `scram-sha-256`. If `listen_addresses` is `*`, change it in
`postgresql.conf` and restart the service; this project must not be reachable from the network.

## Step 1 - Create the development database (once)

From the repository root (`run-agentic-core`):

```powershell
& $psql -h 127.0.0.1 -U postgres -d postgres `
  -v db_name=run_agentic_db `
  -v owner_role=run_agentic_owner `
  -v migrator_role=run_agentic_migrator `
  -v app_role=run_agentic_app `
  -v is_test=false `
  -f scripts\db\bootstrap.sql
```

1. `psql` asks for the **postgres** superuser password (hidden). This is the only time it is used.
2. It then asks for the **migration role** password (typed twice, hidden), then the **runtime role**
   password (typed twice, hidden). Use a different strong password for each role.

Generate a password without displaying it, then paste it into the hidden prompt (right-click pastes
in the Windows console); repeat for each role:

```powershell
$b = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Fill($b)
([Convert]::ToBase64String($b) -replace '[+/=]','x') | Set-Clipboard
```

Passwords made this way contain only letters and digits, so they are safe in `.env` files. Keep a
copy in your password manager; you need it in Step 3.

## Step 2 - Create the integration-test database (once)

Different database, different roles, different passwords:

```powershell
& $psql -h 127.0.0.1 -U postgres -d postgres `
  -v db_name=run_agentic_test `
  -v owner_role=run_agentic_test_owner `
  -v migrator_role=run_agentic_test_migrator `
  -v app_role=run_agentic_test_app `
  -v is_test=true `
  -f scripts\db\bootstrap.sql
```

The script sets the comment `run-agentic disposable test database` on this database. Test code
refuses destructive operations unless the connected database name ends with `_test`, the login role
is the configured test role **and** this marker is present - all three together.

## What the script guarantees (safe to re-run)

* Stops at the first error. Creates only what is missing; **never drops or alters** an existing
  role, database or schema, and **never replaces an existing password**. A password prompt only
  appears for a login role that has none yet.
* Existing roles are verified (no superuser / createdb / createrole / replication / bypassrls, correct
  login flag, no surprising memberships). If a role, database or schema already exists with
  unsafe attributes or a different owner, it **aborts without modifying anything**.
* If it stops half-way (for example you closed the window at a password prompt), run the same
  command again: it resumes and re-verifies the final privilege model.
* Table grants are explicit. Tables are created later by Alembic, which grants the runtime role
  exactly `SELECT, INSERT, UPDATE` on each business table and `SELECT` on `alembic_version`.
  Re-running the script after migrations re-applies and re-verifies them for `agents`, `agent_versions`, `agent_executions` and `alembic_version` only; the grants on later tables come from the migrations alone (specification 005 section 22.4).

Optional hardening the script deliberately does **not** do, because it changes a shared system
database: `REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;` (by default any role can connect to the
maintenance database `postgres`, though it can do nothing there).

## Step 3 - Configure credentials locally (ignored files)

All three files below are ignored by Git (`.gitignore` ignores `.env` and `.env.*`, except the
committed `*.example` templates). **Your existing `.env` is never overwritten**: add the new lines by
hand.

1. **Runtime** - open your existing `.env` and add the M3 block from `.env.example`. At minimum:

   ```
   RUN_AGENTIC_REPOSITORY_BACKEND=memory
   RUN_AGENTIC_DATABASE_NAME=run_agentic_db
   RUN_AGENTIC_DATABASE_USER=run_agentic_app
   RUN_AGENTIC_DATABASE_PASSWORD=<type the runtime role password here>
   ```

   Keep `memory` until migrations have been applied (Phase 3+); then switch to `postgresql`.
   The unused `DATABASE_URL=` line from older templates can be deleted from your `.env`; nothing
   reads it. Blank values are treated as unset.

2. **Migrations** - `Copy-Item .env.migrations.example .env.migrations`, then set
   `RUN_AGENTIC_MIGRATION_DATABASE_PASSWORD` to the **migration role** password. The running
   application never loads this file.

3. **Integration tests** - `Copy-Item .env.test.example .env.test`, then set
   `RUN_AGENTIC_TEST_DB_APP_PASSWORD` and `RUN_AGENTIC_TEST_DB_MIGRATOR_PASSWORD` to the **test**
   role passwords.

Rules for values in these files: no spaces around `=`, no quotes needed for generated passwords;
if you choose your own password containing `#`, `$`, `\` or spaces, wrap it in single quotes. Never
put a password into a URL, a script, shell history or a chat message. Passwords are held as secrets
in memory, are masked in logs, and the application passes the password to the driver separately
from the connection URL.

### Check the logins (prompts for the password; nothing is stored)

```powershell
& $psql "host=127.0.0.1 port=5432 dbname=run_agentic_db user=run_agentic_app" -c "SELECT current_user, current_database();"
& $psql "host=127.0.0.1 port=5432 dbname=run_agentic_test user=run_agentic_test_app" -c "SELECT current_user;"
```

## Step 4 - Verify the privilege model (optional, read-only)

```powershell
& $psql -h 127.0.0.1 -U postgres -d run_agentic_db -c "\du run_agentic_*" -c "\dn+ run_core" -c "\l+ run_agentic_db"
```

Expected: no role has Superuser/Create DB/Create role; `run_agentic_migrator` is a member of
`run_agentic_owner`; schema `run_core` is owned by `run_agentic_owner` with `USAGE` for the runtime
role; the database ACL contains only the three roles above.

## pgAdmin 4 alternative

You can do everything the script does in pgAdmin, but the script is the reviewed, verifiable path.
If you prefer pgAdmin:

1. **Login/Group Roles -> Create**: `run_agentic_owner` (Privileges: *Can login* **off**), then
   `run_agentic_migrator` and `run_agentic_app` (*Can login* **on**, set a password in *Definition*).
   Leave Superuser, Create roles, Create databases, Replication and Bypass RLS **off** for all three.
2. **Databases -> Create**: name `run_agentic_db`, Owner `run_agentic_owner`, Definition: Encoding
   `UTF8`, Template `template0`, Locale provider `builtin`, builtin locale `C.UTF-8`, Collation
   and Character type `C`.
3. Query Tool on `postgres` as the superuser, then on `run_agentic_db`: run the statements from
   section 5 of `scripts/db/bootstrap.sql` (`REVOKE`, `GRANT CONNECT`, `CREATE SCHEMA run_core
   AUTHORIZATION run_agentic_owner`, `GRANT USAGE`, `GRANT run_agentic_owner TO run_agentic_migrator
   WITH INHERIT FALSE, SET TRUE`). Create the test database the same way with the `*_test*` names and
   run `COMMENT ON DATABASE run_agentic_test IS 'run-agentic disposable test database';`.
4. Run the verification block (section 6 of the script) afterwards: easiest is to run the script
   itself with `-v prompt_passwords=false`; it only verifies what already exists.

## Backups and recovery

Verification status: the `pg_dump --role` command below was run against the disposable test database
and the archive listing checked (`tests/integration/postgres/test_pg_backup.py`). A **restore has not
been demonstrated**: it needs a separate empty database, which the test roles cannot create and which
requires the administrator (superuser) bootstrap. Rehearse one before relying on this procedure.

Take a backup **before every migration** against `run_agentic_db`. Back up as the **owner role**:
the migration login role deliberately has no table privileges, so `pg_dump` logs in as the
migrator and switches to the owner with `--role`:

```powershell
$pgdump = "C:\Program Files\PostgreSQL\17\bin\pg_dump.exe"
New-Item -ItemType Directory -Force backups | Out-Null          # backups\ is git-ignored
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
& $pgdump -h 127.0.0.1 -U run_agentic_migrator --role=run_agentic_owner `
  -Fc -n run_core -f "backups\run_agentic_db-$stamp.dump" run_agentic_db
```

It prompts for the migration role password. Treat dump files as sensitive data (they contain agent
configurations and execution metadata); they are ignored by Git (`backups/`, `*.dump`).

**Restore only into a new database, never over `run_agentic_db`.** Create an empty database with
the same roles, restore, inspect, then decide:

```powershell
& $psql -h 127.0.0.1 -U postgres -d postgres -v db_name=run_agentic_restore `
  -v owner_role=run_agentic_owner -v migrator_role=run_agentic_migrator `
  -v app_role=run_agentic_app -v is_test=false -f scripts\db\bootstrap.sql
$pgrestore = "C:\Program Files\PostgreSQL\17\bin\pg_restore.exe"
& $pgrestore -h 127.0.0.1 -U run_agentic_migrator --role=run_agentic_owner `
  -d run_agentic_restore --no-owner "backups\run_agentic_db-$stamp.dump"
```

`pg_restore --list <file>` shows an archive's contents without restoring. Migrations are never
downgraded against `run_agentic_db`: there is no override for that. Roll back by restoring a backup
into a new database and pointing `RUN_AGENTIC_DATABASE_NAME` at it. Production uses WAL archiving and
point-in-time recovery with defined RPO/RTO and restore drills (tracked in the production-readiness
gate, M10).

## TLS

Local development over `127.0.0.1` uses `sslmode=prefer`. For any non-local database set
`RUN_AGENTIC_DATABASE_SSLMODE=verify-full` (mandatory when `RUN_AGENTIC_ENVIRONMENT=production`) and,
if the server certificate is signed by a private CA, `RUN_AGENTIC_DATABASE_SSLROOTCERT` to the CA
file. Configure the server with `ssl = on` and a certificate whose name matches the host you connect to.

## Windows event loop (important when starting the server in PostgreSQL mode)

Verified in the Phase 0 spike (psycopg 3.3, SQLAlchemy 2.1, uvicorn 0.56, Python 3.12): psycopg's async
mode **does not work on the default Windows `ProactorEventLoop`**, which is what a plain
`uvicorn ...`, `asyncio.run`, Starlette's `TestClient` and pytest-asyncio use. See
`docs/specifications/003-postgresql-persistence.md` (section "Phase 0 findings") for the results.
The supported launcher is `uv run python -m run_agentic serve` (it passes
`run_agentic.loops:selector_loop_factory` to uvicorn); with plain uvicorn add
`--loop run_agentic.loops:selector_loop_factory`. See `docs/database/operations.md`. The spike
itself can be re-run:

```powershell
uv run python scripts\spikes\windows_event_loop_spike.py --source env-test
```

## Migrations (Alembic)

Migrations are applied **only by explicit commands**, never when the application starts. They run
as the migration login role and then `SET ROLE` to the owner role, using `.env.migrations` (or
`RUN_AGENTIC_MIGRATION_*` variables); the runtime `.env` is never read. The revision table is
`run_core.alembic_version`. Run from the repository root:

```powershell
uv run alembic current            # applied revision
uv run alembic upgrade head       # apply (take a backup first on run_agentic_db)
uv run alembic check              # models and database agree?
uv run alembic upgrade head --sql # review the SQL offline
```

Downgrades drop data. They run only when the connected database name ends in `_test`, the login
role is the configured one and the database carries the disposable-test marker, so they can never
run against `run_agentic_db`. Roll the development database back by restoring a backup into a new
database. The automated PostgreSQL tests use the *test* migrator and test application roles from
`.env.test`; they never touch `run_agentic_db`.

```powershell
uv run pytest tests/integration -p no:cacheprovider --require-postgres   # PostgreSQL checks only
uv run pytest -m "not postgres"                                          # memory-backed checks only
```

Without a reachable, configured test database the PostgreSQL tests are **skipped with a reason**;
`--require-postgres` turns that into a failure. A skip is not a verification.
