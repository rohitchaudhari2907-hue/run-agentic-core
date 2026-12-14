"""M5 prompt registry, tool registry and tool invocation history (specification 005, section 8).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-13

Additive only: five new tables in ``run_core``. Nothing in revisions 0001 and 0002 is altered, so
every existing agent, version, execution and attempt is unchanged and nothing is backfilled.

* ``prompts``/``prompt_versions`` and ``tools``/``tool_versions`` follow the agent tables:
  same lifecycle checks, one draft per object, immutable published content (triggers).
  ``tool_versions.contract_hash`` is the SHA-256 of what an MCP server advertised at publication.
* ``tool_invocations``: one row per tool call or refusal, keyed ``(execution_id, sequence)``.
  Metadata only; no column can hold an argument, a result, a URL or a message.

  - A call is inserted ``in_flight``, in its own transaction, **before** dispatch, and resolved
    exactly once. Anything dispatched names its exact tool version (CHECK and foreign key).
  - A refusal before dispatch is inserted already ``resolved``/``not_dispatched``. Its version
    columns are NULL as far as the pinned version was not known: all of them for a key that is not
    pinned; ``tool_version`` alone when the pinned version could not be read.

Grants: the runtime role gets SELECT, INSERT, UPDATE on the new tables. No DELETE, TRUNCATE,
REFERENCES, TRIGGER or DDL right.

Downgrade drops the five tables (destructive: every prompt, tool and tool-call record is lost;
agents keep their pins, which then resolve to nothing) and is refused unless the connected
database, login role and disposable marker agree (``ensure_destructive_allowed``).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from run_agentic.infrastructure.postgres.disposable_guard import ensure_destructive_allowed
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# In dependency order; dropped in reverse.
TABLES = ("prompts", "prompt_versions", "tools", "tool_versions", "tool_invocations")

PROMPTS = """
CREATE TABLE run_core.prompts (
  prompt_id           uuid         NOT NULL,
  key                 varchar(63)  COLLATE "C" NOT NULL,
  revision            integer      NOT NULL,
  last_version_number integer      NOT NULL,
  created_at          timestamptz  NOT NULL,
  updated_at          timestamptz  NOT NULL,
  archived_at         timestamptz  NULL,
  CONSTRAINT pk_prompts PRIMARY KEY (prompt_id),
  CONSTRAINT uq_prompts_key UNIQUE (key),
  CONSTRAINT ck_prompts_key_format CHECK (key ~ '^[a-z][a-z0-9-]{1,62}$'),
  CONSTRAINT ck_prompts_revision_positive CHECK (revision >= 1),
  CONSTRAINT ck_prompts_last_version_number_non_negative CHECK (last_version_number >= 0)
)
"""

PROMPT_VERSIONS = """
CREATE TABLE run_core.prompt_versions (
  version_id            uuid          NOT NULL,
  prompt_id             uuid          NOT NULL,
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
  CONSTRAINT pk_prompt_versions PRIMARY KEY (version_id),
  CONSTRAINT fk_prompt_versions_prompt_id_prompts FOREIGN KEY (prompt_id)
    REFERENCES run_core.prompts (prompt_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT uq_prompt_versions_prompt_id_number UNIQUE (prompt_id, number),
  CONSTRAINT uq_prompt_versions_version_id_prompt_id_number UNIQUE (version_id, prompt_id, number),
  CONSTRAINT ck_prompt_versions_number_positive CHECK (number >= 1),
  CONSTRAINT ck_prompt_versions_status CHECK (status IN ('draft', 'published', 'archived')),
  CONSTRAINT ck_prompt_versions_revision_positive CHECK (revision >= 1),
  CONSTRAINT ck_prompt_versions_config_schema_version_positive CHECK (config_schema_version >= 1),
  CONSTRAINT ck_prompt_versions_config_shape CHECK (
    jsonb_typeof(config) = 'object'
    AND config ?& ARRAY['system', 'variables']),
  CONSTRAINT ck_prompt_versions_lifecycle_timestamps CHECK (
    (status = 'draft' AND published_at IS NULL AND archived_at IS NULL) OR
    (status = 'published' AND published_at IS NOT NULL AND archived_at IS NULL) OR
    (status = 'archived' AND archived_at IS NOT NULL))
)
"""

TOOLS = """
CREATE TABLE run_core.tools (
  tool_id             uuid         NOT NULL,
  key                 varchar(63)  COLLATE "C" NOT NULL,
  kind                varchar(16)  NOT NULL,
  revision            integer      NOT NULL,
  last_version_number integer      NOT NULL,
  created_at          timestamptz  NOT NULL,
  updated_at          timestamptz  NOT NULL,
  archived_at         timestamptz  NULL,
  CONSTRAINT pk_tools PRIMARY KEY (tool_id),
  CONSTRAINT uq_tools_key UNIQUE (key),
  CONSTRAINT ck_tools_key_format CHECK (key ~ '^[a-z][a-z0-9-]{1,62}$'),
  CONSTRAINT ck_tools_kind CHECK (kind IN ('python', 'rest', 'mcp')),
  CONSTRAINT ck_tools_revision_positive CHECK (revision >= 1),
  CONSTRAINT ck_tools_last_version_number_non_negative CHECK (last_version_number >= 0)
)
"""

TOOL_VERSIONS = """
CREATE TABLE run_core.tool_versions (
  version_id            uuid          NOT NULL,
  tool_id               uuid          NOT NULL,
  number                integer       NOT NULL,
  status                varchar(16)   NOT NULL,
  display_name          varchar(100)  NOT NULL,
  description           varchar(1000) NOT NULL,
  display_name_folded   text          NOT NULL,
  description_folded    text          NOT NULL,
  config_schema_version smallint      NOT NULL,
  config                jsonb         NOT NULL,
  contract_hash         varchar(64)   NULL,
  revision              integer       NOT NULL,
  created_at            timestamptz   NOT NULL,
  updated_at            timestamptz   NOT NULL,
  published_at          timestamptz   NULL,
  archived_at           timestamptz   NULL,
  CONSTRAINT pk_tool_versions PRIMARY KEY (version_id),
  CONSTRAINT fk_tool_versions_tool_id_tools FOREIGN KEY (tool_id)
    REFERENCES run_core.tools (tool_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT uq_tool_versions_tool_id_number UNIQUE (tool_id, number),
  CONSTRAINT uq_tool_versions_version_id_tool_id_number UNIQUE (version_id, tool_id, number),
  CONSTRAINT uq_tool_versions_version_id_number UNIQUE (version_id, number),
  CONSTRAINT ck_tool_versions_contract_hash_format
    CHECK (contract_hash IS NULL OR contract_hash ~ '^[0-9a-f]{64}$'),
  CONSTRAINT ck_tool_versions_contract_hash_not_on_draft
    CHECK (status <> 'draft' OR contract_hash IS NULL),
  CONSTRAINT ck_tool_versions_number_positive CHECK (number >= 1),
  CONSTRAINT ck_tool_versions_status CHECK (status IN ('draft', 'published', 'archived')),
  CONSTRAINT ck_tool_versions_revision_positive CHECK (revision >= 1),
  CONSTRAINT ck_tool_versions_config_schema_version_positive CHECK (config_schema_version >= 1),
  CONSTRAINT ck_tool_versions_config_shape CHECK (
    jsonb_typeof(config) = 'object'
    AND config ?& ARRAY['input_schema', 'output_schema', 'side_effect',
                        'requires_approval', 'binding']),
  CONSTRAINT ck_tool_versions_lifecycle_timestamps CHECK (
    (status = 'draft' AND published_at IS NULL AND archived_at IS NULL) OR
    (status = 'published' AND published_at IS NOT NULL AND archived_at IS NULL) OR
    (status = 'archived' AND archived_at IS NOT NULL))
)
"""

INVOCATIONS = """
CREATE TABLE run_core.tool_invocations (
  execution_id    uuid             NOT NULL,
  sequence        integer          NOT NULL,
  tool_key        varchar(63)      COLLATE "C" NOT NULL,
  tool_version    integer          NULL,
  tool_version_id uuid             NULL,
  kind            varchar(16)      NULL,
  side_effect     varchar(8)       NULL,
  state           varchar(10)      NOT NULL,
  outcome         varchar(20)      NULL,
  dispatched      boolean          NOT NULL,
  error_code      varchar(64)      NULL,
  announced_at    timestamptz      NOT NULL,
  resolved_at     timestamptz      NULL,
  duration_ms     double precision NULL,
  argument_bytes  bigint           NULL,
  result_bytes    bigint           NULL,
  CONSTRAINT pk_tool_invocations PRIMARY KEY (execution_id, sequence),
  CONSTRAINT fk_tool_invocations_execution_id_agent_executions
    FOREIGN KEY (execution_id) REFERENCES run_core.agent_executions (execution_id)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_tool_invocations_exact_version
    FOREIGN KEY (tool_version_id, tool_version)
    REFERENCES run_core.tool_versions (version_id, number)
    ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT ck_tool_invocations_sequence_positive CHECK (sequence >= 1),
  CONSTRAINT ck_tool_invocations_tool_key_format
    CHECK (tool_key ~ '^[a-z][a-z0-9-]{1,62}$'),
  CONSTRAINT ck_tool_invocations_tool_version_positive
    CHECK (tool_version IS NULL OR tool_version >= 1),
  CONSTRAINT ck_tool_invocations_kind
    CHECK (kind IS NULL OR kind IN ('python', 'rest', 'mcp')),
  CONSTRAINT ck_tool_invocations_side_effect
    CHECK (side_effect IS NULL OR side_effect IN ('none', 'read', 'write')),
  CONSTRAINT ck_tool_invocations_version_together
    CHECK ((tool_version_id IS NULL) = (kind IS NULL)
           AND (tool_version_id IS NULL) = (side_effect IS NULL)
           AND (tool_version_id IS NULL OR tool_version IS NOT NULL)),
  -- anything sent, or possibly sent, names the exact version it was sent to
  CONSTRAINT ck_tool_invocations_dispatch_names_version
    CHECK (NOT dispatched OR tool_version_id IS NOT NULL),
  CONSTRAINT ck_tool_invocations_state CHECK (state IN ('in_flight', 'resolved')),
  CONSTRAINT ck_tool_invocations_outcome
    CHECK (outcome IS NULL OR outcome IN ('succeeded', 'output_invalid', 'rejected',
                                          'outcome_unknown', 'not_dispatched')),
  CONSTRAINT ck_tool_invocations_state_matches_outcome
    CHECK ((state = 'in_flight') = (outcome IS NULL)
           AND (state = 'in_flight') = (resolved_at IS NULL)),
  CONSTRAINT ck_tool_invocations_dispatch_state
    CHECK (dispatched = (outcome IS DISTINCT FROM 'not_dispatched')),
  CONSTRAINT ck_tool_invocations_in_flight_shape
    CHECK (state <> 'in_flight'
           OR (error_code IS NULL AND duration_ms IS NULL AND result_bytes IS NULL)),
  CONSTRAINT ck_tool_invocations_error_code_matches_outcome
    CHECK ((outcome IS NULL OR outcome = 'succeeded') = (error_code IS NULL)),
  CONSTRAINT ck_tool_invocations_error_code_format
    CHECK (error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'),
  CONSTRAINT ck_tool_invocations_non_negative
    CHECK (coalesce(duration_ms, 0) >= 0 AND coalesce(argument_bytes, 0) >= 0
           AND coalesce(result_bytes, 0) >= 0)
)
"""

INDEXES = (
    "CREATE UNIQUE INDEX uq_prompt_versions_one_draft_per_prompt "
    "ON run_core.prompt_versions (prompt_id) WHERE status = 'draft'",
    "CREATE UNIQUE INDEX uq_tool_versions_one_draft_per_tool "
    "ON run_core.tool_versions (tool_id) WHERE status = 'draft'",
    "CREATE INDEX ix_prompts_created_at_prompt_id ON run_core.prompts (created_at, prompt_id)",
    "CREATE INDEX ix_prompts_updated_at_prompt_id ON run_core.prompts (updated_at, prompt_id)",
    "CREATE INDEX ix_tools_created_at_tool_id ON run_core.tools (created_at, tool_id)",
    "CREATE INDEX ix_tools_updated_at_tool_id ON run_core.tools (updated_at, tool_id)",
)

# Defence in depth, as for agents: the repositories enforce the same rules.

GUARD_PROMPTS = """
CREATE FUNCTION run_core.guard_prompts_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.prompt_id IS DISTINCT FROM OLD.prompt_id
     OR NEW.key IS DISTINCT FROM OLD.key
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'prompts: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.archived_at IS NOT NULL AND NEW.archived_at IS DISTINCT FROM OLD.archived_at THEN
    RAISE EXCEPTION 'prompts: archival cannot be changed back' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.revision < OLD.revision OR NEW.last_version_number < OLD.last_version_number THEN
    RAISE EXCEPTION 'prompts: revision counters never decrease' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

GUARD_PROMPT_VERSIONS = """
CREATE FUNCTION run_core.guard_prompt_versions_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.version_id IS DISTINCT FROM OLD.version_id
     OR NEW.prompt_id IS DISTINCT FROM OLD.prompt_id
     OR NEW.number IS DISTINCT FROM OLD.number
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'prompt_versions: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.status = 'archived' THEN
    RAISE EXCEPTION 'prompt_versions: an archived version is immutable' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status
     AND NOT (OLD.status = 'draft' AND NEW.status IN ('published', 'archived'))
     AND NOT (OLD.status = 'published' AND NEW.status = 'archived') THEN
    RAISE EXCEPTION 'prompt_versions: invalid lifecycle transition' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.status <> 'draft'
     AND (NEW.display_name IS DISTINCT FROM OLD.display_name
          OR NEW.description IS DISTINCT FROM OLD.description
          OR NEW.display_name_folded IS DISTINCT FROM OLD.display_name_folded
          OR NEW.description_folded IS DISTINCT FROM OLD.description_folded
          OR NEW.config_schema_version IS DISTINCT FROM OLD.config_schema_version
          OR NEW.config IS DISTINCT FROM OLD.config) THEN
    RAISE EXCEPTION 'prompt_versions: a published version is immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.published_at IS NOT NULL AND NEW.published_at IS DISTINCT FROM OLD.published_at THEN
    RAISE EXCEPTION 'prompt_versions: published_at cannot change' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.revision < OLD.revision THEN
    RAISE EXCEPTION 'prompt_versions: revision never decreases' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

GUARD_TOOLS = """
CREATE FUNCTION run_core.guard_tools_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.tool_id IS DISTINCT FROM OLD.tool_id
     OR NEW.key IS DISTINCT FROM OLD.key
     OR NEW.kind IS DISTINCT FROM OLD.kind
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'tools: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.archived_at IS NOT NULL AND NEW.archived_at IS DISTINCT FROM OLD.archived_at THEN
    RAISE EXCEPTION 'tools: archival cannot be changed back' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.revision < OLD.revision OR NEW.last_version_number < OLD.last_version_number THEN
    RAISE EXCEPTION 'tools: revision counters never decrease' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

GUARD_TOOL_VERSIONS = """
CREATE FUNCTION run_core.guard_tool_versions_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.version_id IS DISTINCT FROM OLD.version_id
     OR NEW.tool_id IS DISTINCT FROM OLD.tool_id
     OR NEW.number IS DISTINCT FROM OLD.number
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'tool_versions: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.status = 'archived' THEN
    RAISE EXCEPTION 'tool_versions: an archived version is immutable' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status
     AND NOT (OLD.status = 'draft' AND NEW.status IN ('published', 'archived'))
     AND NOT (OLD.status = 'published' AND NEW.status = 'archived') THEN
    RAISE EXCEPTION 'tool_versions: invalid lifecycle transition' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.status <> 'draft'
     AND (NEW.display_name IS DISTINCT FROM OLD.display_name
          OR NEW.description IS DISTINCT FROM OLD.description
          OR NEW.display_name_folded IS DISTINCT FROM OLD.display_name_folded
          OR NEW.description_folded IS DISTINCT FROM OLD.description_folded
          OR NEW.config_schema_version IS DISTINCT FROM OLD.config_schema_version
          OR NEW.config IS DISTINCT FROM OLD.config
          OR NEW.contract_hash IS DISTINCT FROM OLD.contract_hash) THEN
    RAISE EXCEPTION 'tool_versions: a published version is immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.published_at IS NOT NULL AND NEW.published_at IS DISTINCT FROM OLD.published_at THEN
    RAISE EXCEPTION 'tool_versions: published_at cannot change' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.revision < OLD.revision THEN
    RAISE EXCEPTION 'tool_versions: revision never decreases' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

GUARD_INVOCATIONS = """
CREATE FUNCTION run_core.guard_tool_invocations_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.execution_id IS DISTINCT FROM OLD.execution_id
     OR NEW.sequence IS DISTINCT FROM OLD.sequence
     OR NEW.tool_key IS DISTINCT FROM OLD.tool_key
     OR NEW.tool_version IS DISTINCT FROM OLD.tool_version
     OR NEW.tool_version_id IS DISTINCT FROM OLD.tool_version_id
     OR NEW.kind IS DISTINCT FROM OLD.kind
     OR NEW.side_effect IS DISTINCT FROM OLD.side_effect
     OR NEW.announced_at IS DISTINCT FROM OLD.announced_at THEN
    RAISE EXCEPTION 'tool_invocations: identity columns are immutable' USING ERRCODE = 'P0001';
  END IF;
  IF OLD.state <> 'in_flight' THEN
    RAISE EXCEPTION 'tool_invocations: a resolved call is immutable' USING ERRCODE = 'P0001';
  END IF;
  IF NEW.state <> 'resolved' THEN
    RAISE EXCEPTION 'tool_invocations: the only change is resolution' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

GUARDS = (GUARD_PROMPTS, GUARD_PROMPT_VERSIONS, GUARD_TOOLS, GUARD_TOOL_VERSIONS, GUARD_INVOCATIONS)


def _target() -> MigrationTarget:
    target = context.config.attributes["migration_target"]
    assert isinstance(target, MigrationTarget)  # noqa: S101
    return target


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def upgrade() -> None:
    app = _ident(_target().app_role)

    for statement in (PROMPTS, PROMPT_VERSIONS, TOOLS, TOOL_VERSIONS, INVOCATIONS, *INDEXES):
        op.execute(sa.text(statement))

    for table, guard in zip(TABLES, GUARDS, strict=True):
        function = f"run_core.guard_{table}_update"
        op.execute(sa.text(guard))
        op.execute(
            sa.text(
                f"CREATE TRIGGER guard_{table}_update BEFORE UPDATE ON run_core.{table} "
                f"FOR EACH ROW EXECUTE FUNCTION {function}()"
            )
        )
        op.execute(sa.text(f"REVOKE ALL ON FUNCTION {function}() FROM PUBLIC"))

    for table in TABLES:
        op.execute(sa.text(f"GRANT SELECT, INSERT, UPDATE ON TABLE run_core.{table} TO {app}"))


def downgrade() -> None:
    if context.is_offline_mode():
        msg = "Refusing: a destructive downgrade cannot be rendered offline."
        raise RuntimeError(msg)
    ensure_destructive_allowed(op.get_bind(), _target())

    for table in reversed(TABLES):
        op.execute(sa.text(f"DROP TABLE run_core.{table}"))  # drops its indexes and triggers
    for table in TABLES:
        op.execute(sa.text(f"DROP FUNCTION run_core.guard_{table}_update()"))
