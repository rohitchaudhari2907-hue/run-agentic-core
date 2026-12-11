import re
from pathlib import Path

import pytest
from pydantic import ValidationError
from support.env_secrets import has_credential_url, secret_field_names
from support.production import production_settings

from run_agentic.core.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def test_defaults_are_safe() -> None:
    settings = Settings(_env_file=None)
    assert settings.environment == "local"
    assert settings.tracing_enabled is False
    assert settings.execution_timeout_seconds == 30
    assert settings.max_input_chars == 4000


def test_environment_variables_use_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUN_AGENTIC_MAX_INPUT_CHARS", "10")
    monkeypatch.setenv("RUN_AGENTIC_LOG_LEVEL", "debug")
    settings = Settings(_env_file=None)
    assert settings.max_input_chars == 10
    assert settings.log_level == "DEBUG"


def test_unprefixed_variables_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_INPUT_CHARS", "10")
    assert Settings(_env_file=None).max_input_chars == 4000


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("environment", "staging"),
        ("log_level", "LOUD"),
        ("log_format", "xml"),
        ("execution_timeout_seconds", 0),
        ("execution_timeout_seconds", 601),
        ("max_input_chars", 0),
        ("max_input_chars", 100_001),
    ],
)
def test_invalid_values_are_rejected(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})


def test_production_rejects_debug_logging() -> None:
    # D12: a production configuration must be PostgreSQL-backed, so only DEBUG is wrong here.
    with pytest.raises(ValidationError, match="DEBUG"):
        production_settings(log_level="DEBUG")
    assert Settings(_env_file=None, environment="local", log_level="DEBUG").log_level == "DEBUG"


def test_docs_default_off_in_production_and_overridable() -> None:
    assert production_settings().docs_enabled is False
    assert Settings(_env_file=None, environment="local").docs_enabled is True
    assert production_settings(docs_enabled=True).docs_enabled


def test_external_tracing_cannot_be_enabled() -> None:
    with pytest.raises(ValidationError, match="not supported"):
        Settings(_env_file=None, tracing_enabled=True)


def test_env_example_matches_settings_and_loads() -> None:
    example = ROOT / ".env.example"
    keys = set(re.findall(r"^(RUN_AGENTIC_\w+)=", example.read_text(), flags=re.MULTILINE))
    expected = {f"RUN_AGENTIC_{name.upper()}" for name in Settings.model_fields}
    assert keys == expected
    # The example file itself must be a valid configuration.
    assert Settings(_env_file=example).tracing_enabled is False


def test_env_example_contains_no_secrets() -> None:
    text = (ROOT / ".env.example").read_text()
    assert secret_field_names(text) == []  # names only; the exemption lives in support.env_secrets
    assert not has_credential_url(text)


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_request_body_bytes": 10},
        {"max_schema_nodes": 0},
        {"max_schema_depth": 100},
        {"max_payload_bytes": 1},
        {"max_validation_work": 0},
        {"compiled_schema_cache_size": 0},
    ],
)
def test_m2_limits_are_validated(overrides: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


def test_m2_limit_defaults_are_conservative() -> None:
    settings = Settings(_env_file=None)
    assert settings.max_request_body_bytes == 1_048_576
    assert (settings.max_schema_bytes, settings.max_schema_nodes) == (32_768, 256)
    assert settings.max_payload_bytes == 65_536


def test_production_rejects_the_in_memory_backend() -> None:
    """D12: production data must be durable and shared between processes."""
    with pytest.raises(ValidationError, match="postgresql"):
        Settings(_env_file=None, environment="production")
    with pytest.raises(ValidationError, match="postgresql"):
        Settings(_env_file=None, environment="production", repository_backend="memory")
    for environment in ("local", "test"):
        assert Settings(_env_file=None, environment=environment).repository_backend == "memory"
