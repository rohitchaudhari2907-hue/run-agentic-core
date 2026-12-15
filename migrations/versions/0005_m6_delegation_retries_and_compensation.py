"""M6 Phase 5: retry and compensation links on delegation records (specification 006, section 14).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-16

Additive only: four columns on ``run_core.agent_delegations``. Every existing row keeps its
values and reads as an original forward delegation (``attempt`` 1, ``mode`` forward, no links), so
the history written under revision 0004 stays readable. Nothing is backfilled and no other table
changes.

* ``attempt`` (1 to 3) and ``retry_of``: a retry is a delegation record of its own, linked to the
  attempt it follows within the same parent. The previous attempt keeps its own outcome; a retry
  exists only where RUN had positive evidence that the previous attempt never started its handler.
* ``mode`` (``forward`` or ``compensation``) and ``compensates``: a compensation is a delegation
  record of its own, linked to the forward delegation it undoes. It is never a retry.

Both links are composite foreign keys to the primary key ``(parent_execution_id, sequence)``, so a
link can only name another delegation of the same parent, and a link always points backwards.

Sequencing note. The records planned for the later phases arrive with the code that writes them:
``run_id`` and ``run_budget_reservations`` belong to checkpoint and resume (revision 0006,
Phase 6), together with the checkpoint and request-idempotency tables.

The update trigger is replaced so that the new columns are identity columns too (immutable).

Downgrade is destructive (retry and compensation links are lost; the delegation rows stay and then
read as originals) and is refused unless the connected database, login role and disposable marker
agree (``ensure_destructive_allowed``).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from run_agentic.infrastructure.postgres.disposable_guard import ensure_destructive_allowed
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    "ALTER TABLE run_core.agent_delegations "
    "ADD COLUMN attempt smallint NOT NULL DEFAULT 1, "
    "ADD COLUMN retry_of integer NULL, "
    "ADD COLUMN mode varchar(12) NOT NULL DEFAULT 'forward', "
    "ADD COLUMN compensates integer NULL",
    # the defaults only filled the existing rows: every new row states its own values
    "ALTER TABLE run_core.agent_delegations "
    "ALTER COLUMN attempt DROP DEFAULT, ALTER COLUMN mode DROP DEFAULT",
)

CONSTRAINTS = (
    "ALTER TABLE run_core.agent_delegations "
    "ADD CONSTRAINT ck_agent_delegations_attempt_range CHECK (attempt BETWEEN 1 AND 3), "
    "ADD CONSTRAINT ck_agent_delegations_retry_shape CHECK ((attempt = 1) = (retry_of IS NULL)), "
    "ADD CONSTRAINT ck_agent_delegations_retry_order "
    "CHECK (retry_of IS NULL OR retry_of < sequence), "
    "ADD CONSTRAINT ck_agent_delegations_mode CHECK (mode IN ('forward', 'compensation')), "
    "ADD CONSTRAINT ck_agent_delegations_compensation_shape "
    "CHECK ((mode = 'compensation') = (compensates IS NOT NULL)), "
    "ADD CONSTRAINT ck_agent_delegations_compensation_order "
    "CHECK (compensates IS NULL OR compensates < sequence), "
    "ADD CONSTRAINT ck_agent_delegations_compensation_not_retried "
    "CHECK (mode <> 'compensation' OR attempt = 1), "
    "ADD CONSTRAINT fk_agent_delegations_retry_of "
    "FOREIGN KEY (parent_execution_id, retry_of) "
    "REFERENCES run_core.agent_delegations (parent_execution_id, sequence) "
    "ON DELETE RESTRICT ON UPDATE RESTRICT, "
    "ADD CONSTRAINT fk_agent_delegations_compensates "
    "FOREIGN KEY (parent_execution_id, compensates) "
    "REFERENCES run_core.agent_delegations (parent_execution_id, sequence) "
    "ON DELETE RESTRICT ON UPDATE RESTRICT",
)

_IDENTITY_0004 = """
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN"""
_IDENTITY_0005 = """
     OR NEW.created_at IS DISTINCT FROM OLD.created_at
     OR NEW.attempt IS DISTINCT FROM OLD.attempt
     OR NEW.retry_of IS DISTINCT FROM OLD.retry_of
     OR NEW.mode IS DISTINCT FROM OLD.mode
     OR NEW.compensates IS DISTINCT FROM OLD.compensates THEN"""

GUARD = """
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
     OR NEW.created_at IS DISTINCT FROM OLD.created_at@IDENTITY@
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
GUARD_0005 = GUARD.replace(
    "     OR NEW.created_at IS DISTINCT FROM OLD.created_at@IDENTITY@", _IDENTITY_0005.lstrip("\n")
)
GUARD_0004 = GUARD.replace(
    "     OR NEW.created_at IS DISTINCT FROM OLD.created_at@IDENTITY@",
    _IDENTITY_0004.lstrip("\n"),
)


def _target() -> MigrationTarget:
    target = context.config.attributes["migration_target"]
    assert isinstance(target, MigrationTarget)  # noqa: S101
    return target


def upgrade() -> None:
    for statement in (*COLUMNS, *CONSTRAINTS, GUARD_0005):
        op.execute(sa.text(statement))
    # CREATE OR REPLACE keeps the trigger and the REVOKE of revision 0004.


def downgrade() -> None:
    if context.is_offline_mode():
        msg = "Refusing: a destructive downgrade cannot be rendered offline."
        raise RuntimeError(msg)
    ensure_destructive_allowed(op.get_bind(), _target())

    op.execute(
        sa.text(
            "ALTER TABLE run_core.agent_delegations "
            "DROP CONSTRAINT fk_agent_delegations_compensates, "
            "DROP CONSTRAINT fk_agent_delegations_retry_of, "
            "DROP CONSTRAINT ck_agent_delegations_compensation_not_retried, "
            "DROP CONSTRAINT ck_agent_delegations_compensation_order, "
            "DROP CONSTRAINT ck_agent_delegations_compensation_shape, "
            "DROP CONSTRAINT ck_agent_delegations_mode, "
            "DROP CONSTRAINT ck_agent_delegations_retry_order, "
            "DROP CONSTRAINT ck_agent_delegations_retry_shape, "
            "DROP CONSTRAINT ck_agent_delegations_attempt_range"
        )
    )
    op.execute(sa.text(GUARD_0004))
    op.execute(
        sa.text(
            "ALTER TABLE run_core.agent_delegations "
            "DROP COLUMN compensates, DROP COLUMN mode, DROP COLUMN retry_of, DROP COLUMN attempt"
        )
    )
