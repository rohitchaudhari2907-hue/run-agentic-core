"""Secret redaction in logs, including failure (exception) logs."""

import json
import logging
from collections.abc import Iterator
from urllib.parse import quote

import pytest

from run_agentic.core.config import Settings
from run_agentic.core.logging import configure_logging
from run_agentic.core.redaction import REDACTED, Redactor

PASSWORD = "Zq9!t3st/p@ss:w\"rd'%20\\x"


def _variants(secret: str) -> list[str]:
    return [
        secret,
        json.dumps(secret)[1:-1],
        quote(secret, safe=""),
        repr(secret)[1:-1],
    ]


def _settings(log_format: str) -> Settings:
    return Settings(
        _env_file=None,
        log_format=log_format,
        log_level="INFO",
        repository_backend="postgresql",
        database_name="run_agentic_db",
        database_user="run_agentic_app",
        database_password=PASSWORD,
    )


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


# --- Redactor ------------------------------------------------------------------------------


def test_redactor_masks_every_common_encoding_of_a_secret() -> None:
    redactor = Redactor([PASSWORD])
    for variant in _variants(PASSWORD):
        text = f"connect failed: postgresql://user:{variant}@host/db"
        cleaned = redactor.apply(text)
        assert variant not in cleaned
        assert REDACTED in cleaned


def test_redactor_ignores_empty_secrets_and_leaves_clean_text_untouched() -> None:
    redactor = Redactor(["", PASSWORD])
    assert redactor.apply("nothing sensitive here") == "nothing sensitive here"
    assert Redactor([]).apply("abc") == "abc"


def test_redactor_prefers_longer_secrets_when_one_contains_another() -> None:
    redactor = Redactor(["abcd", "abcdefgh"])
    assert redactor.apply("x abcdefgh y") == f"x {REDACTED} y"


# --- configure_logging ---------------------------------------------------------------------


@pytest.mark.parametrize("log_format", ["json", "console"])
def test_log_messages_extras_and_exceptions_never_contain_the_password(
    log_format: str, restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(_settings(log_format))
    logger = logging.getLogger("run_agentic.test_redaction")

    logger.error("connection string was postgresql://app:%s@127.0.0.1/db", PASSWORD)
    logger.error("with extra", extra={"detail": f"password={PASSWORD}"})
    try:
        raise RuntimeError(f"FATAL: password authentication failed ({PASSWORD})")
    except RuntimeError:
        logger.exception("startup failed")

    output = capsys.readouterr().out
    assert output  # something was logged
    assert REDACTED in output
    for variant in _variants(PASSWORD):
        assert variant not in output
    assert "p@ss" not in output


def test_logging_without_secrets_is_unchanged(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(Settings(_env_file=None, log_format="json"))
    logging.getLogger("run_agentic.test_plain").info("hello %s", "world")
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["message"] == "hello world"


def test_json_output_stays_valid_json_after_redaction(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(_settings("json"))
    logging.getLogger("run_agentic.test_json").error("leak %s", PASSWORD)
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(line)["message"] == f"leak {REDACTED}"


def test_reconfiguring_replaces_secrets_instead_of_accumulating_handlers(
    restore_logging: None,
) -> None:
    configure_logging(_settings("json"))
    configure_logging(_settings("json"))
    ours = [h for h in logging.getLogger().handlers if h.get_name() == "run_agentic"]
    assert len(ours) == 1
