"""Translate database failures into domain errors (no driver imports, no leaked details).

Distinctions (specification 003, review decision 3):

* stale client revision        -> ``VersionConflictError`` (raised by the repository itself)
* transaction rolled back      -> ``TransactionAbortedError`` (deadlock, serialization failure;
                                  nothing was applied, retrying is safe)
* unknown commit outcome       -> ``CommitOutcomeUnknownError`` (connection lost while COMMIT was
                                  in flight; the change may or may not be stored)
* storage unreachable / busy   -> ``PersistenceUnavailableError``
* anything else                -> ``PersistenceError``

Messages are the fixed texts of the domain classes. Logs carry the exception class name and the
SQLSTATE only: never SQL text, parameters, host names or credentials.
"""

import logging
from typing import Final

from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from run_agentic.domain.errors import (
    CommitOutcomeUnknownError,
    PersistenceError,
    PersistenceUnavailableError,
    RunAgenticError,
    TransactionAbortedError,
)

logger = logging.getLogger(__name__)

ROLLED_BACK: Final = frozenset({"40001", "40P01"})  # serialization_failure, deadlock_detected
BUSY_OR_LIMITED: Final = frozenset(
    {
        "55P03",  # lock_not_available (lock_timeout)
        "57014",  # query_canceled (statement_timeout)
        "53300",  # too_many_connections
        "53400",  # configuration_limit_exceeded
        "53000", "53100", "53200",  # insufficient resources / disk full / out of memory
        "25P03",  # idle_in_transaction_session_timeout
    }
)  # fmt: skip
SHUTDOWN: Final = frozenset({"57P01", "57P02", "57P03", "57P05"})


def sqlstate_of(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    state = getattr(orig, "sqlstate", None)
    return state if isinstance(state, str) else None


def constraint_of(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    name = getattr(getattr(orig, "diag", None), "constraint_name", None)
    return name if isinstance(name, str) else None


def _connection_level(exc: BaseException, state: str | None) -> bool:
    if state is not None:
        return state.startswith(("08", "28")) or state in SHUTDOWN
    return isinstance(exc, OperationalError | InterfaceError)


def translate(exc: BaseException, *, committing: bool) -> RunAgenticError | None:
    """The domain error for a database/driver failure, or ``None`` if ``exc`` is not one."""
    if isinstance(exc, PoolTimeoutError):
        return PersistenceUnavailableError()
    if not isinstance(exc, SQLAlchemyError):
        return None
    if not isinstance(exc, DBAPIError):
        return PersistenceError()
    state = sqlstate_of(exc)
    if state in ROLLED_BACK:
        return TransactionAbortedError()
    if state in BUSY_OR_LIMITED:
        return PersistenceUnavailableError()
    if _connection_level(exc, state):
        # Lost during COMMIT the outcome is unknown; earlier the server rolled everything back.
        return CommitOutcomeUnknownError() if committing else PersistenceUnavailableError()
    return PersistenceError()


def log_failure(exc: BaseException, *, committing: bool) -> None:
    logger.warning(
        "database operation failed",
        extra={
            "error_type": type(exc).__name__,
            "sqlstate": sqlstate_of(exc),
            "committing": committing,
        },
    )
