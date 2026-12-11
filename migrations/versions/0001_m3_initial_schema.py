"""M3 initial schema: agents, agent_versions, agent_executions in schema run_core.

Revision ID: 0001
Revises:
Create Date: 2026-12-11

The DDL is written out as reviewed SQL (not generated) so every constraint, trigger and grant is
visible in one place. ``alembic check`` verifies that the SQLAlchemy models describe the same
tables, columns, keys and indexes. The migration runs as the owner role (``SET ROLE`` in env.py).

Grants are explicit and issued here: the runtime role gets SELECT, INSERT, UPDATE on the three
business tables and SELECT only on ``alembic_version``. It never receives DELETE, TRUNCATE,
REFERENCES, TRIGGER or any DDL right. Agents and versions are never deleted (foreign keys are
RESTRICT and nothing may delete them); execution history may be pruned only by an operator
using the owner role (see docs/database/operations.md, Phase 7).

Downgrade drops all business data and is refused unless the connected database, login role and
disposable marker agree (``ensure_destructive_allowed``).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from run_agentic.infrastructure.postgres.disposable_guard import ensure_destructive_allowed
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("agents", "agent_versions", "agent_executions")


def _target() -> MigrationTarget:
    target = context.config.attributes["migration_target"]
    assert isinstance(target, MigrationTarget)  # noqa: S101
    return target


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


AGENTS = """
CREATE TABLE run_core.agents (
  agent_id            uuid         NOT NULL,
  key                 varchar(63)  COLLATE "C" NOT NULL,
  runtime_type        varchar(32)  NOT NULL,
  role                varchar(16)  NOT NULL,
  revision            integer      NOT NULL,
  last_version_number integer      NOT NULL,
  created_at          timestamptz  NOT NULL,
  updated_at          timestamptz  NOT NULL,
  archived_at         timestamptz  NULL,
  CONSTRAINT pk_agents PRIMARY KEY (agent_id),
  CONSTRAINT uq_agents_key UNIQUE (key),
  CONSTRAINT ck_agents_key_format CHECK (key ~ '^[a-z][a-z0-9-]{1,62}$'),
  CONSTRAINT ck_agents_runtime_type_format CHECK (runtime_type ~ '^[a-z][a-z0-9_-]{0,31}$'),
  CONSTRAINT ck_agents_role CHECK (role IN ('standalone', 'supervisor', 'specialist')),
  CONSTRAINT ck_agents_revision_positive CHECK (revision >= 1),
  CONSTRAINT ck_agents_last_version_number_non_negative CHECK (last_version_number >= 0)
)
"""

AGENT_VERSIONS = """
CREATE TABLE run_core.agent_versions (
  version_id            uuid          NOT NULL,
  agent_id              uuid          NOT NULL,
  number                integer       NOT NULL,
  status                varchar(16)   NOT NULL,
  display_name          varchar(100)  NOT NULL,
  description           varchar(1000) NOT NULL,
  display_name_folded   text          NOT NULL,
  description_folded    text          NOT NULL,
  config_schema_version smallint      NOT NULL,
  config                jsonb         NOT NULL,
  revision              integer       NOT NULL,
  created_at            timestamptz   NOT NULL,
  updated_at            timestamptz   NOT NULL,
  published_at          timestamptz   NULL,
  archived_at           timestamptz   NULL,
  CONSTRAINT pk_agent_versions PRIMARY KEY (version_id),
  CONSTRAINT fk_agent_versions_agent_id_agents FOREIGN KEY (agent_id)
    REFERENCES run_core.agents (agent_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT uq_agent_versions_agent_id_number UNIQUE (agent_id, number),
  CONSTRAINT uq_agent_versions_version_id_agent_id_number UNIQUE (version_id, agent_id, number),
  CONSTRAINT ck_agent_versions_number_positive CHECK (number >= 1),
  CONSTRAINT ck_agent_versions_status CHECK (status IN ('draft', 'published', 'archived')),
  CONSTRAINT ck_agent_versions_revision_positive CHECK (revision >= 1),
  CONSTRAINT ck_agent_versions_config_schema_version_positive CHECK (config_schema_version >= 1),
  CONSTRAINT ck_agent_versions_config_shape CHECK (
    jsonb_typeof(config) = 'object'
    AND config ?& ARRAY['input_schema', 'output_schema', 'runtime_config', 'execution']),
  CONSTRAINT ck_agent_versions_lifecycle_timestamps CHECK (
    (status = 'draft' AND published_at IS NULL AND archived_at IS NULL) OR
    (status = 'published' AND published_at IS NOT NULL AND archived_at IS NULL) OR
    (status = 'archived' AND archived_at IS NOT NULL))
)
"""

ONE_DRAFT = """
CREATE UNIQUE INDEX uq_agent_versions_one_draft_per_agent
  ON run_core.agent_versions (agent_id) WHERE status = 'draft'
"""

AGENT_EXECUTIONS = """
CREATE TABLE run_core.agent_executions (
  execution_id   uuid             NOT NULL,
  correlation_id varchar(64)      NOT NULL,
  agent_id       uuid             NOT NULL,
  version_id     uuid             NOT NULL,
  agent_version  integer          NOT NULL,
  runtime_type   varchar(32)      NOT NULL,
  status         varchar(16)      NOT NULL,
  started_at     timestamptz      NOT NULL,
  deadline_at    timestamptz      NOT NULL,
  completed_at   timestamptz      NULL,
  duration_ms    double precision NULL,
  input_tokens   integer          NULL,
  output_tokens  integer          NULL,
  error_code     varchar(64)      NULL,
  CONSTRAINT pk_agent_executions PRIMARY KEY (execution_id),
  CONSTRAINT fk_agent_executions_agent_id_agents FOREIGN KEY (agent_id)
    REFERENCES run_core.agents (agent_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_agent_executions_exact_version FOREIGN KEY (version_id, agent_id, agent_version)
    REFERENCES run_core.agent_versions (version_id, agent_id, number)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT ck_agent_executions_status CHECK (
    status IN ('running', 'completed', 'failed', 'timed_out', 'cancelled', 'interrupted')),
  CONSTRAINT ck_agent_executions_correlation_id_format CHECK (
    correlation_id ~ '^[A-Za-z0-9._-]{8,64}$'),
  CONSTRAINT ck_agent_executions_runtime_type_format CHECK (
    runtime_type ~ '^[a-z][a-z0-9_-]{0,31}$'),
  CONSTRAINT ck_agent_executions_agent_version_positive CHECK (agent_version >= 1),
  CONSTRAINT ck_agent_executions_error_code_format CHECK (
    error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'),
  CONSTRAINT ck_agent_executions_terminal_state CHECK (
    (status = 'running' AND completed_at IS NULL AND error_code IS NULL AND duration_ms IS NULL) OR
    (status = 'completed' AND completed_at IS NOT NULL AND error_code IS NULL) OR
    (status IN ('failed', 'timed_out', 'cancelled', 'interrupted')
       AND completed_at IS NOT NULL AND error_code IS NOT NULL)),
  CONSTRAINT ck_agent_executions_tokens_only_when_completed CHECK (
    (input_tokens IS NULL) = (output_tokens IS NULL)
    AND (input_tokens IS NULL OR status = 'completed')),
  CONSTRAINT ck_agent_executions_non_negative CHECK (
    coalesce(duration_ms, 0) >= 0 AND coalesce(input_tokens, 0) >= 0
    AND coalesce(output_tokens, 0) >= 0),
  CONSTRAINT ck_agent_executions_deadline_after_start CHECK (deadline_at >= started_at)
)
"""

EXECUTION_INDEXES = (
    """CREATE INDEX ix_agent_executions_started_at_execution_id
         ON run_core.agent_executions (started_at DESC, execution_id DESC)""",
    """CREATE INDEX ix_agent_executions_agent_id_agent_version_started_at
         ON run_core.agent_executions
         (agent_id, agent_version, started_at DESC, execution_id DESC)""",
    """CREATE INDEX ix_agent_executions_running_deadline
         ON run_core.agent_executions (deadline_at) WHERE status = 'running'""",
)

AGENT_INDEXES = (
    "CREATE INDEX ix_agents_created_at_agent_id ON run_core.agents (created_at, agent_id)",
    "CREATE INDEX ix_agents_updated_at_agent_id ON run_core.agents (updated_at, agent_id)",
)

# Defence in depth (decision D8). The repository enforces the same rules; these triggers make the
# database refuse a buggy or manual write too. Errors carry fixed messages (SQLSTATE P0001).
GUARD_AGENTS = """
CREATE FUNCTION run_core.guard_agents_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.agent_id IS DISTINCT FROM OLD.agent_id
     OR NEW.key IS DISTINCT FROM OLD.key
     OR NEW.runtime_type IS DISTINCT FROM OLD.runtime_type
     OR NEW.role IS DISTINCT FROM OLD.role
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'agents: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.archived_at IS NOT NULL AND NEW.archived_at IS DISTINCT FROM OLD.archived_at THEN
    RAISE EXCEPTION 'agents: an archived agent cannot be changed back' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.revision < OLD.revision OR NEW.last_version_number < OLD.last_version_number THEN
    RAISE EXCEPTION 'agents: revision counters never decrease' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

GUARD_VERSIONS = """
CREATE FUNCTION run_core.guard_agent_versions_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.version_id IS DISTINCT FROM OLD.version_id
     OR NEW.agent_id IS DISTINCT FROM OLD.agent_id
     OR NEW.number IS DISTINCT FROM OLD.number
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'agent_versions: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.status = 'archived' THEN
    RAISE EXCEPTION 'agent_versions: an archived version is immutable' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status
     AND NOT (OLD.status = 'draft' AND NEW.status IN ('published', 'archived'))
     AND NOT (OLD.status = 'published' AND NEW.status = 'archived') THEN
    RAISE EXCEPTION 'agent_versions: invalid lifecycle transition' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.status <> 'draft'
     AND (NEW.display_name IS DISTINCT FROM OLD.display_name
          OR NEW.description IS DISTINCT FROM OLD.description
          OR NEW.display_name_folded IS DISTINCT FROM OLD.display_name_folded
          OR NEW.description_folded IS DISTINCT FROM OLD.description_folded
          OR NEW.config_schema_version IS DISTINCT FROM OLD.config_schema_version
          OR NEW.config IS DISTINCT FROM OLD.config) THEN
    RAISE EXCEPTION 'agent_versions: a published version is immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.published_at IS NOT NULL AND NEW.published_at IS DISTINCT FROM OLD.published_at THEN
    RAISE EXCEPTION 'agent_versions: published_at cannot change' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.revision < OLD.revision THEN
    RAISE EXCEPTION 'agent_versions: revision never decreases' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

GUARD_EXECUTIONS = """
CREATE FUNCTION run_core.guard_agent_executions_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.execution_id IS DISTINCT FROM OLD.execution_id
     OR NEW.correlation_id IS DISTINCT FROM OLD.correlation_id
     OR NEW.agent_id IS DISTINCT FROM OLD.agent_id
     OR NEW.version_id IS DISTINCT FROM OLD.version_id
     OR NEW.agent_version IS DISTINCT FROM OLD.agent_version
     OR NEW.runtime_type IS DISTINCT FROM OLD.runtime_type
     OR NEW.started_at IS DISTINCT FROM OLD.started_at
     OR NEW.deadline_at IS DISTINCT FROM OLD.deadline_at THEN
    RAISE EXCEPTION 'agent_executions: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.status <> 'running' THEN
    RAISE EXCEPTION 'agent_executions: a finished execution is immutable' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

TRIGGERS = (
    ("guard_agents_update", "agents", "guard_agents_update"),
    ("guard_agent_versions_update", "agent_versions", "guard_agent_versions_update"),
    ("guard_agent_executions_update", "agent_executions", "guard_agent_executions_update"),
)


def upgrade() -> None:
    app = _ident(_target().app_role)

    for statement in (AGENTS, *AGENT_INDEXES, AGENT_VERSIONS, ONE_DRAFT, AGENT_EXECUTIONS):
        op.execute(sa.text(statement))
    for statement in EXECUTION_INDEXES:
        op.execute(sa.text(statement))

    for function in (GUARD_AGENTS, GUARD_VERSIONS, GUARD_EXECUTIONS):
        op.execute(sa.text(function))
    for name, table, function in TRIGGERS:
        op.execute(
            sa.text(
                f"CREATE TRIGGER {name} BEFORE UPDATE ON run_core.{table} "
                f"FOR EACH ROW EXECUTE FUNCTION run_core.{function}()"
            )
        )
        op.execute(sa.text(f"REVOKE ALL ON FUNCTION run_core.{function}() FROM PUBLIC"))

    # Explicit privileges for the runtime role. No DELETE, TRUNCATE, REFERENCES or TRIGGER.
    for table in TABLES:
        op.execute(sa.text(f"GRANT SELECT, INSERT, UPDATE ON TABLE run_core.{table} TO {app}"))
    op.execute(sa.text(f"GRANT SELECT ON TABLE run_core.alembic_version TO {app}"))


def downgrade() -> None:
    if context.is_offline_mode():
        msg = "Refusing: a destructive downgrade cannot be rendered offline."
        raise RuntimeError(msg)
    ensure_destructive_allowed(op.get_bind(), _target())
    app = _ident(_target().app_role)

    op.execute(sa.text(f"REVOKE SELECT ON TABLE run_core.alembic_version FROM {app}"))  # noqa: S608
    for table in reversed(TABLES):
        op.execute(sa.text(f"DROP TABLE run_core.{table}"))  # drops its indexes and triggers
    for _name, _table, function in TRIGGERS:
        op.execute(sa.text(f"DROP FUNCTION run_core.{function}()"))
