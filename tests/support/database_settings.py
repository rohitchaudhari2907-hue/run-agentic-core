"""Settings for the PostgreSQL integration tests (``.env.test`` or real environment variables).

Captured **once, at import time of the first consumer** (before the autouse fixture in
``tests/conftest.py`` strips ``RUN_AGENTIC_*`` variables from ``os.environ``). Credentials belong
to the disposable test roles only and are never the runtime or migration credentials.
"""

from pathlib import Path
from typing import Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from run_agentic.core.config import DbHost, DbIdentifier

ROOT = Path(__file__).resolve().parents[2]


class IntegrationTestDatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RUN_AGENTIC_TEST_DB_",
        env_file=ROOT / ".env.test",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    host: DbHost = "127.0.0.1"
    port: int = Field(default=5432, ge=1, le=65535)
    name: DbIdentifier = "run_agentic_test"
    owner_role: DbIdentifier = "run_agentic_test_owner"
    app_user: DbIdentifier
    app_password: SecretStr
    migrator_user: DbIdentifier
    migrator_password: SecretStr

    @field_validator("name")
    @classmethod
    def _must_be_disposable(cls, value: str) -> str:
        if not value.endswith("_test"):
            msg = "The integration-test database name must end with '_test'."
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _roles_are_distinct(self) -> Self:
        if len({self.app_user, self.migrator_user, self.owner_role}) != 3:
            msg = "The test app, migrator and owner roles must be three different roles."
            raise ValueError(msg)
        return self
