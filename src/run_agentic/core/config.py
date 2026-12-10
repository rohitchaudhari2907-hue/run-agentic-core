"""Application configuration.

All framework settings use the ``RUN_AGENTIC_`` environment prefix. Vendor-specific
variables (for example ``OPENAI_API_KEY``) are intentionally *not* modelled here; they
are introduced, with secret handling, in the milestone that adds the vendor integration.
"""

from typing import Literal, Self

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Validated, immutable-by-convention application settings."""

    model_config = SettingsConfigDict(
        env_prefix="RUN_AGENTIC_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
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

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalise_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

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
        if self.docs_enabled is None:
            self.docs_enabled = self.environment != "production"
        return self
