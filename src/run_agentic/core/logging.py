"""Structured logging with correlation IDs.

Log records never include request bodies, prompts or runtime outputs by default: callers
pass only explicit, non-sensitive ``extra`` fields.
"""

import json
import logging
import sys
from collections.abc import Iterable
from datetime import UTC, datetime

from run_agentic.core.config import Settings
from run_agentic.core.context import get_correlation_id
from run_agentic.core.redaction import Redactor

_HANDLER_NAME = "run_agentic"
# The HTTP transport's DEBUG trace prints every response header (cookies, account identifiers).
_HELD_AT_WARNING = ("httpcore2",)
_STANDARD_ATTRS = frozenset(
    {*logging.LogRecord("", 0, "", 0, "", (), None).__dict__, "message", "asctime", "taskName"}
)


def _extra_fields(record: logging.LogRecord) -> dict[str, object]:
    return {
        key: value
        for key, value in record.__dict__.items()
        if key not in _STANDARD_ATTRS and key != "correlation_id" and not key.startswith("_")
    }


class CorrelationIdFilter(logging.Filter):
    """Ensure every record carries a ``correlation_id`` attribute."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "correlation_id", None):
            record.correlation_id = get_correlation_id() or "-"
        return True


class JsonFormatter(logging.Formatter):
    """Render records as single-line JSON documents."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "correlation_id": getattr(record, "correlation_id", "-"),
            **_extra_fields(record),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


class ConsoleFormatter(logging.Formatter):
    """Human-friendly format for local development."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-8s [%(correlation_id)s] %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        extras = " ".join(f"{key}={value}" for key, value in _extra_fields(record).items())
        return f"{line} {extras}".rstrip() if extras else line


class RedactingFormatter(logging.Formatter):
    """Wraps a formatter and masks configured secrets in the final text (messages, extras and
    exception tracebacks alike)."""

    def __init__(self, inner: logging.Formatter, redactor: Redactor) -> None:
        super().__init__()
        self._inner = inner
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor.apply(self._inner.format(record))


def configure_logging(settings: Settings, extra_secrets: Iterable[str] = ()) -> None:
    """Configure root logging. Safe to call repeatedly (replaces its own handler).

    ``extra_secrets`` are further values to mask (for example provider API keys)."""
    root = logging.getLogger()
    for existing in [h for h in root.handlers if h.get_name() == _HANDLER_NAME]:
        root.removeHandler(existing)

    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(_HANDLER_NAME)
    handler.addFilter(CorrelationIdFilter())
    formatter: logging.Formatter = (
        JsonFormatter() if settings.log_format == "json" else ConsoleFormatter()
    )
    redactor = Redactor((*settings.secret_values(), *extra_secrets))
    handler.setFormatter(RedactingFormatter(formatter, redactor) if redactor else formatter)
    root.addHandler(handler)
    root.setLevel(settings.log_level)
    for name in _HELD_AT_WARNING:  # not relaxed by the application's own level
        logging.getLogger(name).setLevel(logging.WARNING)

    # Route uvicorn's own logs through our handler; the access log is emitted by our middleware.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers.clear()
    access_logger.propagate = False
