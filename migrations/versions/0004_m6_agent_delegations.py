"""M6 delegation records of supervisor runs (specification 006, sections 6 and 14).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-15

Additive only: one new table in ``run_core``. Nothing in revisions 0001 to 0003 is altered, so every
existing agent, version, execution, attempt and tool call is unchanged and nothing is backfilled.
``agent_executions`` gains no column: a child is an ordinary execution row, and its parent is
found **only** through ``agent_delegations.child_execution_id``. A correlation ID is inherited by
every child, so it can never establish parenthood.

``agent_delegations``: one row per delegation of a supervisor execution (the parent), keyed
``(parent_execution_id, sequence)``. Metadata only; no column can hold an input or an output.

* ``created``: the child's RUNNING execution row and this row are inserted in **one**
  transaction (the child, the link, or neither).
* ``started``: the handler-start mark, committed before the delegate's runtime is invoked.
* ``resolved``: written by the transaction that ends the child (or by reconciliation), once.

A delegation refused before dispatch has **no child**: it is inserted already ``resolved`` with
outcome ``not_dispatched`` and its reason. ``child_execution_id`` is unique, so a child belongs to
exactly one delegation; ``(parent_execution_id, sequence)`` is unique, so a sequence is allocated
once. A trigger allows only forward transitions and never changes an identity column.

Not in this revision (they arrive with the feature that uses them): ``run_id``, the retry link and
budget reservations (checkpoints and resume, revision 0005; delegation retries, Phase 5).

Grants: the runtime role gets SELECT, INSERT, UPDATE on the table. No DELETE, TRUNCATE,
REFERENCES, TRIGGER or DDL right.

Downgrade drops the table (destructive: every delegation record is lost; child executions stay
but lose their parent link) and is refused unless the connected database, login role and
disposable marker agree (``ensure_destructive_allowed``).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from run_agentic.infrastructure.postgres.disposable_guard import ensure_destructive_allowed
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DELEGATIONS = """
CREATE TABLE run_core.agent_delegations (
  parent_execution_id uuid         NOT NULL,
  sequence            integer      NOT NULL,
  depth               smallint     NOT NULL,
  step                varchar(32)  NULL,
  agent_key           varchar(63)  COLLATE "C" NOT NULL,
  agent_version       integer      NULL,
  version_id          uuid         NULL,
  child_execution_id  uuid         NULL,
  state               varchar(10)  NOT NULL,
  outcome             varchar(20)  NULL,
  error_code          varchar(64)  NULL,
  created_at          timestamptz  NOT NULL,
  started_at          timestamptz  NULL,
  completed_at        timestamptz  NULL,
  CONSTRAINT pk_agent_delegations PRIMARY KEY (parent_execution_id, sequence),
  CONSTRAINT uq_agent_delegations_child_execution_id UNIQUE (child_execution_id),
  CONSTRAINT fk_agent_delegations_parent_execution_id_agent_executions
    FOREIGN KEY (parent_execution_id) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_agent_delegations_child_execution_id_agent_executions
    FOREIGN KEY (child_execution_id) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_agent_delegations_version_id_agent_versions
    FOREIGN KEY (version_id) REFERENCES run_core.agent_versions (version_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT ck_agent_delegations_sequence_positive CHECK (sequence >= 1),
  CONSTRAINT ck_agent_delegations_depth_positive CHECK (depth >= 1),
  CONSTRAINT ck_agent_delegations_step_format
    CHECK (step IS NULL OR step ~ '^[a-z][a-z0-9_-]{0,31}$'),
  CONSTRAINT ck_agent_delegations_agent_key_format
    CHECK (agent_key ~ '^[a-z][a-z0-9-]{1,62}$'),
  CONSTRAINT ck_agent_delegations_agent_version_positive
    CHECK (agent_version IS NULL OR agent_version >= 1),
  CONSTRAINT ck_agent_delegations_child_is_not_parent
    CHECK (child_execution_id IS NULL OR child_execution_id <> parent_execution_id),
  CONSTRAINT ck_agent_delegations_state CHECK (state IN ('created', 'started', 'resolved')),
  CONSTRAINT ck_agent_delegations_outcome
    CHECK (outcome IS NULL OR outcome IN ('succeeded', 'failed', 'timed_out', 'cancelled',
                                          'not_dispatched', 'outcome_unknown')),
  CONSTRAINT ck_agent_delegations_state_matches_outcome
    CHECK ((state = 'resolved') = (outcome IS NOT NULL)
           AND (state = 'resolved') = (completed_at IS NOT NULL)),
  CONSTRAINT ck_agent_delegations_start_mark
    CHECK ((state <> 'created' OR started_at IS NULL)
           AND (state <> 'started' OR started_at IS NOT NULL)),
  -- a child is dispatched to an exact, stored version
  CONSTRAINT ck_agent_delegations_child_names_version
    CHECK ((child_execution_id IS NULL) = (version_id IS NULL)
           AND (child_execution_id IS NULL OR agent_version IS NOT NULL)),
  -- a delegation without a child was refused: it is resolved at once and never started
  CONSTRAINT ck_agent_delegations_refusal_shape
    CHECK (child_execution_id IS NOT NULL
           OR (state = 'resolved' AND outcome = 'not_dispatched' AND started_at IS NULL
               AND error_code IS NOT NULL)),
  CONSTRAINT ck_agent_delegations_error_code_matches_outcome
    CHECK ((outcome IS NULL OR outcome = 'succeeded') = (error_code IS NULL)),
  CONSTRAINT ck_agent_delegations_error_code_format
    CHECK (error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{0,63}$')
)
"""

INDEXES = (
    # reconciliation looks only at delegations that are not resolved yet
    "CREATE INDEX ix_agent_delegations_open ON run_core.agent_delegations (child_execution_id) "
    "WHERE state <> 'resolved'",
)

# Defence in depth, as for tool calls: the repositories enforce the same rules.
GUARD = """
CREATE FUNCTION run_core.guard_agent_delegations_update() RETURNS trigger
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
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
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


def _target() -> MigrationTarget:
    target = context.config.attributes["migration_target"]
    assert isinstance(target, MigrationTarget)  # noqa: S101
    return target


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def upgrade() -> None:
    app = _ident(_target().app_role)

    op.execute(sa.text(DELEGATIONS))
    for statement in INDEXES:
        op.execute(sa.text(statement))
    op.execute(sa.text(GUARD))
    op.execute(
        sa.text(
            "CREATE TRIGGER guard_agent_delegations_update BEFORE UPDATE ON "
            "run_core.agent_delegations FOR EACH ROW "
            "EXECUTE FUNCTION run_core.guard_agent_delegations_update()"
        )
    )
    op.execute(
        sa.text("REVOKE ALL ON FUNCTION run_core.guard_agent_delegations_update() FROM PUBLIC")
    )
    op.execute(
        sa.text(f"GRANT SELECT, INSERT, UPDATE ON TABLE run_core.agent_delegations TO {app}")
    )


def downgrade() -> None:
    if context.is_offline_mode():
        msg = "Refusing: a destructive downgrade cannot be rendered offline."
        raise RuntimeError(msg)
    ensure_destructive_allowed(op.get_bind(), _target())

    op.execute(sa.text("DROP TABLE run_core.agent_delegations"))  # drops its indexes and trigger
    op.execute(sa.text("DROP FUNCTION run_core.guard_agent_delegations_update()"))
