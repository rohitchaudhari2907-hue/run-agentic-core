"""Alembic environment (synchronous psycopg).

* Connects as the *migration* login role and then ``SET ROLE`` to the NOLOGIN owner role, so every
  object is owned by the owner and DDL rights exist only after that explicit step. Superusers are
  never used.
* The target comes from ``config.attributes["migration_target"]`` (tests, tooling) or else from
  ``MigrationSettings`` (``.env.migrations``). The password is passed as a connect argument and is
  never part of a URL or log line.
* Revision metadata lives in ``run_core.alembic_version``.
* Offline mode (``--sql``) renders SQL without connecting; destructive downgrades are refused there.
"""

from alembic import context
from sqlalchemy import URL, Connection, create_engine, pool
from sqlalchemy.engine import Engine

from run_agentic.api.database_config import migration_target_from_settings
from run_agentic.core.config import MigrationSettings
from run_agentic.infrastructure.postgres.migration_target import MigrationTarget
from run_agentic.infrastructure.postgres.models import SCHEMA, Base

config = context.config
target_metadata = Base.metadata


def _target() -> MigrationTarget:
    supplied = config.attributes.get("migration_target")
    if supplied is not None:
        assert isinstance(supplied, MigrationTarget)  # noqa: S101
        return supplied
    resolved = migration_target_from_settings(MigrationSettings())  # type: ignore[call-arg]
    config.attributes["migration_target"] = resolved  # migrations read roles from here
    return resolved


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _include_object(
    object_: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    # Only schema run_core is managed here.
    schema = getattr(object_, "schema", None)
    return not (type_ == "table" and schema not in (None, SCHEMA))


def _configure(connection: Connection | None, target: MigrationTarget, **extra: object) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table="alembic_version",
        version_table_schema=SCHEMA,
        include_schemas=True,
        include_object=_include_object,
        compare_type=True,
        transaction_per_migration=True,
        **extra,
    )


def _engine(target: MigrationTarget) -> Engine:
    connect_args: dict[str, object] = {
        "password": target.password,
        "connect_timeout": 5,
        "sslmode": target.sslmode,
        "application_name": "run-agentic-migrations",
    }
    if target.sslrootcert:
        connect_args["sslrootcert"] = target.sslrootcert
    return create_engine(
        URL.create(
            "postgresql+psycopg",
            username=target.user,
            host=target.host,
            port=target.port,
            database=target.database,
        ),
        connect_args=connect_args,
        poolclass=pool.NullPool,
        hide_parameters=True,
    )


def _become_owner(connection: Connection, target: MigrationTarget) -> None:
    connection.exec_driver_sql(f"SET ROLE {_quote(target.owner_role)}")
    connection.exec_driver_sql(f"SET lock_timeout = {int(target.lock_timeout_ms)}")
    connection.exec_driver_sql(f"SET statement_timeout = {int(target.statement_timeout_ms)}")
    connection.exec_driver_sql("SET TimeZone = 'UTC'")
    connection.commit()  # SET persists for the session; leave Alembic a clean transaction state


def run_migrations_online() -> None:
    target = _target()
    engine = _engine(target)
    try:
        with engine.connect() as connection:
            _become_owner(connection, target)
            _configure(connection, target)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


def run_migrations_offline() -> None:
    _configure(
        None,
        _target(),
        dialect_name="postgresql",
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
