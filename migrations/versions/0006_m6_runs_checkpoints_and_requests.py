"""M6 Phase 6: workflow runs, checkpoints, request keys and budget reservations.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-17

Five new tables and one additive column. No existing row changes, so the history written under
revisions 0004 and 0005 stays readable (a supervisor execution from before the upgrade simply has
no run).

* ``agent_delegations.compensates_execution_id`` (nullable) and the generated
  ``compensates_parent``: a resumed run undoes a step that an earlier owner of the same run
  completed, so a compensation may name a forward delegation under another parent execution. The
  foreign key ``fk_agent_delegations_compensates`` is replaced by one on
  ``(compensates_parent, compensates)``; for every existing row ``compensates_parent`` is the
  row's own parent, so existing links still validate and nothing is rewritten.

* ``workflow_runs``: one row per resumable ``workflow`` run: its state, current owner execution,
  fencing number (incremented by every resume claim), fixed expiry, the limits it was created with
  and the delegations earlier owners made. ``run_id`` is the first root execution's ID.
* ``workflow_run_executions``: which root executions (the original and each resume) belong to the
  run, with the fencing number each was claimed under. The existing ``agent_executions`` and
  ``agent_delegations`` tables are not changed.
* ``workflow_checkpoints``: the run input (key ``$input``) and the output of each step that
  succeeded. The only table that holds payloads. Clearing sets ``payload`` to NULL (never DELETE).
* ``execution_requests``: scoped request keys (agent and key) as SHA-256 hashes of the key and of
  the request fingerprint; never the key, never the input.
* ``run_budget_reservations``: the worst-case cost an attempt holds in a run's budget, by
  ``(execution_id, attempt_number)``.

Triggers keep the stored facts from being rewritten (identity columns, a terminal run state, a
cleared checkpoint). Grants: the runtime role gets SELECT, INSERT, UPDATE on each table and nothing
else (no DELETE, TRUNCATE or DDL).

Downgrade is destructive (runs, checkpoints, request keys and reservations are lost) and is
refused unless the connected database, login role and disposable marker agree
(``ensure_destructive_allowed``).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from run_agentic.infrastructure.postgres.disposable_guard import ensure_destructive_allowed
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    """
CREATE TABLE run_core.workflow_runs (
  run_id              uuid         NOT NULL,
  agent_id            uuid         NOT NULL,
  version_id          uuid         NOT NULL,
  state               varchar(10)  NOT NULL,
  owner_execution_id  uuid         NOT NULL,
  resumed_from        uuid         NULL,
  fencing             integer      NOT NULL,
  ordinal             integer      NOT NULL,
  created_at          timestamptz  NOT NULL,
  updated_at          timestamptz  NOT NULL,
  expires_at          timestamptz  NOT NULL,
  max_depth           smallint     NOT NULL,
  max_delegations     smallint     NOT NULL,
  max_parallel        smallint     NOT NULL,
  budget_micros       bigint       NULL,
  delegations_used    integer      NOT NULL,
  CONSTRAINT pk_workflow_runs PRIMARY KEY (run_id),
  CONSTRAINT fk_workflow_runs_run_id_agent_executions
    FOREIGN KEY (run_id) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_workflow_runs_agent_id_agents
    FOREIGN KEY (agent_id) REFERENCES run_core.agents (agent_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_workflow_runs_version_id_agent_versions
    FOREIGN KEY (version_id) REFERENCES run_core.agent_versions (version_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_workflow_runs_owner_execution_id_agent_executions
    FOREIGN KEY (owner_execution_id) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_workflow_runs_resumed_from_agent_executions
    FOREIGN KEY (resumed_from) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT ck_workflow_runs_state
    CHECK (state IN ('running', 'suspended', 'blocked', 'completed', 'failed', 'expired')),
  CONSTRAINT ck_workflow_runs_fencing_positive CHECK (fencing >= 1),
  CONSTRAINT ck_workflow_runs_ordinal_matches_fencing CHECK (ordinal = fencing),
  CONSTRAINT ck_workflow_runs_resume_shape CHECK ((ordinal = 1) = (resumed_from IS NULL)),
  CONSTRAINT ck_workflow_runs_expiry_after_creation CHECK (expires_at > created_at),
  CONSTRAINT ck_workflow_runs_limits_positive
    CHECK (max_depth >= 1 AND max_delegations >= 1 AND max_parallel >= 1),
  CONSTRAINT ck_workflow_runs_budget_non_negative
    CHECK (budget_micros IS NULL OR budget_micros >= 0),
  CONSTRAINT ck_workflow_runs_delegations_used_non_negative CHECK (delegations_used >= 0)
)
""",
    """
CREATE TABLE run_core.workflow_run_executions (
  execution_id  uuid     NOT NULL,
  run_id        uuid     NOT NULL,
  ordinal       integer  NOT NULL,
  fencing       integer  NOT NULL,
  CONSTRAINT pk_workflow_run_executions PRIMARY KEY (execution_id),
  CONSTRAINT uq_workflow_run_executions_run_id_ordinal UNIQUE (run_id, ordinal),
  CONSTRAINT fk_workflow_run_executions_execution_id_agent_executions
    FOREIGN KEY (execution_id) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_workflow_run_executions_run_id_workflow_runs
    FOREIGN KEY (run_id) REFERENCES run_core.workflow_runs (run_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT ck_workflow_run_executions_ordinal_matches_fencing
    CHECK (ordinal = fencing AND ordinal >= 1)
)
""",
    """
CREATE TABLE run_core.workflow_checkpoints (
  run_id      uuid         NOT NULL,
  step_id     varchar(32)  NOT NULL,
  payload     jsonb        NULL,
  size_bytes  integer      NOT NULL,
  created_at  timestamptz  NOT NULL,
  cleared_at  timestamptz  NULL,
  CONSTRAINT pk_workflow_checkpoints PRIMARY KEY (run_id, step_id),
  CONSTRAINT fk_workflow_checkpoints_run_id_workflow_runs
    FOREIGN KEY (run_id) REFERENCES run_core.workflow_runs (run_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT ck_workflow_checkpoints_step_id_format
    CHECK (step_id = '$input' OR step_id ~ '^[a-z][a-z0-9_-]{0,31}$'),
  CONSTRAINT ck_workflow_checkpoints_size_non_negative CHECK (size_bytes >= 0),
  CONSTRAINT ck_workflow_checkpoints_cleared_matches_payload
    CHECK ((payload IS NULL) = (cleared_at IS NOT NULL))
)
""",
    """
CREATE TABLE run_core.execution_requests (
  agent_id      uuid         NOT NULL,
  key_hash      varchar(64)  NOT NULL,
  fingerprint   varchar(64)  NOT NULL,
  execution_id  uuid         NOT NULL,
  created_at    timestamptz  NOT NULL,
  expires_at    timestamptz  NOT NULL,
  CONSTRAINT pk_execution_requests PRIMARY KEY (agent_id, key_hash),
  CONSTRAINT fk_execution_requests_agent_id_agents
    FOREIGN KEY (agent_id) REFERENCES run_core.agents (agent_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_execution_requests_execution_id_agent_executions
    FOREIGN KEY (execution_id) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT ck_execution_requests_hashes_are_sha256
    CHECK (key_hash ~ '^[0-9a-f]{64}$' AND fingerprint ~ '^[0-9a-f]{64}$'),
  CONSTRAINT ck_execution_requests_expiry_after_creation CHECK (expires_at > created_at)
)
""",
    """
CREATE TABLE run_core.run_budget_reservations (
  execution_id    uuid         NOT NULL,
  attempt_number  smallint     NOT NULL,
  run_id          uuid         NOT NULL,
  micros          bigint       NOT NULL,
  created_at      timestamptz  NOT NULL,
  updated_at      timestamptz  NOT NULL,
  CONSTRAINT pk_run_budget_reservations PRIMARY KEY (execution_id, attempt_number),
  CONSTRAINT fk_run_budget_reservations_execution_id_agent_executions
    FOREIGN KEY (execution_id) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_run_budget_reservations_run_id_workflow_runs
    FOREIGN KEY (run_id) REFERENCES run_core.workflow_runs (run_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT ck_run_budget_reservations_attempt_positive CHECK (attempt_number >= 1),
  CONSTRAINT ck_run_budget_reservations_micros_non_negative CHECK (micros >= 0)
)
""",
)

INDEXES = (
    "CREATE INDEX ix_workflow_runs_state ON run_core.workflow_runs (state, expires_at)",
    "CREATE INDEX ix_workflow_runs_owner_execution_id "
    "ON run_core.workflow_runs (owner_execution_id)",
    "CREATE INDEX ix_workflow_run_executions_run_id ON run_core.workflow_run_executions (run_id)",
    "CREATE INDEX ix_execution_requests_execution_id ON run_core.execution_requests (execution_id)",
    "CREATE INDEX ix_run_budget_reservations_run_id ON run_core.run_budget_reservations (run_id)",
)

GUARDS = (
    """
CREATE FUNCTION run_core.guard_workflow_runs_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.run_id IS DISTINCT FROM OLD.run_id
     OR NEW.agent_id IS DISTINCT FROM OLD.agent_id
     OR NEW.version_id IS DISTINCT FROM OLD.version_id
     OR NEW.created_at IS DISTINCT FROM OLD.created_at
     OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
     OR NEW.max_depth IS DISTINCT FROM OLD.max_depth
     OR NEW.max_delegations IS DISTINCT FROM OLD.max_delegations
     OR NEW.max_parallel IS DISTINCT FROM OLD.max_parallel
     OR NEW.budget_micros IS DISTINCT FROM OLD.budget_micros THEN
    RAISE EXCEPTION 'workflow_runs: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.state IN ('completed', 'failed', 'blocked', 'expired') THEN
    RAISE EXCEPTION 'workflow_runs: a closed run is immutable' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.fencing < OLD.fencing OR NEW.ordinal < OLD.ordinal THEN
    RAISE EXCEPTION 'workflow_runs: the fencing number never decreases' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
""",
    """
CREATE FUNCTION run_core.guard_workflow_checkpoints_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.run_id IS DISTINCT FROM OLD.run_id
     OR NEW.step_id IS DISTINCT FROM OLD.step_id
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'workflow_checkpoints: identity columns are immutable'
      USING ERRCODE = 'P0001';
  END IF;
  IF OLD.payload IS NULL THEN
    RAISE EXCEPTION 'workflow_checkpoints: a cleared checkpoint stays cleared'
      USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
""",
)

TRIGGERS = (
    "CREATE TRIGGER guard_workflow_runs_update BEFORE UPDATE ON run_core.workflow_runs "
    "FOR EACH ROW EXECUTE FUNCTION run_core.guard_workflow_runs_update()",
    "CREATE TRIGGER guard_workflow_checkpoints_update BEFORE UPDATE ON "
    "run_core.workflow_checkpoints FOR EACH ROW "
    "EXECUTE FUNCTION run_core.guard_workflow_checkpoints_update()",
)

NAMES = (
    "workflow_runs",
    "workflow_run_executions",
    "workflow_checkpoints",
    "execution_requests",
    "run_budget_reservations",
)


def _target() -> MigrationTarget:
    target = context.config.attributes["migration_target"]
    assert isinstance(target, MigrationTarget)  # noqa: S101
    return target


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


DELEGATION_COLUMNS = (
    "ALTER TABLE run_core.agent_delegations "
    "ADD COLUMN compensates_execution_id uuid NULL, "
    "ADD COLUMN compensates_parent uuid GENERATED ALWAYS AS "
    "(COALESCE(compensates_execution_id, parent_execution_id)) STORED",
    "ALTER TABLE run_core.agent_delegations "
    "DROP CONSTRAINT fk_agent_delegations_compensates, "
    "DROP CONSTRAINT ck_agent_delegations_compensation_order",
    "ALTER TABLE run_core.agent_delegations "
    "ADD CONSTRAINT ck_agent_delegations_compensation_order "
    "CHECK (compensates IS NULL OR compensates_execution_id IS NOT NULL "
    "OR compensates < sequence), "
    "ADD CONSTRAINT ck_agent_delegations_compensation_parent "
    "CHECK (compensates_execution_id IS NULL OR "
    "(mode = 'compensation' AND compensates_execution_id <> parent_execution_id)), "
    "ADD CONSTRAINT fk_agent_delegations_compensates "
    "FOREIGN KEY (compensates_parent, compensates) "
    "REFERENCES run_core.agent_delegations (parent_execution_id, sequence) "
    "ON DELETE RESTRICT ON UPDATE RESTRICT",
)
DELEGATION_COLUMNS_DOWN = (
    "ALTER TABLE run_core.agent_delegations "
    "DROP CONSTRAINT fk_agent_delegations_compensates, "
    "DROP CONSTRAINT ck_agent_delegations_compensation_parent, "
    "DROP CONSTRAINT ck_agent_delegations_compensation_order",
    # A compensation under another parent cannot be represented by revision 0005. This is the one
    # place a downgrade removes delegation records (the child executions stay).
    "DELETE FROM run_core.agent_delegations WHERE compensates_execution_id IS NOT NULL",
    "ALTER TABLE run_core.agent_delegations "
    "ADD CONSTRAINT ck_agent_delegations_compensation_order "
    "CHECK (compensates IS NULL OR compensates < sequence), "
    "ADD CONSTRAINT fk_agent_delegations_compensates "
    "FOREIGN KEY (parent_execution_id, compensates) "
    "REFERENCES run_core.agent_delegations (parent_execution_id, sequence) "
    "ON DELETE RESTRICT ON UPDATE RESTRICT",
)

_GUARD = """
CREATE OR REPLACE FUNCTION run_core.guard_agent_delegations_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.parent_execution_id IS DISTINCT FROM OLD.parent_execution_id
     OR NEW.sequence IS DISTINCT FROM OLD.sequence
     OR NEW.depth IS DISTINCT FROM OLD.depth
     OR NEW.step IS DISTINCT FROM OLD.step
     OR NEW.agent_key IS DISTINCT FROM OLD.agent_key
     OR NEW.agent_version IS DISTINCT FROM OLD.agent_version
     OR NEW.version_id IS DISTINCT FROM OLD.version_id
     OR NEW.child_execution_id IS DISTINCT FROM OLD.child_execution_id
     OR NEW.created_at IS DISTINCT FROM OLD.created_at
     OR NEW.attempt IS DISTINCT FROM OLD.attempt
     OR NEW.retry_of IS DISTINCT FROM OLD.retry_of
     OR NEW.mode IS DISTINCT FROM OLD.mode
     OR NEW.compensates IS DISTINCT FROM OLD.compensates@EXTRA@ THEN
    RAISE EXCEPTION 'agent_delegations: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.state = 'resolved' THEN
    RAISE EXCEPTION 'agent_delegations: a resolved delegation is immutable'
      USING ERRCODE = 'P0001';
  END IF;
  IF NEW.state = 'created'
     OR (OLD.state = 'started' AND NEW.state <> 'resolved')
     OR (OLD.started_at IS NOT NULL AND NEW.started_at IS DISTINCT FROM OLD.started_at) THEN
    RAISE EXCEPTION 'agent_delegations: transitions only move forward' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""
GUARD_0006 = _GUARD.replace(
    "@EXTRA@",
    "\n     OR NEW.compensates_execution_id IS DISTINCT FROM OLD.compensates_execution_id",
)
GUARD_0005 = _GUARD.replace("@EXTRA@", "")


def upgrade() -> None:
    app = _ident(_target().app_role)
    for statement in (*DELEGATION_COLUMNS, GUARD_0006, *TABLES, *INDEXES, *GUARDS, *TRIGGERS):
        op.execute(sa.text(statement))
    for function in ("guard_workflow_runs_update", "guard_workflow_checkpoints_update"):
        op.execute(sa.text(f"REVOKE ALL ON FUNCTION run_core.{function}() FROM PUBLIC"))
    for name in NAMES:
        op.execute(sa.text(f"GRANT SELECT, INSERT, UPDATE ON TABLE run_core.{name} TO {app}"))


def downgrade() -> None:
    if context.is_offline_mode():
        msg = "Refusing: a destructive downgrade cannot be rendered offline."
        raise RuntimeError(msg)
    ensure_destructive_allowed(op.get_bind(), _target())

    for name in reversed(NAMES):  # children before parents; drops their indexes and triggers
        op.execute(sa.text(f"DROP TABLE run_core.{name}"))
    op.execute(sa.text(GUARD_0005))  # the identity list of revision 0005
    for statement in DELEGATION_COLUMNS_DOWN:
        op.execute(sa.text(statement))
    op.execute(
        sa.text(
            "ALTER TABLE run_core.agent_delegations "
            "DROP COLUMN compensates_parent, DROP COLUMN compensates_execution_id"
        )
    )
    op.execute(sa.text("DROP FUNCTION run_core.guard_workflow_checkpoints_update()"))
    op.execute(sa.text("DROP FUNCTION run_core.guard_workflow_runs_update()"))
