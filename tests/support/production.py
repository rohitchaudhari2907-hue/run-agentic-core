"""Production-environment settings for tests.

Since D12 (specification 003) ``environment="production"`` requires the PostgreSQL backend, so
tests that need a production-environment application (docs defaults, health echo, DEBUG
rejection) use this configuration. The password is a throwaway literal; nothing connects.
"""

from typing import Any

from run_agentic.core.config import Settings

PRODUCTION_DATABASE: dict[str, Any] = {
    "repository_backend": "postgresql",
    "database_name": "run_agentic_db",
    "database_user": "run_agentic_app",
    "database_password": "not-a-real-password",
    "database_sslmode": "verify-full",
}


def production_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"environment": "production", **PRODUCTION_DATABASE, **overrides}
    return Settings(_env_file=None, **values)
