"""Application configuration.

All framework settings use the ``RUN_AGENTIC_`` environment prefix. Vendor-specific
variables (for example ``OPENAI_API_KEY``) are intentionally *not* modelled here; they
are introduced, with secret handling, in the milestone that adds the vendor integration.
"""

import re
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Self

from pydantic import (
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

# --- shared database value types (M3) -------------------------------------------------------

DB_IDENTIFIER_PATTERN: Final = r"^[a-z_][a-z0-9_]{0,62}$"
_DB_IDENTIFIER: Final = re.compile(DB_IDENTIFIER_PATTERN)
# Mirrors run_agentic.domain.agent_registry.AGENT_KEY_PATTERN (core may not import the domain).
_AGENT_KEY: Final = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
SUPERUSER_ROLE_NAME: Final = "postgres"

DbIdentifier = Annotated[str, StringConstraints(pattern=DB_IDENTIFIER_PATTERN)]
DbHost = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,255}$")]
SslMode = Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"]

VERIFYING_SSL_MODES: Final = frozenset({"verify-ca", "verify-full"})

# --- LLM gateway value types (M4) -----------------------------------------------------------
# Mirrors run_agentic.domain.llm.KNOWN_PROVIDERS (core may not import the domain; a unit test
# keeps the two in sync).
KNOWN_LLM_PROVIDERS: Final = ("fake", "openai", "anthropic", "bedrock")
_ALLOWED_MODEL: Final = re.compile(
    r"^[a-z][a-z0-9_-]{0,31}:(\*|[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127})$"
)


def _reject_superuser_name(value: str | None) -> str | None:
    if value is not None and value == SUPERUSER_ROLE_NAME:
        msg = "The PostgreSQL superuser role must never be used by the application."
        raise ValueError(msg)
    return value


def _check_ssl_root_certificate(variable: str, sslmode: str, sslrootcert: Path | None) -> None:
    if sslrootcert is None:
        return
    if sslmode not in VERIFYING_SSL_MODES:
        msg = f"{variable} requires sslmode verify-ca or verify-full."
        raise ValueError(msg)
    if not sslrootcert.is_file():
        msg = f"{variable} must point to an existing certificate file."
        raise ValueError(msg)


def _without_input(error: ValidationError) -> ValidationError:
    """Rebuild ``error`` with every submitted input value removed.

    Pydantic keeps the raw input (for a cross-field rule: the whole settings dict, including the
    database password) in ``ValidationError.errors()``. Settings errors may end up in startup
    logs or tracebacks, so they are re-raised without inputs; messages and locations stay intact.
    """
    details: list[dict[str, Any]] = []
    for item in error.errors(include_url=False):
        detail: dict[str, Any] = {"type": item["type"], "loc": item["loc"], "input": None}
        if "ctx" in item:
            detail["ctx"] = item["ctx"]
        details.append(detail)
    return ValidationError.from_exception_data(error.title, details, hide_input=True)  # type: ignore[arg-type]


class _SecretSafeSettings(BaseSettings):
    """Base for settings classes that hold secrets: validation errors never carry input values."""

    def __init__(self, **values: Any) -> None:
        try:
            super().__init__(**values)
        except ValidationError as error:
            raise _without_input(error) from None


class Settings(_SecretSafeSettings):
    """Validated, immutable-by-convention application settings.

    Blank environment values are treated as unset (so ``.env.example`` can list every key), and
    validation errors never echo input values (``hide_input_in_errors``): a failing cross-field
    rule would otherwise print the whole input, including the database password.
    """

    model_config = SettingsConfigDict(
        env_prefix="RUN_AGENTIC_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    environment: Literal["local", "test", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "console"] = "json"
    docs_enabled: bool | None = Field(
        default=None,
        description="Serve /docs, /redoc and /openapi.json. Defaults to off in production.",
    )
    tracing_enabled: bool = Field(
        default=False,
        description="Reserved. External tracing is not supported in M1 and must stay disabled.",
    )
    execution_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    max_input_chars: int = Field(default=4000, ge=1, le=100_000)

    # --- M2 agent management limits -------------------------------------------------------
    max_request_body_bytes: int = Field(
        default=1_048_576,
        ge=1024,
        le=16_777_216,
        description="Maximum request body size, counted on the ASGI stream (413 above it).",
    )
    max_schema_bytes: int = Field(default=32_768, ge=256, le=1_048_576)
    max_schema_nodes: int = Field(default=256, ge=1, le=10_000)
    max_schema_depth: int = Field(default=12, ge=1, le=64)
    max_schema_combinator_depth: int = Field(default=3, ge=0, le=16)
    max_schema_combinator_branches: int = Field(default=8, ge=1, le=64)
    max_payload_bytes: int = Field(default=65_536, ge=256, le=8_388_608)
    max_payload_depth: int = Field(default=32, ge=1, le=128)
    max_payload_nodes: int = Field(default=5_000, ge=1, le=1_000_000)
    max_validation_work: int = Field(
        default=200_000,
        ge=1,
        le=100_000_000,
        description="Cap on schema nodes x payload nodes (heuristic validation-effort budget).",
    )
    compiled_schema_cache_size: int = Field(default=128, ge=1, le=10_000)
    max_concurrent_validations: int = Field(
        default=4,
        ge=1,
        le=64,
        description="Worker threads for large schema validations (slots held until work ends).",
    )

    # --- M6 orchestration -------------------------------------------------------------------
    disabled_agents: str = Field(
        default="",
        description=(
            "Comma-separated agent keys the operator has disabled: every execution of them is "
            "refused, direct or delegated, at every version. Read at startup."
        ),
    )
    orchestration_max_delegations: int = Field(
        default=16, ge=1, le=64, description="Children one supervisor run may create."
    )
    orchestration_max_parallel_branches: int = Field(
        default=4, ge=1, le=16, description="Delegations one supervisor may have running at once."
    )
    orchestration_max_cost_per_run_usd: str | None = Field(
        default=None,
        pattern=r"^\d{1,6}(\.\d{1,6})?$",
        description="Cost cap shared by all model attempts of one supervisor run; unset: none.",
    )
    orchestration_max_step_attempts: int = Field(
        default=3,
        ge=1,
        le=3,
        description=(
            "The most attempts a workflow step may make, whatever it asks for. 1 switches "
            "delegation retries off. Only a delegation whose handler provably never started "
            "is ever retried."
        ),
    )
    orchestration_checkpoint_retention_seconds: int = Field(
        default=86400,
        ge=60,
        le=604800,
        description=(
            "How long after its creation a resumable workflow run keeps its checkpoints. Fixed "
            "when the run is created; a resume does not extend it. At most 7 days."
        ),
    )
    idempotency_retention_seconds: int = Field(
        default=86400,
        ge=60,
        le=604800,
        description=(
            "How long after its creation an Idempotency-Key is remembered. After that the key is "
            "new and reusing it starts a new run. At most 7 days."
        ),
    )
    orchestration_max_depth: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Delegation levels a supervisor may have when it is published.",
    )

    # --- M3 persistence ---------------------------------------------------------------------
    repository_backend: Literal["memory", "postgresql"] = Field(
        default="memory",
        description="Where agents and execution history live. Never falls back silently.",
    )
    database_host: DbHost = "127.0.0.1"
    database_port: int = Field(default=5432, ge=1, le=65535)
    database_name: DbIdentifier | None = None
    database_user: DbIdentifier | None = None
    database_password: SecretStr | None = Field(
        default=None, description="Runtime role password. Never logged, dumped or returned."
    )
    database_sslmode: SslMode = "prefer"
    database_sslrootcert: Path | None = None
    database_pool_size: int = Field(default=5, ge=1, le=50)
    database_max_overflow: int = Field(default=5, ge=0, le=50)
    database_pool_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    database_connect_timeout_seconds: int = Field(default=5, ge=2, le=60)
    database_pool_recycle_seconds: int = Field(default=1800, ge=60, le=86_400)
    database_pool_pre_ping: bool = True
    database_statement_timeout_ms: int = Field(default=5000, ge=100, le=600_000)
    database_lock_timeout_ms: int = Field(default=2000, ge=50, le=600_000)
    database_idle_in_transaction_timeout_ms: int = Field(default=10_000, ge=100, le=3_600_000)
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    execution_history_write_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    execution_recovery_grace_seconds: int = Field(default=300, ge=0, le=86_400)
    memory_execution_history_limit: int = Field(default=1000, ge=1, le=100_000)

    # --- M4 LLM gateway (operator policy; provider credentials are separate) ---------------
    llm_providers: str = Field(
        default="",
        description="Comma-separated enabled LLM providers (fake, openai, anthropic, bedrock).",
    )
    llm_allowed_models: str = Field(
        default="",
        description="Comma-separated 'provider:model' allowlist; 'provider:*' allows all models.",
    )
    llm_fallback_enabled: bool = Field(
        default=False, description="Operator opt-in for the fallback routes of published agents."
    )
    prompts_max_rendered_chars: int = Field(
        default=8000,
        ge=1,
        le=32_000,
        description="Upper bound of each rendered prompt text (system and user), in characters.",
    )
    tools_enabled_kinds: str = Field(
        default="",
        description="Comma-separated tool kinds that may execute (python, rest, mcp). Empty: none.",
    )
    tools_connections_file: Path | None = Field(
        default=None, description="JSON file of named tool connections (operator-owned)."
    )
    tools_max_argument_bytes: int = Field(default=65_536, ge=1, le=1_048_576)
    tools_max_result_bytes: int = Field(default=262_144, ge=1, le=4_194_304)
    tools_default_timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    tools_min_invocation_seconds: float = Field(default=1.0, ge=0, le=60)
    tools_max_invocations_per_execution: int = Field(default=8, ge=1, le=100)
    llm_max_attempts: int = Field(default=3, ge=1, le=3)
    llm_max_output_tokens: int = Field(default=4096, ge=1, le=131_072)
    llm_max_cost_per_execution_usd: str | None = Field(
        default=None,
        pattern=r"^\d{1,6}(\.\d{1,6})?$",
        description="Hard per-execution cost cap (decimal USD string); unset = no server cap.",
    )
    llm_price_table_path: Path | None = Field(
        default=None, description="JSON price table used for budgets and cost estimates."
    )
    llm_min_attempt_seconds: float = Field(default=1.0, ge=0, le=60)
    llm_validation_reserve_seconds: float = Field(default=0.5, ge=0, le=30)
    llm_retry_base_delay_seconds: float = Field(default=0.5, ge=0, le=30)
    llm_retry_max_delay_seconds: float = Field(default=8.0, ge=0, le=120)
    llm_bedrock_region: str | None = Field(
        default=None,
        pattern=r"^[a-z]{2}(-[a-z]+)+-\d{1,2}$",
        description="AWS region of Amazon Bedrock (for example us-east-1); required for `bedrock`.",
    )

    @field_validator("tools_enabled_kinds")
    @classmethod
    def _known_tool_kinds(cls, value: str) -> str:
        kinds = [item.strip() for item in value.split(",") if item.strip()]
        if set(kinds) - {"python", "rest", "mcp"}:
            msg = "RUN_AGENTIC_TOOLS_ENABLED_KINDS supports only: python, rest, mcp."
            raise ValueError(msg)
        return ",".join(kinds)

    @field_validator("disabled_agents")
    @classmethod
    def _agent_keys(cls, value: str) -> str:
        keys = [item.strip() for item in value.split(",") if item.strip()]
        if not all(_AGENT_KEY.fullmatch(key) for key in keys):
            msg = "RUN_AGENTIC_DISABLED_AGENTS must be a comma-separated list of agent keys."
            raise ValueError(msg)
        return ",".join(keys)

    @property
    def disabled_agent_keys(self) -> frozenset[str]:
        return frozenset(self.disabled_agents.split(",")) if self.disabled_agents else frozenset()

    @property
    def enabled_tool_kinds(self) -> frozenset[str]:
        kinds = self.tools_enabled_kinds
        return frozenset(kinds.split(",")) if kinds else frozenset()

    @field_validator("llm_providers", "llm_allowed_models")
    @classmethod
    def _normalise_csv(cls, value: str) -> str:
        return ",".join(item.strip() for item in value.split(",") if item.strip())

    @property
    def enabled_llm_providers(self) -> frozenset[str]:
        return frozenset(self.llm_providers.split(",")) if self.llm_providers else frozenset()

    @property
    def allowed_llm_models(self) -> frozenset[str]:
        return (
            frozenset(self.llm_allowed_models.split(","))
            if self.llm_allowed_models
            else frozenset()
        )

    @model_validator(mode="after")
    def _validate_llm_settings(self) -> Self:
        unknown = self.enabled_llm_providers - set(KNOWN_LLM_PROVIDERS)
        if unknown:
            msg = (
                "RUN_AGENTIC_LLM_PROVIDERS contains an unknown provider; supported: "
                f"{', '.join(KNOWN_LLM_PROVIDERS)}."
            )
            raise ValueError(msg)
        for entry in self.allowed_llm_models:
            if not _ALLOWED_MODEL.fullmatch(entry):
                msg = "RUN_AGENTIC_LLM_ALLOWED_MODELS entries must look like 'provider:model'."
                raise ValueError(msg)
        if self.environment == "production" and "fake" in self.enabled_llm_providers:
            msg = (
                "The offline 'fake' LLM provider cannot be enabled when environment is production."
            )
            raise ValueError(msg)
        if "bedrock" in self.enabled_llm_providers and self.llm_bedrock_region is None:
            msg = (
                "RUN_AGENTIC_LLM_BEDROCK_REGION must be set when `bedrock` is an enabled provider."
            )
            raise ValueError(msg)
        if self.llm_retry_base_delay_seconds > self.llm_retry_max_delay_seconds:
            msg = "RUN_AGENTIC_LLM_RETRY_BASE_DELAY_SECONDS must not exceed the maximum delay."
            raise ValueError(msg)
        return self

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalise_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("database_user")
    @classmethod
    def _application_never_uses_the_superuser(cls, value: str | None) -> str | None:
        return _reject_superuser_name(value)

    @model_validator(mode="after")
    def _validate_database_timeout_hierarchy(self) -> Self:
        # Consistency rules that hold in every mode, so a typo cannot hide until PostgreSQL is used.
        if self.database_lock_timeout_ms >= self.database_statement_timeout_ms:
            msg = "RUN_AGENTIC_DATABASE_LOCK_TIMEOUT_MS must be below the statement timeout."
            raise ValueError(msg)
        if self.database_idle_in_transaction_timeout_ms < self.database_statement_timeout_ms:
            msg = (
                "RUN_AGENTIC_DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS must not be below the "
                "statement timeout."
            )
            raise ValueError(msg)
        if self.readiness_timeout_seconds > self.database_connect_timeout_seconds + 1:
            msg = (
                "RUN_AGENTIC_READINESS_TIMEOUT_SECONDS must not exceed the connect timeout "
                "plus one second."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_postgresql_mode(self) -> Self:
        if self.repository_backend != "postgresql":
            return self  # memory mode needs no database settings and ignores any that are set
        password = self.database_password.get_secret_value() if self.database_password else ""
        missing = [
            f"RUN_AGENTIC_{name.upper()}"
            for name, present in (
                ("database_name", self.database_name),
                ("database_user", self.database_user),
                ("database_password", password),
            )
            if not present
        ]
        if missing:
            msg = (
                f"{', '.join(missing)} must be set when RUN_AGENTIC_REPOSITORY_BACKEND="
                "postgresql (there is no fallback to in-memory storage)."
            )
            raise ValueError(msg)
        _check_ssl_root_certificate(
            "RUN_AGENTIC_DATABASE_SSLROOTCERT", self.database_sslmode, self.database_sslrootcert
        )
        if self.environment == "production" and self.database_sslmode != "verify-full":
            msg = "RUN_AGENTIC_DATABASE_SSLMODE must be verify-full when environment is production."
            raise ValueError(msg)
        return self

    def secret_values(self) -> tuple[str, ...]:
        """Plain secret values that must be masked in logs. Never log or return the result."""
        secrets = [self.database_password] if self.database_password else []
        return tuple(s.get_secret_value() for s in secrets if s.get_secret_value())

    @model_validator(mode="after")
    def _reject_external_tracing(self) -> Self:
        if self.tracing_enabled:
            msg = "External tracing is not supported yet; keep RUN_AGENTIC_TRACING_ENABLED=false."
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _apply_production_safety(self) -> Self:
        # DEBUG logging enables traceback logging, whose text may contain sensitive data.
        if self.environment == "production" and self.log_level == "DEBUG":
            msg = "RUN_AGENTIC_LOG_LEVEL=DEBUG is not allowed when environment is production."
            raise ValueError(msg)
        if self.environment == "production" and self.repository_backend == "memory":
            # D12: production data must be durable and shared between processes.
            msg = (
                "RUN_AGENTIC_REPOSITORY_BACKEND must be postgresql when environment is "
                "production (the in-memory repository is not durable)."
            )
            raise ValueError(msg)
        if self.docs_enabled is None:
            self.docs_enabled = self.environment != "production"
        return self


class MigrationSettings(_SecretSafeSettings):
    """Credentials and connection details for Alembic (``alembic upgrade`` and friends).

    Deliberately separate from :class:`Settings`: migrations log in as the migration role from
    ``.env.migrations`` (or real environment variables) and then ``SET ROLE`` to the owner role
    that owns the schema. The running application never loads this class, so it never holds DDL
    credentials, and Alembic never needs the runtime ``.env``.
    """

    model_config = SettingsConfigDict(
        env_prefix="RUN_AGENTIC_MIGRATION_",
        env_file=".env.migrations",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    database_host: DbHost = "127.0.0.1"
    database_port: int = Field(default=5432, ge=1, le=65535)
    database_name: DbIdentifier = "run_agentic_db"
    database_sslmode: SslMode = "prefer"
    database_sslrootcert: Path | None = None
    database_user: DbIdentifier = Field(description="Login role used by Alembic.")
    database_password: SecretStr = Field(description="Password of the migration login role.")
    owner_role: DbIdentifier = Field(
        default="run_agentic_owner", description="NOLOGIN role that owns run_core objects."
    )
    app_role: DbIdentifier = Field(
        default="run_agentic_app", description="Runtime role that receives explicit table grants."
    )

    @field_validator("database_user", "owner_role", "app_role")
    @classmethod
    def _never_the_superuser(cls, value: str) -> str:
        reject = _reject_superuser_name(value)
        assert reject is not None  # noqa: S101 - narrowing: a str stays a str
        return reject

    @model_validator(mode="after")
    def _roles_are_distinct_and_tls_is_consistent(self) -> Self:
        roles = (self.database_user, self.owner_role, self.app_role)
        if len(set(roles)) != len(roles):
            msg = (
                "The migration login role, the owner role and the runtime role must be three "
                "different roles."
            )
            raise ValueError(msg)
        _check_ssl_root_certificate(
            "RUN_AGENTIC_MIGRATION_DATABASE_SSLROOTCERT",
            self.database_sslmode,
            self.database_sslrootcert,
        )
        if not self.database_password.get_secret_value():
            msg = "RUN_AGENTIC_MIGRATION_DATABASE_PASSWORD must not be empty."
            raise ValueError(msg)
        return self

    def secret_values(self) -> tuple[str, ...]:
        """Plain secret values that must be masked in logs. Never log or return the result."""
        return (self.database_password.get_secret_value(),)


class ProviderCredentials(_SecretSafeSettings):
    """API credentials of LLM providers (M4), kept apart from :class:`Settings`.

    Read from the process environment or an untracked ``.env`` (variable ``OPENAI_API_KEY``); never
    part of an agent configuration, an API response, a log line or PostgreSQL. Values are
    :class:`~pydantic.SecretStr` and validation errors never echo them. A missing key is not an
    error here: the provider simply reports itself as not configured.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    openai_api_key: SecretStr | None = Field(
        default=None, description="Secret for the OpenAI adapter; never logged or returned."
    )
    anthropic_api_key: SecretStr | None = Field(
        default=None, description="Secret for the Anthropic adapter; never logged or returned."
    )

    @field_validator("openai_api_key", "anthropic_api_key")
    @classmethod
    def _plausible_header_value(
        cls, value: SecretStr | None, info: ValidationInfo
    ) -> SecretStr | None:
        if value is None:
            return None
        secret = value.get_secret_value().strip()
        name = str(info.field_name).upper()
        # The key travels in an HTTP header: no whitespace or control characters, bounded length.
        if (
            not secret
            or len(secret) > 512
            or not secret.isascii()
            or not secret.isprintable()
            or any(ch.isspace() for ch in secret)
        ):
            msg = f"{name} is not a plausible API key."
            raise ValueError(msg)
        return SecretStr(secret)

    def secret_values(self) -> tuple[str, ...]:
        """Plain secret values to mask in logs. Never log or return the result."""
        keys = [k for k in (self.openai_api_key, self.anthropic_api_key) if k is not None]
        return tuple(k.get_secret_value() for k in keys if k.get_secret_value())
