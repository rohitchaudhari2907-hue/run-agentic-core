import os
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from run_agentic.core.config import Settings
from run_agentic.main import create_app


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--require-postgres",
        action="store_true",
        default=False,
        help="Fail (instead of skipping) PostgreSQL integration tests when the disposable test "
        "database is not configured or not reachable.",
    )
    parser.addoption(
        "--run-live",
        action="append",
        default=[],
        help="Enable the opt-in LIVE smoke tests of a provider (openai, anthropic, bedrock). "
        "They are billed; see tests/support/live.py for everything else they require.",
    )
    parser.addoption(
        "--require-live",
        action="store_true",
        default=False,
        help="Fail (instead of skipping) a selected live smoke test whose requirements are unmet.",
    )


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host environment variables from leaking into tests."""
    for name in [key for key in os.environ if key.startswith("RUN_AGENTIC_")]:
        monkeypatch.delenv(name)


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, environment="test", log_format="console")


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    # Unhandled exceptions must surface as 500 responses, as they would behind a server.
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
