"""M3 database settings: backend selection, validation, redaction and example files."""

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError
from support.database_settings import IntegrationTestDatabaseSettings

from run_agentic.core.config import MigrationSettings, Settings

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "Zq9!t3st/p@ss:w\"rd'%20\\x"  # deliberately awkward: quotes, slash, backslash, percent


def pg(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "repository_backend": "postgresql",
        "database_name": "run_agentic_db",
        "database_user": "run_agentic_app",
        "database_password": PASSWORD,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


# --- backend selection ---------------------------------------------------------------------


def test_memory_is_the_default_backend_and_needs_no_database_credentials() -> None:
    settings = Settings(_env_file=None)
    assert settings.repository_backend == "memory"
    assert settings.database_name is None
    assert settings.database_user is None
    assert settings.database_password is None


def test_memory_mode_ignores_partial_database_settings() -> None:
    settings = Settings(_env_file=None, database_user="run_agentic_app")
    assert settings.repository_backend == "memory"


def test_unknown_backend_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, repository_backend="sqlite")


@pytest.mark.parametrize("missing", ["database_name", "database_user", "database_password"])
def test_postgresql_mode_requires_credentials_and_never_falls_back_to_memory(missing: str) -> None:
    values: dict[str, Any] = {
        "database_name": "run_agentic_db",
        "database_user": "run_agentic_app",
        "database_password": PASSWORD,
    }
    del values[missing]
    with pytest.raises(ValidationError, match=missing.upper()):
        Settings(_env_file=None, repository_backend="postgresql", **values)


def test_postgresql_mode_accepts_a_complete_configuration() -> None:
    settings = pg()
    assert settings.repository_backend == "postgresql"
    assert settings.database_host == "127.0.0.1"
    assert settings.database_port == 5432
    assert settings.database_password is not None
    assert settings.database_password.get_secret_value() == PASSWORD


def test_database_settings_use_the_run_agentic_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUN_AGENTIC_REPOSITORY_BACKEND", "postgresql")
    monkeypatch.setenv("RUN_AGENTIC_DATABASE_NAME", "run_agentic_db")
    monkeypatch.setenv("RUN_AGENTIC_DATABASE_USER", "run_agentic_app")
    monkeypatch.setenv("RUN_AGENTIC_DATABASE_PASSWORD", PASSWORD)
    monkeypatch.setenv("RUN_AGENTIC_DATABASE_POOL_SIZE", "7")
    settings = Settings(_env_file=None)
    assert settings.repository_backend == "postgresql"
    assert settings.database_pool_size == 7


def test_blank_environment_values_are_treated_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUN_AGENTIC_DATABASE_PASSWORD", "")
    monkeypatch.setenv("RUN_AGENTIC_DATABASE_SSLROOTCERT", "")
    monkeypatch.setenv("RUN_AGENTIC_DATABASE_PORT", "")
    settings = Settings(_env_file=None)
    assert settings.database_password is None
    assert settings.database_sslrootcert is None
    assert settings.database_port == 5432


# --- field and cross-field validation --------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"database_name": "Run-Agentic"},
        {"database_name": "x" * 64},
        {"database_name": "db;drop"},
        {"database_user": "App User"},
        {"database_user": "postgres"},
        {"database_host": ""},
        {"database_host": "host name"},
        {"database_host": "h/ost"},
        {"database_port": 0},
        {"database_port": 70000},
        {"database_pool_size": 0},
        {"database_pool_size": 51},
        {"database_max_overflow": -1},
        {"database_max_overflow": 51},
        {"database_pool_timeout_seconds": 0},
        {"database_pool_timeout_seconds": 121},
        {"database_connect_timeout_seconds": 1},
        {"database_connect_timeout_seconds": 61},
        {"database_pool_recycle_seconds": 59},
        {"database_statement_timeout_ms": 99},
        {"database_lock_timeout_ms": 49},
        {"database_idle_in_transaction_timeout_ms": 0},
        {"readiness_timeout_seconds": 0},
        {"readiness_timeout_seconds": 31},
        {"execution_history_write_timeout_seconds": 0},
        {"execution_recovery_grace_seconds": -1},
        {"memory_execution_history_limit": 0},
        {"database_sslmode": "sometimes"},
    ],
)
def test_invalid_database_values_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        pg(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"database_statement_timeout_ms": 1000, "database_lock_timeout_ms": 1000},
        {"database_statement_timeout_ms": 1000, "database_lock_timeout_ms": 2000},
        {
            "database_statement_timeout_ms": 5000,
            "database_idle_in_transaction_timeout_ms": 1000,
        },
        {"database_connect_timeout_seconds": 2, "readiness_timeout_seconds": 5},
    ],
)
def test_contradictory_timeouts_are_rejected_in_every_mode(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


def test_defaults_form_a_consistent_timeout_hierarchy() -> None:
    settings = Settings(_env_file=None)
    assert settings.database_lock_timeout_ms < settings.database_statement_timeout_ms
    idle = settings.database_idle_in_transaction_timeout_ms
    assert settings.database_statement_timeout_ms <= idle
    assert settings.readiness_timeout_seconds <= settings.database_connect_timeout_seconds + 1


def test_ssl_root_certificate_requires_a_verifying_mode_and_an_existing_file(
    tmp_path: Path,
) -> None:
    cert = tmp_path / "root.crt"
    cert.write_text("not a real certificate")
    with pytest.raises(ValidationError, match="SSLROOTCERT"):
        pg(database_sslmode="require", database_sslrootcert=cert)
    with pytest.raises(ValidationError, match="SSLROOTCERT"):
        pg(database_sslmode="verify-full", database_sslrootcert=tmp_path / "missing.crt")
    verified = pg(database_sslmode="verify-full", database_sslrootcert=cert)
    assert verified.database_sslrootcert == cert


def test_production_postgresql_requires_verify_full() -> None:
    with pytest.raises(ValidationError, match="verify-full"):
        pg(environment="production", database_sslmode="require")
    assert pg(environment="production", database_sslmode="verify-full").environment == "production"


def test_production_memory_mode_is_rejected() -> None:
    with pytest.raises(ValidationError, match="postgresql"):
        Settings(_env_file=None, environment="production")


# --- redaction -------------------------------------------------------------------------------


def test_password_never_appears_in_settings_representations() -> None:
    settings = pg()
    assert isinstance(settings.database_password, SecretStr)
    rendered = [
        repr(settings),
        str(settings),
        f"{settings}",
        str(settings.model_dump()),
        str(settings.model_dump(mode="json")),
        settings.model_dump_json(),
        repr(settings.database_password),
    ]
    for text in rendered:
        assert PASSWORD not in text
        assert "p@ss" not in text


def test_validation_errors_never_echo_the_password() -> None:
    # A failing field, a failing cross-field rule and a missing field must all stay clean.
    failures = [
        {"database_port": 0},
        {"database_lock_timeout_ms": 9000},  # cross-field (model validator) failure
        {"database_name": None},
    ]
    for overrides in failures:
        with pytest.raises(ValidationError) as excinfo:
            pg(**overrides)
        text = str(excinfo.value) + repr(excinfo.value.errors())
        assert PASSWORD not in text
        assert "p@ss" not in text


def test_secret_values_exposes_only_configured_secrets() -> None:
    assert pg().secret_values() == (PASSWORD,)
    assert Settings(_env_file=None).secret_values() == ()


# --- MigrationSettings -----------------------------------------------------------------------


def migration(**overrides: Any) -> MigrationSettings:
    values: dict[str, Any] = {
        "database_user": "run_agentic_migrator",
        "database_password": PASSWORD,
    }
    values.update(overrides)
    return MigrationSettings(_env_file=None, **values)


def test_migration_settings_are_independent_of_runtime_settings() -> None:
    settings = migration()
    assert settings.database_name == "run_agentic_db"
    assert settings.owner_role == "run_agentic_owner"
    assert settings.app_role == "run_agentic_app"
    assert settings.database_host == "127.0.0.1"
    assert settings.database_port == 5432


def test_migration_credentials_are_required() -> None:
    with pytest.raises(ValidationError):
        MigrationSettings(_env_file=None)


def test_empty_migration_password_is_rejected() -> None:
    with pytest.raises(ValidationError, match="PASSWORD"):
        migration(database_password="")


def test_migration_prefix_is_separate_from_runtime_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUN_AGENTIC_MIGRATION_DATABASE_USER", "run_agentic_migrator")
    monkeypatch.setenv("RUN_AGENTIC_MIGRATION_DATABASE_PASSWORD", PASSWORD)
    monkeypatch.setenv("RUN_AGENTIC_DATABASE_USER", "run_agentic_app")
    assert MigrationSettings(_env_file=None).database_user == "run_agentic_migrator"
    assert Settings(_env_file=None).database_user == "run_agentic_app"


@pytest.mark.parametrize(
    "overrides",
    [
        {"database_user": "postgres"},
        {"owner_role": "postgres"},
        {"database_user": "run_agentic_owner"},  # migrator must not log in as the owner role
        {"app_role": "run_agentic_owner"},
        {"app_role": "run_agentic_migrator"},
        {"database_name": "Bad-Name"},
        {"database_sslmode": "nope"},
    ],
)
def test_invalid_or_conflicting_migration_roles_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        migration(**overrides)


def test_migration_settings_never_reveal_the_password() -> None:
    settings = migration()
    rendered = (repr(settings), str(settings), str(settings.model_dump()))
    for text in (*rendered, settings.model_dump_json()):
        assert PASSWORD not in text
    with pytest.raises(ValidationError) as excinfo:
        migration(database_port=0)
    assert PASSWORD not in str(excinfo.value)
    assert settings.secret_values() == (PASSWORD,)


# --- integration-test settings -------------------------------------------------------------


def test_integration_test_settings_require_a_disposable_database_name() -> None:
    values: dict[str, Any] = {
        "app_user": "run_agentic_test_app",
        "app_password": PASSWORD,
        "migrator_user": "run_agentic_test_migrator",
        "migrator_password": PASSWORD,
    }
    assert IntegrationTestDatabaseSettings(_env_file=None, **values).name == "run_agentic_test"
    with pytest.raises(ValidationError, match="_test"):
        IntegrationTestDatabaseSettings(_env_file=None, name="run_agentic_db", **values)


def test_integration_test_settings_hide_passwords() -> None:
    settings = IntegrationTestDatabaseSettings(
        _env_file=None,
        app_user="run_agentic_test_app",
        app_password=PASSWORD,
        migrator_user="run_agentic_test_migrator",
        migrator_password=PASSWORD,
    )
    assert PASSWORD not in repr(settings)
    assert PASSWORD not in str(settings.model_dump())


# --- example files ---------------------------------------------------------------------------


def _example_keys(path: Path, prefix: str) -> set[str]:
    return set(re.findall(rf"^({prefix}\w+)=", path.read_text(encoding="utf-8"), re.MULTILINE))


def test_migration_example_matches_migration_settings() -> None:
    example = ROOT / ".env.migrations.example"
    expected = {f"RUN_AGENTIC_MIGRATION_{name.upper()}" for name in MigrationSettings.model_fields}
    assert _example_keys(example, "RUN_AGENTIC_MIGRATION_") == expected


def test_integration_test_example_matches_test_settings() -> None:
    example = ROOT / ".env.test.example"
    fields = IntegrationTestDatabaseSettings.model_fields
    expected = {f"RUN_AGENTIC_TEST_DB_{name.upper()}" for name in fields}
    assert _example_keys(example, "RUN_AGENTIC_TEST_DB_") == expected


EXAMPLE_FILES = [".env.example", ".env.migrations.example", ".env.test.example"]
_SECRET_FIELD = re.compile(
    r"(?im)^(?P<name>\w*(?:api[_-]?key|secret|token|password)\w*)[ \t]*=[ \t]*\S+"
)
_DSN_WITH_CREDENTIALS = re.compile(r"postgres(ql)?(\+\w+)?://\S*:\S*@")


def check_example_has_no_secrets(path: Path) -> None:
    """Fail with the file and variable *names* only; a value must never reach test output.

    pytest prints a failing frame's *arguments*, so the content is read inside this function and
    only a path is ever passed in.
    """
    filename = path.name
    text = path.read_text(encoding="utf-8")
    offending = sorted({m.group("name") for m in _SECRET_FIELD.finditer(text)})
    if offending:
        pytest.fail(f"{filename}: secret-like variable(s) must be empty: {', '.join(offending)}")
    if _DSN_WITH_CREDENTIALS.search(text):
        pytest.fail(f"{filename}: contains a connection URL with credentials")


@pytest.mark.parametrize("name", EXAMPLE_FILES)
def test_example_files_contain_no_secret_values(name: str) -> None:
    check_example_has_no_secrets(ROOT / name)


def test_a_failing_secret_check_reports_names_never_values(tmp_path: Path) -> None:
    sentinel = "SENTINEL-NOT-A-REAL-SECRET-91731"
    # Like the real test, the probe reads the example text from a file: the value never appears
    # in the probe's source, so any leak in the output must come from the failure message itself.
    example = tmp_path / "x.example"
    example.write_text(f"RUN_AGENTIC_DATABASE_PASSWORD={sentinel}\n", encoding="utf-8")
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        f"sys.path[:0] = [{str(Path(__file__).parent)!r}, {str(Path(__file__).parents[1])!r}]\n"
        "from test_database_settings import check_example_has_no_secrets\n\n"
        "def test_probe():\n"
        f"    check_example_has_no_secrets(Path({str(example)!r}))\n",
        encoding="utf-8",
    )
    result = subprocess.run(  # noqa: S603 - fixed arguments, test-only
        [sys.executable, "-m", "pytest", str(probe), "-p", "no:cacheprovider", "--no-cov", "-q"],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1  # the probe really failed
    assert "RUN_AGENTIC_DATABASE_PASSWORD" in output  # names are reported
    assert "x.example" in output
    assert sentinel not in output  # values never are


def test_runtime_example_selects_the_memory_backend_by_default() -> None:
    settings = Settings(_env_file=ROOT / ".env.example")
    assert settings.repository_backend == "memory"
    assert settings.database_password is None


def test_env_example_no_longer_contains_the_unused_database_url_placeholder() -> None:
    assert "DATABASE_URL" not in (ROOT / ".env.example").read_text(encoding="utf-8")


def test_secret_example_files_are_ignored_but_examples_are_not() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for name in (".env.migrations.example", ".env.test.example"):
        assert f"!{name}" in gitignore
    assert "backups/" in gitignore
