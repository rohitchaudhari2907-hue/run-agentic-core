import asyncio
import json
import logging

import pytest

from run_agentic.core.config import Settings
from run_agentic.core.context import (
    get_correlation_id,
    new_correlation_id,
    reset_correlation_id,
    sanitize_correlation_id,
    set_correlation_id,
)
from run_agentic.core.logging import (
    ConsoleFormatter,
    CorrelationIdFilter,
    JsonFormatter,
    configure_logging,
)


def _record(**extra: object) -> logging.LogRecord:
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    record.__dict__.update(extra)
    return record


@pytest.mark.parametrize("value", ["abcdefgh", "a" * 64, "req-1.2_3-abc"])
def test_valid_correlation_ids_are_kept(value: str) -> None:
    assert sanitize_correlation_id(value) == value


@pytest.mark.parametrize(
    "value", [None, "", "short", "a" * 65, "bad id with spaces", "x\r\nInjected: 1"]
)
def test_invalid_correlation_ids_are_replaced(value: str | None) -> None:
    replaced = sanitize_correlation_id(value)
    assert replaced != value
    assert len(replaced) == 36


def test_correlation_id_context_round_trip() -> None:
    assert get_correlation_id() is None
    token = set_correlation_id("abcdefgh")
    assert get_correlation_id() == "abcdefgh"
    reset_correlation_id(token)
    assert get_correlation_id() is None


async def test_correlation_id_is_isolated_between_concurrent_tasks() -> None:
    async def worker(value: str) -> str | None:
        set_correlation_id(value)
        await asyncio.sleep(0.01)
        return get_correlation_id()

    ids = [new_correlation_id() for _ in range(20)]
    results = await asyncio.gather(*(asyncio.create_task(worker(i)) for i in ids))
    assert results == ids
    assert get_correlation_id() is None


def test_json_formatter_emits_valid_json_with_correlation_id_and_extras() -> None:
    record = _record(correlation_id="cid-12345", agent_id="mock")
    payload = json.loads(JsonFormatter().format(record))
    assert payload["message"] == "hello world"
    assert payload["correlation_id"] == "cid-12345"
    assert payload["agent_id"] == "mock"
    assert payload["level"] == "INFO"


def test_filter_uses_context_correlation_id() -> None:
    token = set_correlation_id("ctx-12345")
    try:
        record = _record()
        CorrelationIdFilter().filter(record)
    finally:
        reset_correlation_id(token)
    assert record.correlation_id == "ctx-12345"  # type: ignore[attr-defined]


def test_filter_falls_back_to_placeholder() -> None:
    record = _record()
    CorrelationIdFilter().filter(record)
    assert record.correlation_id == "-"  # type: ignore[attr-defined]


def test_console_formatter_includes_extras() -> None:
    record = _record(status_code=200)
    CorrelationIdFilter().filter(record)
    assert "status_code=200" in ConsoleFormatter().format(record)


def test_json_formatter_includes_exception() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = _record()
        record.exc_info = sys.exc_info()
    assert "ValueError" in json.loads(JsonFormatter().format(record))["exception"]


@pytest.mark.parametrize("log_format", ["json", "console"])
def test_configure_logging_is_idempotent(log_format: str) -> None:
    root = logging.getLogger()
    original_handlers, original_level = list(root.handlers), root.level
    try:
        settings = Settings(_env_file=None, log_format=log_format, log_level="WARNING")
        configure_logging(settings)
        configure_logging(settings)
        ours = [h for h in root.handlers if h.get_name() == "run_agentic"]
        assert len(ours) == 1
        assert root.level == logging.WARNING
    finally:
        root.handlers[:] = original_handlers
        root.setLevel(original_level)
