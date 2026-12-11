"""Maps validated application settings to the infrastructure PostgreSQL configuration."""

from run_agentic.core.config import MigrationSettings, Settings
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget


def postgres_config_from_settings(settings: Settings) -> PostgresConfig:
    if settings.repository_backend != "postgresql":
        msg = "A PostgreSQL configuration requires RUN_AGENTIC_REPOSITORY_BACKEND=postgresql."
        raise ValueError(msg)
    # Settings validation already guarantees these are present in postgresql mode.
    assert settings.database_name  # noqa: S101
    assert settings.database_user  # noqa: S101
    assert settings.database_password  # noqa: S101
    return PostgresConfig(
        host=settings.database_host,
        port=settings.database_port,
        database=settings.database_name,
        user=settings.database_user,
        password=settings.database_password.get_secret_value(),
        sslmode=settings.database_sslmode,
        sslrootcert=str(settings.database_sslrootcert) if settings.database_sslrootcert else None,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_timeout_seconds=settings.database_pool_timeout_seconds,
        connect_timeout_seconds=settings.database_connect_timeout_seconds,
        pool_recycle_seconds=settings.database_pool_recycle_seconds,
        pool_pre_ping=settings.database_pool_pre_ping,
        statement_timeout_ms=settings.database_statement_timeout_ms,
        lock_timeout_ms=settings.database_lock_timeout_ms,
        idle_in_transaction_timeout_ms=settings.database_idle_in_transaction_timeout_ms,
    )


def migration_target_from_settings(settings: MigrationSettings) -> MigrationTarget:
    """Alembic target built from the operator's migration settings (never the runtime ones)."""
    return MigrationTarget(
        host=settings.database_host,
        port=settings.database_port,
        database=settings.database_name,
        user=settings.database_user,
        password=settings.database_password.get_secret_value(),
        owner_role=settings.owner_role,
        app_role=settings.app_role,
        sslmode=settings.database_sslmode,
        sslrootcert=str(settings.database_sslrootcert) if settings.database_sslrootcert else None,
    )
