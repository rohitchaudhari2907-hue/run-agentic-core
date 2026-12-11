"""PostgresConfig: a plain infrastructure value object whose repr never shows the password."""

import dataclasses
import logging

import pytest

from run_agentic.api.database_config import postgres_config_from_settings
from run_agentic.core.config import Settings
from run_agentic.infrastructure.postgres.config import PostgresConfig

PASSWORD = "Zq9!t3st/p@ss:w\"rd'%20\\x"


def make_config(**overrides: object) -> PostgresConfig:
    values: dict[str, object] = {
        "host": "127.0.0.1",
        "port": 5432,
        "database": "run_agentic_db",
        "user": "run_agentic_app",
        "password": PASSWORD,
    }
    values.update(overrides)
    return PostgresConfig(**values)  # type: ignore[arg-type]


def test_repr_str_and_format_never_contain_the_password() -> None:
    config = make_config()
    for text in (repr(config), str(config), f"{config}", f"{config!r}", "%s" % config):  # noqa: UP031
        assert PASSWORD not in text
        assert "p@ss" not in text
    assert "run_agentic_app" in repr(config)  # non-secret fields stay useful for diagnostics


def test_password_field_is_excluded_from_dataclass_repr_and_comparison() -> None:
    field = {f.name: f for f in dataclasses.fields(PostgresConfig)}["password"]
    assert field.repr is False
    assert make_config(password="a") == make_config(password="b")  # not part of identity
    assert hash(make_config(password="a")) == hash(make_config(password="b"))


def test_config_is_immutable() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        make_config().host = "elsewhere"  # type: ignore[misc]


def test_logging_a_config_does_not_leak(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        logging.getLogger("t").info("using %r and %s", make_config(), make_config())
    assert PASSWORD not in caplog.text


def test_exposing_the_password_is_explicit() -> None:
    assert make_config().password == PASSWORD  # attribute access is the only path to it


@pytest.mark.parametrize(
    "overrides",
    [
        {"port": 0},
        {"port": 70000},
        {"pool_size": 0},
        {"max_overflow": -1},
        {"lock_timeout_ms": 5000, "statement_timeout_ms": 5000},
        {"database": ""},
        {"user": ""},
        {"sslmode": "bogus"},
    ],
)
def test_invalid_configuration_is_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - message intentionally generic
        make_config(**overrides)


def test_value_error_messages_do_not_contain_the_password() -> None:
    with pytest.raises(ValueError) as excinfo:  # noqa: PT011
        make_config(port=0)
    assert PASSWORD not in str(excinfo.value)


def test_built_from_settings_carries_every_pool_and_timeout_value() -> None:
    settings = Settings(
        _env_file=None,
        repository_backend="postgresql",
        database_name="run_agentic_db",
        database_user="run_agentic_app",
        database_password=PASSWORD,
        database_pool_size=3,
        database_max_overflow=1,
        database_pool_timeout_seconds=7,
        database_connect_timeout_seconds=4,
        database_pool_recycle_seconds=600,
        database_pool_pre_ping=False,
        database_statement_timeout_ms=4000,
        database_lock_timeout_ms=1500,
        database_idle_in_transaction_timeout_ms=9000,
        readiness_timeout_seconds=1.5,
    )
    config = postgres_config_from_settings(settings)
    assert (config.pool_size, config.max_overflow, config.pool_timeout_seconds) == (3, 1, 7)
    assert config.connect_timeout_seconds == 4
    assert config.pool_recycle_seconds == 600
    assert config.pool_pre_ping is False
    assert (config.statement_timeout_ms, config.lock_timeout_ms) == (4000, 1500)
    assert config.idle_in_transaction_timeout_ms == 9000
    assert config.password == PASSWORD
    assert PASSWORD not in repr(config)


def test_memory_mode_settings_cannot_produce_a_postgres_config() -> None:
    with pytest.raises(ValueError, match="postgresql"):
        postgres_config_from_settings(Settings(_env_file=None))
