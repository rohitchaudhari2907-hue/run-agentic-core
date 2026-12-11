"""Helpers for the PostgreSQL integration tests (disposable test database only)."""

import asyncio
import sys
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from alembic.config import Config
from sqlalchemy import URL, Engine, create_engine, pool
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from support.database_settings import IntegrationTestDatabaseSettings

from run_agentic.infrastructure.postgres.migration_target import MigrationTarget

ROOT = Path(__file__).resolve().parents[2]


def selector_loop_factory() -> asyncio.AbstractEventLoop:
    """psycopg's async mode needs a selector loop on Windows (specification 003, section 3)."""
    return asyncio.SelectorEventLoop()


def run_async[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Run ``coroutine`` on the explicit selector loop (the default Proactor loop is rejected)."""
    factory = selector_loop_factory if sys.platform == "win32" else None
    return asyncio.run(coroutine, loop_factory=factory)


def migration_target(settings: IntegrationTestDatabaseSettings) -> MigrationTarget:
    return MigrationTarget(
        host=settings.host,
        port=settings.port,
        database=settings.name,
        user=settings.migrator_user,
        password=settings.migrator_password.get_secret_value(),
        owner_role=settings.owner_role,
        app_role=settings.app_user,
    )


def alembic_config(target: MigrationTarget) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["migration_target"] = target
    return config


def _url(user: str, settings: IntegrationTestDatabaseSettings) -> URL:
    return URL.create(
        "postgresql+psycopg",
        username=user,
        host=settings.host,
        port=settings.port,
        database=settings.name,
    )


def sync_engine(settings: IntegrationTestDatabaseSettings, *, role: str) -> Engine:
    """Synchronous engine for role 'app' or 'migrator'. The password is never in the URL."""
    user, password = (
        (settings.app_user, settings.app_password)
        if role == "app"
        else (settings.migrator_user, settings.migrator_password)
    )
    return create_engine(
        _url(user, settings),
        connect_args={"password": password.get_secret_value(), "connect_timeout": 5},
        poolclass=pool.NullPool,
        hide_parameters=True,
    )


def async_app_engine(settings: IntegrationTestDatabaseSettings) -> AsyncEngine:
    return create_async_engine(
        _url(settings.app_user, settings),
        connect_args={"password": settings.app_password.get_secret_value(), "connect_timeout": 5},
        poolclass=pool.NullPool,
        hide_parameters=True,
    )
