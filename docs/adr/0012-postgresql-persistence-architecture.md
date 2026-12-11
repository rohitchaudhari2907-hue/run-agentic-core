# ADR-0012: PostgreSQL persistence architecture

Status: Accepted (M3)

## Context
M2 stores agents in memory. M3 needs durable, multi-process-safe storage behind the existing ports without changing use cases, API contracts or domain rules, on Windows without Docker.

## Decision
- PostgreSQL 17, schema `run_core`, three tables (`agents`, `agent_versions`, `agent_executions`) plus `run_core.alembic_version`. SQLAlchemy 2 async with psycopg 3; Alembic for migrations (sync psycopg in `migrations/env.py`).
- SQLAlchemy is imported only under `infrastructure/postgres/` (architecture test); psycopg and Alembic are never imported from `src`. ORM rows never leave the adapter; mappers rebuild frozen domain objects.
- Three roles: `*_owner` (NOLOGIN, owns objects), `*_migrator` (Alembic; reaches the owner with `SET ROLE`), `*_app` (runtime; SELECT/INSERT/UPDATE only, SELECT on `alembic_version`). The superuser is used only for the one-time bootstrap script. Credentials live only in ignored env files; the password is passed to the driver outside the URL.
- Integrity is enforced in the database as well as in code: CHECK constraints, a partial unique index (one draft per agent), an exact-version composite foreign key for history, and BEFORE UPDATE guard triggers (immutable identity, published configuration immutable, counters never decrease). Agents and versions are never deleted.
- Migrations run only by explicit command. Destructive operations (downgrade, TRUNCATE in tests) require the connected database name (`*_test`), the expected login role and the disposable marker comment to agree; the development database can never satisfy that.
- Search stays Python-compatible: folded text columns (`str.casefold`) are written on every write and matched with `strpos`.

## Consequences
+ The same contract suites prove both adapters. + A compromised runtime role cannot change the schema or delete data.
− JSONB normalises key order and number spelling (values stay equal). − Search is a sequential scan; add a trigram index if registries grow.
