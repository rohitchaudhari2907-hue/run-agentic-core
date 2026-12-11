-- =====================================================================================
-- RUN Agentic Core - PostgreSQL bootstrap (administrative, run ONCE per database)
--
-- Run as a PostgreSQL superuser (for example "postgres") connected to the maintenance
-- database "postgres". This is the only step that needs superuser rights; the application
-- and Alembic never connect as a superuser.
--
-- Required psql variables (see docs/database/setup.md for the exact commands):
--   db_name         database to create, e.g. run_agentic_db | run_agentic_test
--   owner_role      NOLOGIN role that owns the database, schema and tables
--   migrator_role   LOGIN role used by Alembic; reaches the owner role through SET ROLE only
--   app_role        LOGIN role used by the running application (DML only)
--   is_test         true for the disposable test database, false otherwise
-- Optional:
--   prompt_passwords  true (default) | false. false skips the interactive password prompts
--                     (set passwords later, e.g. in pgAdmin; also used by automated checks).
--
-- Safety properties
--   * Stops at the first error (ON_ERROR_STOP).
--   * Idempotent and resumable: it only creates what is missing. Re-run it after a failure.
--   * Never drops anything. Never ALTERs an existing role, never changes an existing password
--     (a password prompt appears only for a LOGIN role that has no password yet), never
--     touches a database or schema that the expected owner role does not own - it aborts.
--   * Existing roles are VERIFIED (no superuser/createdb/createrole/replication/bypassrls, the
--     expected LOGIN flag, no surprising memberships) and the script aborts if they are unsafe.
--   * Passwords are typed into psql's hidden prompt and sent as SCRAM hashes. They are never
--     placed in this file, in variables, in shell history or in logs.
--   * Table privileges are explicit (never ALTER DEFAULT PRIVILEGES). The tables do not exist
--     yet on a first run, so grants are issued only for tables that exist; each migration also
--     grants explicitly on the tables it creates. Re-running this script after migrations
--     re-applies and re-verifies them.
-- =====================================================================================

\set ON_ERROR_STOP on

\if :{?db_name}
\else
  \echo 'ERROR: missing required variable: -v db_name=...'
  DO $$ BEGIN RAISE EXCEPTION 'Missing required psql variable db_name.'; END $$;
\endif
\if :{?owner_role}
\else
  \echo 'ERROR: missing required variable: -v owner_role=...'
  DO $$ BEGIN RAISE EXCEPTION 'Missing required psql variable owner_role.'; END $$;
\endif
\if :{?migrator_role}
\else
  \echo 'ERROR: missing required variable: -v migrator_role=...'
  DO $$ BEGIN RAISE EXCEPTION 'Missing required psql variable migrator_role.'; END $$;
\endif
\if :{?app_role}
\else
  \echo 'ERROR: missing required variable: -v app_role=...'
  DO $$ BEGIN RAISE EXCEPTION 'Missing required psql variable app_role.'; END $$;
\endif
\if :{?is_test}
\else
  \echo 'ERROR: missing required variable: -v is_test=true|false'
  DO $$ BEGIN RAISE EXCEPTION 'Missing required psql variable is_test.'; END $$;
\endif
\if :{?prompt_passwords}
\else
  \set prompt_passwords true
\endif

\set test_marker 'run-agentic disposable test database'
\set dev_marker 'run-agentic development database'

-- Hand the variables to server-side code (DO blocks cannot read psql variables).
-- Settings are per session, so this block is repeated after \connect.
SELECT set_config('bootstrap.db_name', :'db_name', false) AS _db,
       set_config('bootstrap.owner_role', :'owner_role', false) AS _owner,
       set_config('bootstrap.migrator_role', :'migrator_role', false) AS _migrator,
       set_config('bootstrap.app_role', :'app_role', false) AS _app,
       set_config('bootstrap.is_test', :'is_test', false) AS _is_test,
       set_config('bootstrap.prompt_passwords', :'prompt_passwords', false) AS _prompt,
       set_config('bootstrap.marker',
                  CASE WHEN :'is_test' = 'true' THEN :'test_marker' ELSE :'dev_marker' END,
                  false) AS _marker
\gset _cfg_

-- 1. Validate the inputs and the environment before anything is created ----------------
DO $$
DECLARE
  db       text := current_setting('bootstrap.db_name');
  owner    text := current_setting('bootstrap.owner_role');
  migrator text := current_setting('bootstrap.migrator_role');
  app      text := current_setting('bootstrap.app_role');
  is_test  text := current_setting('bootstrap.is_test');
  name     text;
BEGIN
  IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
    RAISE EXCEPTION 'Run this script as a PostgreSQL superuser (for example postgres): it creates roles and a database.';
  END IF;
  FOREACH name IN ARRAY ARRAY[db, owner, migrator, app] LOOP
    IF name !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
      RAISE EXCEPTION 'Invalid identifier %: use lowercase letters, digits and underscores only.', quote_literal(name);
    END IF;
  END LOOP;
  IF db IN ('postgres', 'template0', 'template1') THEN
    RAISE EXCEPTION 'Refusing to use the system database name %.', db;
  END IF;
  IF owner IN ('postgres') OR migrator IN ('postgres') OR app IN ('postgres') THEN
    RAISE EXCEPTION 'The postgres superuser role must not be used for application roles.';
  END IF;
  IF owner = migrator OR owner = app OR migrator = app THEN
    RAISE EXCEPTION 'owner_role, migrator_role and app_role must be three different roles.';
  END IF;
  IF is_test NOT IN ('true', 'false') THEN
    RAISE EXCEPTION 'is_test must be true or false.';
  END IF;
  IF (is_test = 'true') <> (db LIKE '%\_test') THEN
    RAISE EXCEPTION 'is_test must be true exactly when the database name ends with _test.';
  END IF;
  FOREACH name IN ARRAY ARRAY[owner, migrator, app] LOOP
    IF (is_test = 'true') <> (name LIKE '%test%') THEN
      RAISE EXCEPTION 'Role % does not match is_test=%: test roles must contain "test"; development roles must not (this keeps the two environments from sharing roles).', name, is_test;
    END IF;
  END LOOP;
  IF current_setting('password_encryption') <> 'scram-sha-256' THEN
    RAISE EXCEPTION 'password_encryption must be scram-sha-256 (currently %).', current_setting('password_encryption');
  END IF;
END
$$;

-- 2. Roles: create only what is missing; verify (never modify) what already exists ------
DO $$
DECLARE
  r record;
BEGIN
  FOR r IN
    SELECT * FROM (VALUES
      (current_setting('bootstrap.owner_role'),    false),
      (current_setting('bootstrap.migrator_role'), true),
      (current_setting('bootstrap.app_role'),      true)
    ) AS t(name, can_login)
  LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r.name) THEN
      IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname = r.name
          AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
               OR rolcanlogin <> r.can_login)
      ) THEN
        RAISE EXCEPTION 'Role % already exists with unsafe or unexpected attributes. It was NOT modified; fix it manually or choose another name.', r.name;
      END IF;
      RAISE NOTICE 'Role % already exists and was left unchanged.', r.name;
    ELSE
      EXECUTE format(
        'CREATE ROLE %I %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
        r.name, CASE WHEN r.can_login THEN 'LOGIN' ELSE 'NOLOGIN' END);
      RAISE NOTICE 'Created role %.', r.name;
    END IF;
  END LOOP;
END
$$;

-- 3. Passwords: only for LOGIN roles that have none. Existing credentials are never replaced.
SELECT (rolpassword IS NULL)::text AS need_migrator_password
  FROM pg_authid WHERE rolname = :'migrator_role' \gset
SELECT (rolpassword IS NULL)::text AS need_app_password
  FROM pg_authid WHERE rolname = :'app_role' \gset

\if :prompt_passwords
  \if :need_migrator_password
    \echo
    \echo 'Choose a password for the migration role (hidden input; it is hashed before sending):'
    \password :migrator_role
  \else
    \echo 'Migration role already has a password: left unchanged.'
  \endif
  \if :need_app_password
    \echo
    \echo 'Choose a DIFFERENT password for the application role (hidden input):'
    \password :app_role
  \else
    \echo 'Application role already has a password: left unchanged.'
  \endif
\else
  \echo 'prompt_passwords=false: no passwords were set. Set them before first use.'
\endif

-- 4. Database: create only if missing; never touch one the owner role does not own -------
SELECT format(
         'CREATE DATABASE %I OWNER %I TEMPLATE template0 ENCODING %L LOCALE_PROVIDER builtin BUILTIN_LOCALE %L LC_COLLATE %L LC_CTYPE %L',
         :'db_name', :'owner_role', 'UTF8', 'C.UTF-8', 'C', 'C')
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db_name')
\gexec

DO $$
DECLARE
  actual_owner text;
BEGIN
  SELECT pg_get_userbyid(datdba) INTO actual_owner
    FROM pg_database WHERE datname = current_setting('bootstrap.db_name');
  IF actual_owner IS DISTINCT FROM current_setting('bootstrap.owner_role') THEN
    RAISE EXCEPTION 'Database % exists but is owned by %, not by %. Refusing to modify it.',
      current_setting('bootstrap.db_name'), actual_owner, current_setting('bootstrap.owner_role');
  END IF;
END
$$;

-- 5. Inside the target database ------------------------------------------------------------
\connect :db_name

SELECT set_config('bootstrap.db_name', :'db_name', false) AS _db,
       set_config('bootstrap.owner_role', :'owner_role', false) AS _owner,
       set_config('bootstrap.migrator_role', :'migrator_role', false) AS _migrator,
       set_config('bootstrap.app_role', :'app_role', false) AS _app,
       set_config('bootstrap.is_test', :'is_test', false) AS _is_test,
       set_config('bootstrap.prompt_passwords', :'prompt_passwords', false) AS _prompt,
       set_config('bootstrap.marker',
                  CASE WHEN :'is_test' = 'true' THEN :'test_marker' ELSE :'dev_marker' END,
                  false) AS _marker
\gset _cfg_

-- Disposable-test marker (also what the test suite checks before any destructive operation).
DO $$
DECLARE
  existing text := obj_description(
    (SELECT oid FROM pg_database WHERE datname = current_database()), 'pg_database');
  wanted   text := current_setting('bootstrap.marker');
BEGIN
  IF existing IS NULL THEN
    EXECUTE format('COMMENT ON DATABASE %I IS %L', current_database(), wanted);
  ELSIF existing <> wanted THEN
    RAISE EXCEPTION 'Database % carries a different comment than expected for is_test=%. Refusing to continue.',
      current_database(), current_setting('bootstrap.is_test');
  END IF;
END
$$;

REVOKE ALL ON DATABASE :"db_name" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db_name" TO :"migrator_role", :"app_role";
REVOKE ALL ON SCHEMA public FROM PUBLIC;

CREATE SCHEMA IF NOT EXISTS run_core AUTHORIZATION :"owner_role";

DO $$
DECLARE
  actual_owner text;
BEGIN
  SELECT pg_get_userbyid(nspowner) INTO actual_owner FROM pg_namespace WHERE nspname = 'run_core';
  IF actual_owner IS DISTINCT FROM current_setting('bootstrap.owner_role') THEN
    RAISE EXCEPTION 'Schema run_core exists but is owned by %, not by %. Refusing to modify it.',
      actual_owner, current_setting('bootstrap.owner_role');
  END IF;
END
$$;

REVOKE ALL ON SCHEMA run_core FROM PUBLIC;
GRANT USAGE ON SCHEMA run_core TO :"app_role";

-- The migration role holds no DDL rights of its own: it can only SET ROLE to the owner.
GRANT :"owner_role" TO :"migrator_role" WITH INHERIT FALSE, SET TRUE;

-- Explicit business-table grants (DML only, no DELETE/TRUNCATE) and read-only access to the
-- migration metadata. Applied only to tables that already exist; see the header note.
DO $$
DECLARE
  tbl text;
  app text := current_setting('bootstrap.app_role');
BEGIN
  FOREACH tbl IN ARRAY ARRAY['agents', 'agent_versions', 'agent_executions'] LOOP
    IF to_regclass(format('run_core.%I', tbl)) IS NOT NULL THEN
      EXECUTE format('GRANT SELECT, INSERT, UPDATE ON TABLE run_core.%I TO %I', tbl, app);
    END IF;
  END LOOP;
  IF to_regclass('run_core.alembic_version') IS NOT NULL THEN
    EXECUTE format('GRANT SELECT ON TABLE run_core.alembic_version TO %I', app);
  END IF;
END
$$;

-- 6. Verify the final privilege model (aborts on any deviation) ---------------------------
DO $$
DECLARE
  db       text := current_database();
  owner    text := current_setting('bootstrap.owner_role');
  migrator text := current_setting('bootstrap.migrator_role');
  app      text := current_setting('bootstrap.app_role');
  tbl      text;
  priv     text;
BEGIN
  -- membership: app has none; migrator only the owner role; owner none
  IF EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = app) THEN
    RAISE EXCEPTION 'Role % must not be a member of any role.', app;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
              JOIN pg_roles g ON g.oid = m.roleid WHERE r.rolname = owner) THEN
    RAISE EXCEPTION 'Role % must not be a member of any role.', owner;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
              JOIN pg_roles g ON g.oid = m.roleid
             WHERE r.rolname = migrator AND g.rolname <> owner) THEN
    RAISE EXCEPTION 'Role % may only be a member of %.', migrator, owner;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
              JOIN pg_roles g ON g.oid = m.roleid
             WHERE r.rolname = migrator AND g.rolname = owner AND (m.inherit_option OR NOT m.set_option)) THEN
    RAISE EXCEPTION 'Role % must hold % with INHERIT FALSE and SET TRUE.', migrator, owner;
  END IF;
  -- runtime role: no creation rights anywhere
  IF has_database_privilege(app, db, 'CREATE') OR has_database_privilege(app, db, 'TEMPORARY') THEN
    RAISE EXCEPTION 'Runtime role % must not have CREATE or TEMPORARY on database %.', app, db;
  END IF;
  IF has_schema_privilege(app, 'run_core', 'CREATE') OR has_schema_privilege(app, 'public', 'CREATE') THEN
    RAISE EXCEPTION 'Runtime role % must not have CREATE on any schema.', app;
  END IF;
  IF has_schema_privilege(migrator, 'run_core', 'CREATE') OR has_schema_privilege(migrator, 'public', 'CREATE') THEN
    RAISE EXCEPTION 'Migration role % must not hold DDL rights directly (SET ROLE only).', migrator;
  END IF;
  -- runtime role: exact table privileges
  FOREACH tbl IN ARRAY ARRAY['agents', 'agent_versions', 'agent_executions', 'alembic_version'] LOOP
    IF to_regclass(format('run_core.%I', tbl)) IS NULL THEN
      CONTINUE;
    END IF;
    FOREACH priv IN ARRAY ARRAY['DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
      IF has_table_privilege(app, format('run_core.%I', tbl), priv) THEN
        RAISE EXCEPTION 'Runtime role % must not have % on run_core.%.', app, priv, tbl;
      END IF;
    END LOOP;
    IF tbl = 'alembic_version' AND (has_table_privilege(app, 'run_core.alembic_version', 'INSERT')
                                    OR has_table_privilege(app, 'run_core.alembic_version', 'UPDATE')) THEN
      RAISE EXCEPTION 'Runtime role % may only read run_core.alembic_version.', app;
    END IF;
  END LOOP;
  -- every LOGIN role needs a password before first use (unless prompting was disabled)
  IF current_setting('bootstrap.prompt_passwords') = 'true' AND EXISTS (
       SELECT 1 FROM pg_authid WHERE rolname IN (migrator, app) AND rolpassword IS NULL) THEN
    RAISE EXCEPTION 'A login role still has no password. Run this script again to set it.';
  END IF;
END
$$;

\echo
\echo 'Bootstrap finished and verified for database' :db_name
\echo 'Next: create the tables with Alembic (it also grants the runtime role explicit table'
\echo 'privileges), then re-run this script if you want the privilege model re-verified.'
