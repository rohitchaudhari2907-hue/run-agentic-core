"""SQLAlchemy table definitions for schema ``run_core`` (specification 003).

These classes never leave ``infrastructure/postgres``. They are the metadata Alembic compares with
the database (``alembic check``); the authoritative DDL, including CHECK constraints and the
immutability triggers, is the reviewed SQL in ``migrations/versions/0001_m3_initial_schema.py`` and
``0002_m4_llm_attempts.py``.
Names follow the naming convention below, and error mapping relies on them.

* ``key`` uses the ``C`` collation, so database ordering equals Python code-point ordering.
* ``display_name_folded`` / ``description_folded`` hold ``str.casefold()`` of the text, written by
  the application, so search matches Python semantics exactly in both adapters (decision 1 of the
  Phase 2 review). ``casefold`` can expand a string, hence unbounded ``text``.
* An execution references the **exact** agent version through a composite foreign key
  ``(version_id, agent_id, agent_version)``.
"""

from datetime import datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SCHEMA: Final = "run_core"

NAMING_CONVENTION: Final = {
    "pk": "pk_%(table_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
}

_UTC = DateTime(timezone=True)


class Base(DeclarativeBase):
    metadata = MetaData(schema=SCHEMA, naming_convention=dict(NAMING_CONVENTION))


class AgentRow(Base):
    __tablename__ = "agents"

    agent_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(String(63, collation="C"))
    runtime_type: Mapped[str] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(16))
    revision: Mapped[int] = mapped_column(Integer)
    last_version_number: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(_UTC)
    updated_at: Mapped[datetime] = mapped_column(_UTC)
    archived_at: Mapped[datetime | None] = mapped_column(_UTC)

    __table_args__ = (
        UniqueConstraint("key"),
        CheckConstraint("key ~ '^[a-z][a-z0-9-]{1,62}$'", name="key_format"),
        CheckConstraint("runtime_type ~ '^[a-z][a-z0-9_-]{0,31}$'", name="runtime_type_format"),
        CheckConstraint("role IN ('standalone', 'supervisor', 'specialist')", name="role"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint("last_version_number >= 0", name="last_version_number_non_negative"),
        Index("ix_agents_created_at_agent_id", "created_at", "agent_id"),
        Index("ix_agents_updated_at_agent_id", "updated_at", "agent_id"),
    )


class AgentVersionRow(Base):
    __tablename__ = "agent_versions"

    version_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    agent_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{SCHEMA}.agents.agent_id", ondelete="RESTRICT", onupdate="RESTRICT")
    )
    number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    display_name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(String(1000))
    display_name_folded: Mapped[str] = mapped_column(Text)
    description_folded: Mapped[str] = mapped_column(Text)
    config_schema_version: Mapped[int] = mapped_column(SmallInteger)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB)
    revision: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(_UTC)
    updated_at: Mapped[datetime] = mapped_column(_UTC)
    published_at: Mapped[datetime | None] = mapped_column(_UTC)
    archived_at: Mapped[datetime | None] = mapped_column(_UTC)

    __table_args__ = (
        UniqueConstraint("agent_id", "number"),
        # Target of the exact-version foreign key from agent_executions.
        UniqueConstraint("version_id", "agent_id", "number"),
        CheckConstraint("number >= 1", name="number_positive"),
        CheckConstraint("status IN ('draft', 'published', 'archived')", name="status"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint("config_schema_version >= 1", name="config_schema_version_positive"),
        CheckConstraint(
            "jsonb_typeof(config) = 'object' AND "
            "config ?& ARRAY['input_schema', 'output_schema', 'runtime_config', 'execution']",
            name="config_shape",
        ),
        CheckConstraint(
            "(status = 'draft' AND published_at IS NULL AND archived_at IS NULL) OR "
            "(status = 'published' AND published_at IS NOT NULL AND archived_at IS NULL) OR "
            "(status = 'archived' AND archived_at IS NOT NULL)",
            name="lifecycle_timestamps",
        ),
        # At most one draft per agent.
        Index(
            "uq_agent_versions_one_draft_per_agent",
            "agent_id",
            unique=True,
            postgresql_where=text("status = 'draft'"),
        ),
    )


class AgentExecutionRow(Base):
    __tablename__ = "agent_executions"

    execution_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    correlation_id: Mapped[str] = mapped_column(String(64))
    agent_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{SCHEMA}.agents.agent_id", ondelete="RESTRICT", onupdate="RESTRICT")
    )
    version_id: Mapped[UUID] = mapped_column(Uuid)
    agent_version: Mapped[int] = mapped_column(Integer)
    runtime_type: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(_UTC)
    deadline_at: Mapped[datetime] = mapped_column(_UTC)
    completed_at: Mapped[datetime | None] = mapped_column(_UTC)
    duration_ms: Mapped[float | None] = mapped_column(Float)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(64))
    # M4 (revision 0002): all NULL for mock/Python executions and for every revision-0001 row.
    provider: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(128))
    response_model: Mapped[str | None] = mapped_column(String(128))
    attempt_count: Mapped[int | None] = mapped_column(SmallInteger)
    fallback_used: Mapped[bool | None] = mapped_column(Boolean)
    usage_status: Mapped[str | None] = mapped_column(String(16))
    estimated_cost_micros: Mapped[int | None] = mapped_column(BigInteger)
    price_table_id: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        ForeignKeyConstraint(
            ["version_id", "agent_id", "agent_version"],
            [
                f"{SCHEMA}.agent_versions.version_id",
                f"{SCHEMA}.agent_versions.agent_id",
                f"{SCHEMA}.agent_versions.number",
            ],
            name="fk_agent_executions_exact_version",  # the generated name would exceed 63 bytes
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'timed_out', 'cancelled', 'interrupted')",
            name="status",
        ),
        CheckConstraint("correlation_id ~ '^[A-Za-z0-9._-]{8,64}$'", name="correlation_id_format"),
        CheckConstraint("runtime_type ~ '^[a-z][a-z0-9_-]{0,31}$'", name="runtime_type_format"),
        CheckConstraint("agent_version >= 1", name="agent_version_positive"),
        CheckConstraint(
            "error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'", name="error_code_format"
        ),
        CheckConstraint(
            "(status = 'running' AND completed_at IS NULL AND error_code IS NULL "
            "AND duration_ms IS NULL) OR "
            "(status = 'completed' AND completed_at IS NOT NULL AND error_code IS NULL) OR "
            "(status IN ('failed', 'timed_out', 'cancelled', 'interrupted') "
            "AND completed_at IS NOT NULL AND error_code IS NOT NULL)",
            name="terminal_state",
        ),
        CheckConstraint(
            "(input_tokens IS NULL) = (output_tokens IS NULL) AND "
            "(input_tokens IS NULL OR status <> 'running')",
            name="tokens_not_while_running",
        ),
        CheckConstraint(
            "(provider IS NULL) = (model IS NULL) AND (provider IS NULL) = (attempt_count IS NULL) "
            "AND (provider IS NULL) = (fallback_used IS NULL) "
            "AND (provider IS NULL) = (usage_status IS NULL)",
            name="model_run_together",
        ),
        CheckConstraint(
            "provider IS NULL OR provider ~ '^[a-z][a-z0-9_-]{0,31}$'", name="provider_format"
        ),
        CheckConstraint(
            "model IS NULL OR model ~ '^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$'",
            name="model_format",
        ),
        CheckConstraint(
            "response_model IS NULL OR response_model ~ '^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$'",
            name="response_model_format",
        ),
        CheckConstraint(
            "attempt_count IS NULL OR attempt_count BETWEEN 1 AND 10", name="attempt_count_range"
        ),
        CheckConstraint(
            "usage_status IS NULL OR usage_status IN ('reported', 'partial', 'unknown', 'none')",
            name="usage_status",
        ),
        CheckConstraint(
            "usage_status IS NULL OR "
            "((usage_status IN ('reported', 'partial')) = (input_tokens IS NOT NULL))",
            name="usage_status_matches_tokens",
        ),
        CheckConstraint(
            "(estimated_cost_micros IS NULL) = (price_table_id IS NULL) AND "
            "(estimated_cost_micros IS NULL OR "
            "(estimated_cost_micros >= 0 AND input_tokens IS NOT NULL))",
            name="cost_estimate",
        ),
        CheckConstraint("status <> 'running' OR provider IS NULL", name="model_run_terminal_only"),
        CheckConstraint(
            "coalesce(duration_ms, 0) >= 0 AND coalesce(input_tokens, 0) >= 0 "
            "AND coalesce(output_tokens, 0) >= 0",
            name="non_negative",
        ),
        CheckConstraint("deadline_at >= started_at", name="deadline_after_start"),
        Index(
            "ix_agent_executions_started_at_execution_id",
            text("started_at DESC"),
            text("execution_id DESC"),
        ),
        Index(
            "ix_agent_executions_agent_id_agent_version_started_at",
            "agent_id",
            "agent_version",
            text("started_at DESC"),
            text("execution_id DESC"),
        ),
        Index(
            "ix_agent_executions_running_deadline",
            "deadline_at",
            postgresql_where=text("status = 'running'"),
        ),
    )


ATTEMPT_OUTCOMES: Final = (
    "succeeded, refused, content_filtered, incomplete, invalid_output, auth_failed, rate_limited, "
    "quota_exhausted, unavailable, rejected, input_too_large, outcome_unknown, timed_out, "
    "cancelled, not_dispatched, in_flight"
)


class AgentExecutionAttemptRow(Base):
    """One provider call of an execution (revision 0002). Inserted as ``in_flight`` *before* the
    call, resolved once, then immutable (trigger). Holds no prompt, input, output or error text.
    Token columns are provider-reported counts (NULL = not reported); the cost is an estimate."""

    __tablename__ = "agent_execution_attempts"

    execution_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey(
            f"{SCHEMA}.agent_executions.execution_id", ondelete="RESTRICT", onupdate="RESTRICT"
        ),
        primary_key=True,
    )
    attempt_number: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    response_model: Mapped[str | None] = mapped_column(String(128))
    dispatched: Mapped[bool] = mapped_column(Boolean)
    outcome: Mapped[str] = mapped_column(String(20))
    started_at: Mapped[datetime] = mapped_column(_UTC)
    duration_ms: Mapped[float | None] = mapped_column(Float)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    estimated_cost_micros: Mapped[int | None] = mapped_column(BigInteger)
    price_table_id: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))
    provider_request_id: Mapped[str | None] = mapped_column(String(128))

    __table_args__ = (
        CheckConstraint("attempt_number BETWEEN 1 AND 10", name="number_range"),
        CheckConstraint(
            "outcome IN ('" + ATTEMPT_OUTCOMES.replace(", ", "', '") + "')", name="outcome"
        ),
        CheckConstraint("provider ~ '^[a-z][a-z0-9_-]{0,31}$'", name="provider_format"),
        CheckConstraint("model ~ '^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$'", name="model_format"),
        CheckConstraint(
            "response_model IS NULL OR response_model ~ '^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$'",
            name="response_model_format",
        ),
        CheckConstraint(
            "error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'", name="error_code_format"
        ),
        CheckConstraint(
            "provider_request_id IS NULL OR provider_request_id ~ '^[A-Za-z0-9._:/-]{1,128}$'",
            name="request_id_format",
        ),
        CheckConstraint(
            "(input_tokens IS NULL) = (output_tokens IS NULL) AND coalesce(input_tokens, 0) >= 0 "
            "AND coalesce(output_tokens, 0) >= 0",
            name="tokens",
        ),
        CheckConstraint(
            "(estimated_cost_micros IS NULL) = (price_table_id IS NULL) AND "
            "(estimated_cost_micros IS NULL OR "
            "(estimated_cost_micros >= 0 AND input_tokens IS NOT NULL))",
            name="cost_estimate",
        ),
        CheckConstraint("coalesce(duration_ms, 0) >= 0", name="duration"),
        CheckConstraint(
            "(outcome <> 'not_dispatched' OR NOT dispatched) AND "
            "(dispatched OR (outcome <> 'in_flight' AND input_tokens IS NULL))",
            name="dispatch_state",
        ),
        CheckConstraint(
            "outcome <> 'in_flight' OR (dispatched AND duration_ms IS NULL AND error_code IS NULL "
            "AND input_tokens IS NULL AND response_model IS NULL)",
            name="in_flight_shape",
        ),
        CheckConstraint(
            "outcome IN ('in_flight', 'outcome_unknown') OR duration_ms IS NOT NULL",
            name="resolved_shape",
        ),
        CheckConstraint(
            "(outcome IN ('succeeded', 'in_flight')) = (error_code IS NULL)",
            name="error_code_matches_outcome",
        ),
    )


# --- M5 (revision 0003): prompt and tool registries, tool invocations --------------------------

_KEY_CHECK: Final = "key ~ '^[a-z][a-z0-9-]{1,62}$'"
_LIFECYCLE_CHECK: Final = (
    "(status = 'draft' AND published_at IS NULL AND archived_at IS NULL) OR "
    "(status = 'published' AND published_at IS NOT NULL AND archived_at IS NULL) OR "
    "(status = 'archived' AND archived_at IS NOT NULL)"
)


class _RegistryColumns:
    """Columns shared by ``prompts`` and ``tools`` (the identity rows)."""

    key: Mapped[str] = mapped_column(String(63, collation="C"))
    revision: Mapped[int] = mapped_column(Integer)
    last_version_number: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(_UTC)
    updated_at: Mapped[datetime] = mapped_column(_UTC)
    archived_at: Mapped[datetime | None] = mapped_column(_UTC)


class _VersionColumns:
    """Columns shared by ``prompt_versions`` and ``tool_versions``."""

    version_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    display_name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(String(1000))
    display_name_folded: Mapped[str] = mapped_column(Text)
    description_folded: Mapped[str] = mapped_column(Text)
    config_schema_version: Mapped[int] = mapped_column(SmallInteger)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB)
    revision: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(_UTC)
    updated_at: Mapped[datetime] = mapped_column(_UTC)
    published_at: Mapped[datetime | None] = mapped_column(_UTC)
    archived_at: Mapped[datetime | None] = mapped_column(_UTC)


def _registry_constraints(table: str, id_column: str) -> tuple[Any, ...]:
    return (
        UniqueConstraint("key"),
        CheckConstraint(_KEY_CHECK, name="key_format"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint("last_version_number >= 0", name="last_version_number_non_negative"),
        Index(f"ix_{table}_created_at_{id_column}", "created_at", id_column),
        Index(f"ix_{table}_updated_at_{id_column}", "updated_at", id_column),
    )


def _version_constraints(
    table: str, parent: str, parent_column: str, config_keys: str
) -> tuple[Any, ...]:
    return (
        UniqueConstraint(parent_column, "number"),
        UniqueConstraint("version_id", parent_column, "number"),
        CheckConstraint("number >= 1", name="number_positive"),
        CheckConstraint("status IN ('draft', 'published', 'archived')", name="status"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint("config_schema_version >= 1", name="config_schema_version_positive"),
        CheckConstraint(
            f"jsonb_typeof(config) = 'object' AND config ?& ARRAY[{config_keys}]",
            name="config_shape",
        ),
        CheckConstraint(_LIFECYCLE_CHECK, name="lifecycle_timestamps"),
        Index(
            f"uq_{table}_one_draft_per_{parent}",
            parent_column,
            unique=True,
            postgresql_where=text("status = 'draft'"),
        ),
    )


class PromptRow(_RegistryColumns, Base):
    __tablename__ = "prompts"

    prompt_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)

    __table_args__ = _registry_constraints("prompts", "prompt_id")


class PromptVersionRow(_VersionColumns, Base):
    __tablename__ = "prompt_versions"

    prompt_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{SCHEMA}.prompts.prompt_id", ondelete="RESTRICT", onupdate="RESTRICT")
    )

    __table_args__ = _version_constraints(
        "prompt_versions", "prompt", "prompt_id", "'system', 'variables'"
    )


class ToolRow(_RegistryColumns, Base):
    __tablename__ = "tools"

    tool_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))

    __table_args__ = (
        *_registry_constraints("tools", "tool_id"),
        CheckConstraint("kind IN ('python', 'rest', 'mcp')", name="kind"),
    )


class ToolVersionRow(_VersionColumns, Base):
    __tablename__ = "tool_versions"

    tool_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey(f"{SCHEMA}.tools.tool_id", ondelete="RESTRICT", onupdate="RESTRICT")
    )
    contract_hash: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        *_version_constraints(
            "tool_versions",
            "tool",
            "tool_id",
            "'input_schema', 'output_schema', 'side_effect', 'requires_approval', 'binding'",
        ),
        # Target of the exact-version foreign key from tool_invocations.
        UniqueConstraint("version_id", "number"),
        CheckConstraint(
            "contract_hash IS NULL OR contract_hash ~ '^[0-9a-f]{64}$'",
            name="contract_hash_format",
        ),
        CheckConstraint(
            "status <> 'draft' OR contract_hash IS NULL", name="contract_hash_not_on_draft"
        ),
    )


INVOCATION_OUTCOMES: Final = "succeeded, output_invalid, rejected, outcome_unknown, not_dispatched"


class ToolInvocationRow(Base):
    """One tool call or refusal of an execution (revision 0003, ADR-0019). Metadata only: there
    is no column that could hold an argument, a result, a URL, a header or a message.

    A call is inserted ``in_flight`` *before* dispatch and resolved exactly once (trigger). A
    refusal before dispatch is inserted already resolved, ``not_dispatched``; its version columns
    are NULL as far as the pinned version was not yet known."""

    __tablename__ = "tool_invocations"

    execution_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey(
            f"{SCHEMA}.agent_executions.execution_id", ondelete="RESTRICT", onupdate="RESTRICT"
        ),
        primary_key=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    tool_key: Mapped[str] = mapped_column(String(63, collation="C"))
    tool_version: Mapped[int | None] = mapped_column(Integer)
    tool_version_id: Mapped[UUID | None] = mapped_column(Uuid)
    kind: Mapped[str | None] = mapped_column(String(16))
    side_effect: Mapped[str | None] = mapped_column(String(8))
    state: Mapped[str] = mapped_column(String(10))
    outcome: Mapped[str | None] = mapped_column(String(20))
    dispatched: Mapped[bool] = mapped_column(Boolean)
    error_code: Mapped[str | None] = mapped_column(String(64))
    announced_at: Mapped[datetime] = mapped_column(_UTC)
    resolved_at: Mapped[datetime | None] = mapped_column(_UTC)
    duration_ms: Mapped[float | None] = mapped_column(Float)
    argument_bytes: Mapped[int | None] = mapped_column(BigInteger)
    result_bytes: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        ForeignKeyConstraint(
            ["tool_version_id", "tool_version"],
            [f"{SCHEMA}.tool_versions.version_id", f"{SCHEMA}.tool_versions.number"],
            name="fk_tool_invocations_exact_version",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        CheckConstraint("sequence >= 1", name="sequence_positive"),
        CheckConstraint(_KEY_CHECK.replace("key", "tool_key"), name="tool_key_format"),
        CheckConstraint("tool_version IS NULL OR tool_version >= 1", name="tool_version_positive"),
        CheckConstraint("kind IS NULL OR kind IN ('python', 'rest', 'mcp')", name="kind"),
        CheckConstraint(
            "side_effect IS NULL OR side_effect IN ('none', 'read', 'write')", name="side_effect"
        ),
        # The stored version, its kind and side effect are known together or not at all.
        CheckConstraint(
            "(tool_version_id IS NULL) = (kind IS NULL) "
            "AND (tool_version_id IS NULL) = (side_effect IS NULL) "
            "AND (tool_version_id IS NULL OR tool_version IS NOT NULL)",
            name="version_together",
        ),
        # Anything sent (or possibly sent) names the exact version it was sent to.
        CheckConstraint(
            "NOT dispatched OR tool_version_id IS NOT NULL", name="dispatch_names_version"
        ),
        CheckConstraint("state IN ('in_flight', 'resolved')", name="state"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('" + INVOCATION_OUTCOMES.replace(", ", "', '") + "')",
            name="outcome",
        ),
        CheckConstraint(
            "(state = 'in_flight') = (outcome IS NULL) "
            "AND (state = 'in_flight') = (resolved_at IS NULL)",
            name="state_matches_outcome",
        ),
        CheckConstraint(
            "dispatched = (outcome IS DISTINCT FROM 'not_dispatched')", name="dispatch_state"
        ),
        CheckConstraint(
            "state <> 'in_flight' OR (error_code IS NULL AND duration_ms IS NULL "
            "AND result_bytes IS NULL)",
            name="in_flight_shape",
        ),
        CheckConstraint(
            "(outcome IS NULL OR outcome = 'succeeded') = (error_code IS NULL)",
            name="error_code_matches_outcome",
        ),
        CheckConstraint(
            "error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'", name="error_code_format"
        ),
        CheckConstraint(
            "coalesce(duration_ms, 0) >= 0 AND coalesce(argument_bytes, 0) >= 0 "
            "AND coalesce(result_bytes, 0) >= 0",
            name="non_negative",
        ),
    )


class AgentDelegationRow(Base):
    """One delegation of a supervisor execution (revisions 0004 and 0005, specification 006).

    Keyed ``(parent_execution_id, sequence)``. A delegation that created a child names it in the
    unique ``child_execution_id`` and is the **only** place a parent link is stored; a refusal
    before dispatch has no child. Metadata only: no column can hold an input or an output."""

    __tablename__ = "agent_delegations"

    parent_execution_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey(
            f"{SCHEMA}.agent_executions.execution_id", ondelete="RESTRICT", onupdate="RESTRICT"
        ),
        primary_key=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    depth: Mapped[int] = mapped_column(SmallInteger)
    step: Mapped[str | None] = mapped_column(String(32))
    agent_key: Mapped[str] = mapped_column(String(63, collation="C"))
    agent_version: Mapped[int | None] = mapped_column(Integer)
    version_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey(f"{SCHEMA}.agent_versions.version_id", ondelete="RESTRICT", onupdate="RESTRICT"),
    )
    child_execution_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey(
            f"{SCHEMA}.agent_executions.execution_id", ondelete="RESTRICT", onupdate="RESTRICT"
        ),
    )
    state: Mapped[str] = mapped_column(String(10))
    outcome: Mapped[str | None] = mapped_column(String(20))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(_UTC)
    started_at: Mapped[datetime | None] = mapped_column(_UTC)
    completed_at: Mapped[datetime | None] = mapped_column(_UTC)
    attempt: Mapped[int] = mapped_column(SmallInteger)
    retry_of: Mapped[int | None] = mapped_column(Integer)
    mode: Mapped[str] = mapped_column(String(12))
    compensates: Mapped[int | None] = mapped_column(Integer)
    compensates_execution_id: Mapped[UUID | None] = mapped_column(Uuid)
    compensates_parent: Mapped[UUID] = mapped_column(
        Uuid, Computed("COALESCE(compensates_execution_id, parent_execution_id)", persisted=True)
    )

    __table_args__ = (
        UniqueConstraint("child_execution_id", name="uq_agent_delegations_child_execution_id"),
        ForeignKeyConstraint(
            ["parent_execution_id", "retry_of"],
            [
                f"{SCHEMA}.agent_delegations.parent_execution_id",
                f"{SCHEMA}.agent_delegations.sequence",
            ],
            name="fk_agent_delegations_retry_of",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["compensates_parent", "compensates"],
            [
                f"{SCHEMA}.agent_delegations.parent_execution_id",
                f"{SCHEMA}.agent_delegations.sequence",
            ],
            name="fk_agent_delegations_compensates",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        CheckConstraint("attempt BETWEEN 1 AND 3", name="attempt_range"),
        CheckConstraint("(attempt = 1) = (retry_of IS NULL)", name="retry_shape"),
        CheckConstraint("retry_of IS NULL OR retry_of < sequence", name="retry_order"),
        CheckConstraint("mode IN ('forward', 'compensation')", name="mode"),
        CheckConstraint(
            "(mode = 'compensation') = (compensates IS NOT NULL)", name="compensation_shape"
        ),
        CheckConstraint(
            "compensates IS NULL OR compensates_execution_id IS NOT NULL OR compensates < sequence",
            name="compensation_order",
        ),
        CheckConstraint(
            "compensates_execution_id IS NULL OR "
            "(mode = 'compensation' AND compensates_execution_id <> parent_execution_id)",
            name="compensation_parent",
        ),
        CheckConstraint("mode <> 'compensation' OR attempt = 1", name="compensation_not_retried"),
        Index(
            "ix_agent_delegations_open",
            "child_execution_id",
            postgresql_where=text("state <> 'resolved'"),
        ),
        CheckConstraint("sequence >= 1", name="sequence_positive"),
        CheckConstraint("depth >= 1", name="depth_positive"),
        CheckConstraint("step IS NULL OR step ~ '^[a-z][a-z0-9_-]{0,31}$'", name="step_format"),
        CheckConstraint("agent_key ~ '^[a-z][a-z0-9-]{1,62}$'", name="agent_key_format"),
        CheckConstraint(
            "agent_version IS NULL OR agent_version >= 1", name="agent_version_positive"
        ),
        CheckConstraint(
            "child_execution_id IS NULL OR child_execution_id <> parent_execution_id",
            name="child_is_not_parent",
        ),
        CheckConstraint("state IN ('created', 'started', 'resolved')", name="state"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('succeeded', 'failed', 'timed_out', 'cancelled', "
            "'not_dispatched', 'outcome_unknown')",
            name="outcome",
        ),
        CheckConstraint(
            "(state = 'resolved') = (outcome IS NOT NULL) "
            "AND (state = 'resolved') = (completed_at IS NOT NULL)",
            name="state_matches_outcome",
        ),
        CheckConstraint(
            "(state <> 'created' OR started_at IS NULL) "
            "AND (state <> 'started' OR started_at IS NOT NULL)",
            name="start_mark",
        ),
        CheckConstraint(
            "(child_execution_id IS NULL) = (version_id IS NULL) "
            "AND (child_execution_id IS NULL OR agent_version IS NOT NULL)",
            name="child_names_version",
        ),
        CheckConstraint(
            "child_execution_id IS NOT NULL OR (state = 'resolved' AND outcome = 'not_dispatched' "
            "AND started_at IS NULL AND error_code IS NOT NULL)",
            name="refusal_shape",
        ),
        CheckConstraint(
            "(outcome IS NULL OR outcome = 'succeeded') = (error_code IS NULL)",
            name="error_code_matches_outcome",
        ),
        CheckConstraint(
            "error_code IS NULL OR error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'", name="error_code_format"
        ),
    )


_EXECUTION_FK = f"{SCHEMA}.agent_executions.execution_id"


def _fk(target: str) -> ForeignKey:
    return ForeignKey(target, ondelete="RESTRICT", onupdate="RESTRICT")


class WorkflowRunRow(Base):
    """A resumable workflow run (revision 0006, specification 006, sections 8 and 9)."""

    __tablename__ = "workflow_runs"

    run_id: Mapped[UUID] = mapped_column(Uuid, _fk(_EXECUTION_FK), primary_key=True)
    agent_id: Mapped[UUID] = mapped_column(Uuid, _fk(f"{SCHEMA}.agents.agent_id"))
    version_id: Mapped[UUID] = mapped_column(Uuid, _fk(f"{SCHEMA}.agent_versions.version_id"))
    state: Mapped[str] = mapped_column(String(10))
    owner_execution_id: Mapped[UUID] = mapped_column(Uuid, _fk(_EXECUTION_FK))
    resumed_from: Mapped[UUID | None] = mapped_column(Uuid, _fk(_EXECUTION_FK))
    fencing: Mapped[int] = mapped_column(Integer)
    ordinal: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(_UTC)
    updated_at: Mapped[datetime] = mapped_column(_UTC)
    expires_at: Mapped[datetime] = mapped_column(_UTC)
    max_depth: Mapped[int] = mapped_column(SmallInteger)
    max_delegations: Mapped[int] = mapped_column(SmallInteger)
    max_parallel: Mapped[int] = mapped_column(SmallInteger)
    budget_micros: Mapped[int | None] = mapped_column(BigInteger)
    delegations_used: Mapped[int] = mapped_column(Integer)

    __table_args__ = (
        Index("ix_workflow_runs_state", "state", "expires_at"),
        Index("ix_workflow_runs_owner_execution_id", "owner_execution_id"),
        CheckConstraint(
            "state IN ('running', 'suspended', 'blocked', 'completed', 'failed', 'expired')",
            name="state",
        ),
        CheckConstraint("fencing >= 1", name="fencing_positive"),
        CheckConstraint("ordinal = fencing", name="ordinal_matches_fencing"),
        CheckConstraint("(ordinal = 1) = (resumed_from IS NULL)", name="resume_shape"),
        CheckConstraint("expires_at > created_at", name="expiry_after_creation"),
        CheckConstraint(
            "max_depth >= 1 AND max_delegations >= 1 AND max_parallel >= 1", name="limits_positive"
        ),
        CheckConstraint("budget_micros IS NULL OR budget_micros >= 0", name="budget_non_negative"),
        CheckConstraint("delegations_used >= 0", name="delegations_used_non_negative"),
    )


class WorkflowRunExecutionRow(Base):
    """Which root executions belong to a run, and the fencing number each was claimed under."""

    __tablename__ = "workflow_run_executions"

    execution_id: Mapped[UUID] = mapped_column(Uuid, _fk(_EXECUTION_FK), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(Uuid, _fk(f"{SCHEMA}.workflow_runs.run_id"))
    ordinal: Mapped[int] = mapped_column(Integer)
    fencing: Mapped[int] = mapped_column(Integer)

    __table_args__ = (
        UniqueConstraint("run_id", "ordinal"),
        Index("ix_workflow_run_executions_run_id", "run_id"),
        CheckConstraint("ordinal = fencing AND ordinal >= 1", name="ordinal_matches_fencing"),
    )


class WorkflowCheckpointRow(Base):
    """The run input (``$input``) and the output of each step that succeeded: the only payloads
    RUN stores. ``payload`` is set to NULL to clear (no DELETE privilege exists)."""

    __tablename__ = "workflow_checkpoints"

    run_id: Mapped[UUID] = mapped_column(
        Uuid, _fk(f"{SCHEMA}.workflow_runs.run_id"), primary_key=True
    )
    step_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    payload: Mapped[Any | None] = mapped_column(JSONB)
    size_bytes: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(_UTC)
    cleared_at: Mapped[datetime | None] = mapped_column(_UTC)

    __table_args__ = (
        CheckConstraint(
            "step_id = '$input' OR step_id ~ '^[a-z][a-z0-9_-]{0,31}$'", name="step_id_format"
        ),
        CheckConstraint("size_bytes >= 0", name="size_non_negative"),
        CheckConstraint(
            "(payload IS NULL) = (cleared_at IS NOT NULL)", name="cleared_matches_payload"
        ),
    )


class ExecutionRequestRow(Base):
    """A scoped request key: hashes only, never the key and never the input."""

    __tablename__ = "execution_requests"

    agent_id: Mapped[UUID] = mapped_column(Uuid, _fk(f"{SCHEMA}.agents.agent_id"), primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    execution_id: Mapped[UUID] = mapped_column(Uuid, _fk(_EXECUTION_FK))
    created_at: Mapped[datetime] = mapped_column(_UTC)
    expires_at: Mapped[datetime] = mapped_column(_UTC)

    __table_args__ = (
        Index("ix_execution_requests_execution_id", "execution_id"),
        CheckConstraint(
            "key_hash ~ '^[0-9a-f]{64}$' AND fingerprint ~ '^[0-9a-f]{64}$'",
            name="hashes_are_sha256",
        ),
        CheckConstraint("expires_at > created_at", name="expiry_after_creation"),
    )


class RunBudgetReservationRow(Base):
    """The worst-case cost an attempt holds in a run's budget."""

    __tablename__ = "run_budget_reservations"

    execution_id: Mapped[UUID] = mapped_column(Uuid, _fk(_EXECUTION_FK), primary_key=True)
    attempt_number: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    run_id: Mapped[UUID] = mapped_column(Uuid, _fk(f"{SCHEMA}.workflow_runs.run_id"))
    micros: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(_UTC)
    updated_at: Mapped[datetime] = mapped_column(_UTC)

    __table_args__ = (
        Index("ix_run_budget_reservations_run_id", "run_id"),
        CheckConstraint("attempt_number >= 1", name="attempt_positive"),
        CheckConstraint("micros >= 0", name="micros_non_negative"),
    )
