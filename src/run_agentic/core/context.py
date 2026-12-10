"""Request-scoped correlation ID handling."""

import re
import uuid
from contextvars import ContextVar, Token

CORRELATION_ID_HEADER = "X-Correlation-ID"

_VALID_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")

_correlation_id: ContextVar[str | None] = ContextVar("run_agentic_correlation_id", default=None)


def new_correlation_id() -> str:
    """Generate a fresh correlation ID."""
    return str(uuid.uuid4())


def sanitize_correlation_id(raw: str | None) -> str:
    """Return ``raw`` if it is a safe ID, otherwise a newly generated one."""
    if raw is not None and _VALID_CORRELATION_ID.fullmatch(raw):
        return raw
    return new_correlation_id()


def get_correlation_id() -> str | None:
    """Return the correlation ID bound to the current context, if any."""
    return _correlation_id.get()


def set_correlation_id(value: str) -> Token[str | None]:
    """Bind a correlation ID to the current context and return the reset token."""
    return _correlation_id.set(value)


def reset_correlation_id(token: Token[str | None]) -> None:
    """Restore the previous correlation ID binding."""
    _correlation_id.reset(token)
