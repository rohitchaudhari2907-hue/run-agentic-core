"""SQLAlchemy table definitions for schema ``run_core`` (specification 003).

These classes never leave ``infrastructure/postgres``. They are the metadata Alembic compares with
the database (``alembic check``); the authoritative DDL, including CHECK constraints and the
immutability triggers, is the reviewed SQL in ``migrations/versions/0001_m3_initial_schema.py``.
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
    CheckConstraint,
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
            "(input_tokens IS NULL OR status = 'completed')",
            name="tokens_only_when_completed",
        ),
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
