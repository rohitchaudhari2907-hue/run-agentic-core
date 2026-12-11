"""M4 LLM gateway history: model identity, usage totals and durable attempts.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-11

What changes (specification 004, ADR-0017):

* ``agent_executions`` gains eight **nullable** columns: ``provider``, ``model``,
  ``response_model``, ``attempt_count``, ``fallback_used``, ``usage_status``,
  ``estimated_cost_micros`` and ``price_table_id``. Every revision-0001 row (mock, Python, any
  status) stays valid and unchanged; its new columns are NULL, which the API reports as "not an LLM
  execution". Nothing is backfilled or invented.
* The CHECK ``tokens_only_when_completed`` is replaced by ``tokens_not_while_running``. It only
  *widens* the rule (a refused or failed call can have consumed tokens), so every existing row
  still satisfies it. NULL tokens still mean "unknown", zero still means "measured zero".
* New table ``agent_execution_attempts``: one row per provider call, keyed by
  ``(execution_id, attempt_number)``. A row is inserted **before** the provider is called, with
  outcome ``in_flight`` (its own short transaction), and resolved exactly once. A trigger refuses
  any change to a resolved row, so an attempt can neither be rewritten nor duplicated.
  Attempts hold identifiers, outcome, safe error codes and numbers: never a prompt, an input, a
  model output, a refusal text or a provider error message.

Grants: the runtime role gets SELECT, INSERT, UPDATE on the new table (UPDATE is limited by the
trigger to the single ``in_flight`` -> resolved transition). No DELETE, TRUNCATE or DDL right.

Downgrade drops the attempts table and the new columns (destructive: attempt history and the
usage of failed runs are lost) and is refused unless the connected database, login role and
disposable marker agree (``ensure_destructive_allowed``).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from run_agentic.infrastructure.postgres.disposable_guard import ensure_destructive_allowed
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_EXECUTION_COLUMNS = (
    "provider",
    "model",
    "response_model",
    "attempt_count",
    "fallback_used",
    "usage_status",
    "estimated_cost_micros",
    "price_table_id",
)

MODEL_PATTERN = "'^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$'"
PROVIDER_PATTERN = "'^[a-z][a-z0-9_-]{0,31}$'"

EXECUTION_COLUMNS = """
ALTER TABLE run_core.agent_executions
  ADD COLUMN provider              varchar(32)  NULL,
  ADD COLUMN model                 varchar(128) NULL,
  ADD COLUMN response_model        varchar(128) NULL,
  ADD COLUMN attempt_count         smallint     NULL,
  ADD COLUMN fallback_used         boolean      NULL,
  ADD COLUMN usage_status          varchar(16)  NULL,
  ADD COLUMN estimated_cost_micros bigint       NULL,
  ADD COLUMN price_table_id        varchar(64)  NULL
"""

DROP_OLD_TOKENS_CHECK = """
ALTER TABLE run_core.agent_executions
  DROP CONSTRAINT ck_agent_executions_tokens_only_when_completed
"""

# (constraint name, CHECK expression); each is its own statement so a failure names one constraint.
EXECUTION_CHECKS = (
    # Tokens come in pairs and exist only once the execution has ended (any terminal status).
    (
        "tokens_not_while_running",
        "(input_tokens IS NULL) = (output_tokens IS NULL) "
        "AND (input_tokens IS NULL OR status <> 'running')",
    ),
    # Model identity, attempt count, fallback flag and usage status are all present or all absent.
    (
        "model_run_together",
        "(provider IS NULL) = (model IS NULL) AND (provider IS NULL) = (attempt_count IS NULL) "
        "AND (provider IS NULL) = (fallback_used IS NULL) "
        "AND (provider IS NULL) = (usage_status IS NULL)",
    ),
    ("provider_format", f"provider IS NULL OR provider ~ {PROVIDER_PATTERN}"),
    ("model_format", f"model IS NULL OR model ~ {MODEL_PATTERN}"),
    ("response_model_format", f"response_model IS NULL OR response_model ~ {MODEL_PATTERN}"),
    ("attempt_count_range", "attempt_count IS NULL OR attempt_count BETWEEN 1 AND 10"),
    (
        "usage_status",
        "usage_status IS NULL OR usage_status IN ('reported', 'partial', 'unknown', 'none')",
    ),
    # 'reported' and 'partial' have token counts; 'unknown' and 'none' do not.
    (
        "usage_status_matches_tokens",
        "usage_status IS NULL "
        "OR ((usage_status IN ('reported', 'partial')) = (input_tokens IS NOT NULL))",
    ),
    # A cost is an estimate: it names its price table and needs reported tokens.
    (
        "cost_estimate",
        "(estimated_cost_micros IS NULL) = (price_table_id IS NULL) "
        "AND (estimated_cost_micros IS NULL "
        "OR (estimated_cost_micros >= 0 AND input_tokens IS NOT NULL))",
    ),
    ("model_run_terminal_only", "status <> 'running' OR provider IS NULL"),
)

ATTEMPT_OUTCOMES = (
    "'succeeded', 'refused', 'content_filtered', 'incomplete', 'invalid_output', 'auth_failed', "
    "'rate_limited', 'quota_exhausted', 'unavailable', 'rejected', 'input_too_large', "
    "'outcome_unknown', 'timed_out', 'cancelled', 'not_dispatched', 'in_flight'"
)

ATTEMPTS = f"""
CREATE TABLE run_core.agent_execution_attempts (
  execution_id          uuid             NOT NULL,
  attempt_number        smallint         NOT NULL,
  provider              varchar(32)      NOT NULL,
  model                 varchar(128)     NOT NULL,
  response_model        varchar(128)     NULL,
  dispatched            boolean          NOT NULL,
  outcome               varchar(20)      NOT NULL,
  started_at            timestamptz      NOT NULL,
  duration_ms           double precision NULL,
  input_tokens          integer          NULL,
  output_tokens         integer          NULL,
  estimated_cost_micros bigint           NULL,
  price_table_id        varchar(64)      NULL,
  error_code            varchar(64)      NULL,
  provider_request_id   varchar(128)     NULL,
  CONSTRAINT pk_agent_execution_attempts PRIMARY KEY (execution_id, attempt_number),
  CONSTRAINT fk_agent_execution_attempts_execution_id_agent_executions
    FOREIGN KEY (execution_id) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT ck_agent_execution_attempts_number_range CHECK (attempt_number BETWEEN 1 AND 10),
  CONSTRAINT ck_agent_execution_attempts_outcome CHECK (outcome IN ({ATTEMPT_OUTCOMES})),
  CONSTRAINT ck_agent_execution_attempts_provider_format CHECK (provider ~ {PROVIDER_PATTERN}),
  CONSTRAINT ck_agent_execution_attempts_model_format CHECK (model ~ {MODEL_PATTERN}),
  CONSTRAINT ck_agent_execution_attempts_response_model_format
    CHECK (response_model IS NULL OR response_model ~ {MODEL_PATTERN}),
  CONSTRAINT ck_agent_execution_attempts_error_code_format
    CHECK (error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{{0,63}}$'),
  CONSTRAINT ck_agent_execution_attempts_request_id_format
    CHECK (provider_request_id IS NULL OR provider_request_id ~ '^[A-Za-z0-9._:/-]{{1,128}}$'),
  -- Tokens are the counts the provider reported (NULL = not reported, never zero).
  CONSTRAINT ck_agent_execution_attempts_tokens
    CHECK ((input_tokens IS NULL) = (output_tokens IS NULL)
           AND coalesce(input_tokens, 0) >= 0 AND coalesce(output_tokens, 0) >= 0),
  -- The cost is an estimate computed from reported tokens and the named price table.
  CONSTRAINT ck_agent_execution_attempts_cost_estimate
    CHECK ((estimated_cost_micros IS NULL) = (price_table_id IS NULL)
           AND (estimated_cost_micros IS NULL
                OR (estimated_cost_micros >= 0 AND input_tokens IS NOT NULL))),
  CONSTRAINT ck_agent_execution_attempts_duration CHECK (coalesce(duration_ms, 0) >= 0),
  -- "not dispatched" is recorded only on positive evidence; such an attempt has no usage.
  CONSTRAINT ck_agent_execution_attempts_dispatch_state
    CHECK ((outcome <> 'not_dispatched' OR NOT dispatched)
           AND (dispatched OR (outcome <> 'in_flight' AND input_tokens IS NULL))),
  CONSTRAINT ck_agent_execution_attempts_in_flight_shape
    CHECK (outcome <> 'in_flight'
           OR (dispatched AND duration_ms IS NULL AND error_code IS NULL
               AND input_tokens IS NULL AND response_model IS NULL)),
  CONSTRAINT ck_agent_execution_attempts_resolved_shape
    CHECK (outcome IN ('in_flight', 'outcome_unknown') OR duration_ms IS NOT NULL),
  CONSTRAINT ck_agent_execution_attempts_error_code_matches_outcome
    CHECK ((outcome IN ('succeeded', 'in_flight')) = (error_code IS NULL))
)
"""

GUARD_ATTEMPTS = """
CREATE FUNCTION run_core.guard_agent_execution_attempts_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.execution_id IS DISTINCT FROM OLD.execution_id
     OR NEW.attempt_number IS DISTINCT FROM OLD.attempt_number
     OR NEW.provider IS DISTINCT FROM OLD.provider
     OR NEW.model IS DISTINCT FROM OLD.model
     OR NEW.started_at IS DISTINCT FROM OLD.started_at THEN
    RAISE EXCEPTION 'agent_execution_attempts: identity columns are immutable'
      USING ERRCODE = 'P0001';
  END IF;
  IF OLD.outcome <> 'in_flight' THEN
    RAISE EXCEPTION 'agent_execution_attempts: a resolved attempt is immutable'
      USING ERRCODE = 'P0001';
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

    op.execute(sa.text(EXECUTION_COLUMNS))
    op.execute(sa.text(DROP_OLD_TOKENS_CHECK))
    for name, expression in EXECUTION_CHECKS:
        op.execute(
            sa.text(
                f"ALTER TABLE run_core.agent_executions "
                f"ADD CONSTRAINT ck_agent_executions_{name} CHECK ({expression})"
            )
        )

    op.execute(sa.text(ATTEMPTS))
    op.execute(sa.text(GUARD_ATTEMPTS))
    op.execute(
        sa.text(
            "CREATE TRIGGER guard_agent_execution_attempts_update BEFORE UPDATE "
            "ON run_core.agent_execution_attempts FOR EACH ROW "
            "EXECUTE FUNCTION run_core.guard_agent_execution_attempts_update()"
        )
    )
    op.execute(
        sa.text(
            "REVOKE ALL ON FUNCTION run_core.guard_agent_execution_attempts_update() FROM PUBLIC"
        )
    )
    # No DELETE, TRUNCATE, REFERENCES or TRIGGER; UPDATE is narrowed to in_flight by the trigger.
    op.execute(
        sa.text(f"GRANT SELECT, INSERT, UPDATE ON TABLE run_core.agent_execution_attempts TO {app}")
    )


def downgrade() -> None:
    if context.is_offline_mode():
        msg = "Refusing: a destructive downgrade cannot be rendered offline."
        raise RuntimeError(msg)
    ensure_destructive_allowed(op.get_bind(), _target())

    op.execute(sa.text("DROP TABLE run_core.agent_execution_attempts"))  # drops its trigger
    op.execute(sa.text("DROP FUNCTION run_core.guard_agent_execution_attempts_update()"))

    # The new rules go first: clearing tokens below would otherwise violate them.
    for name, _ in reversed(EXECUTION_CHECKS):
        op.execute(
            sa.text(
                f"ALTER TABLE run_core.agent_executions DROP CONSTRAINT ck_agent_executions_{name}"
            )
        )

    # Revision 0001 allowed tokens only on completed rows: clear the rest. The immutability
    # trigger is paused for this one data repair (owner role, inside the guarded downgrade).
    op.execute(
        sa.text(
            "ALTER TABLE run_core.agent_executions DISABLE TRIGGER guard_agent_executions_update"
        )
    )
    op.execute(
        sa.text(
            "UPDATE run_core.agent_executions SET input_tokens = NULL, output_tokens = NULL "
            "WHERE status <> 'completed'"
        )
    )
    op.execute(
        sa.text(
            "ALTER TABLE run_core.agent_executions ENABLE TRIGGER guard_agent_executions_update"
        )
    )

    columns = ", ".join(f"DROP COLUMN {column}" for column in NEW_EXECUTION_COLUMNS)
    op.execute(sa.text(f"ALTER TABLE run_core.agent_executions {columns}"))
    op.execute(
        sa.text(
            "ALTER TABLE run_core.agent_executions "
            "ADD CONSTRAINT ck_agent_executions_tokens_only_when_completed "
            "CHECK ((input_tokens IS NULL) = (output_tokens IS NULL) "
            "AND (input_tokens IS NULL OR status = 'completed'))"
        )
    )
