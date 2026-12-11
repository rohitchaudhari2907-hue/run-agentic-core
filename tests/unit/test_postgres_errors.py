"""Database failure translation (memory-side: uses fake driver exceptions, no database)."""

import logging

import pytest
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    InterfaceError,
    InvalidRequestError,
    OperationalError,
    ProgrammingError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from run_agentic.domain.errors import (
    CommitOutcomeUnknownError,
    PersistenceError,
    PersistenceUnavailableError,
    TransactionAbortedError,
)
from run_agentic.infrastructure.postgres.errors import (
    constraint_of,
    log_failure,
    sqlstate_of,
    translate,
)

SECRET = "host=10.9.8.7 password=Sup3rS3cret"


class FakeDiag:
    def __init__(self, constraint: str | None) -> None:
        self.constraint_name = constraint


class FakeDriverError(Exception):
    def __init__(self, sqlstate: str | None = None, constraint: str | None = None) -> None:
        super().__init__(SECRET)
        self.sqlstate = sqlstate
        self.diag = FakeDiag(constraint)


def wrapped(kind: type[DBAPIError], sqlstate: str | None = None, **kw: str | None) -> DBAPIError:
    return kind("SELECT secret FROM t", {"p": SECRET}, FakeDriverError(sqlstate, **kw))


@pytest.mark.parametrize(
    ("kind", "sqlstate", "committing", "expected"),
    [
        (OperationalError, "40P01", False, TransactionAbortedError),  # deadlock
        (OperationalError, "40001", False, TransactionAbortedError),  # serialization failure
        (OperationalError, "40001", True, TransactionAbortedError),
        (OperationalError, "55P03", False, PersistenceUnavailableError),  # lock timeout
        (OperationalError, "57014", False, PersistenceUnavailableError),  # statement timeout
        (OperationalError, "53300", False, PersistenceUnavailableError),  # too many connections
        (OperationalError, "25P03", False, PersistenceUnavailableError),  # idle in transaction
        (OperationalError, "57P01", False, PersistenceUnavailableError),  # admin shutdown
        (OperationalError, "08006", False, PersistenceUnavailableError),  # connection failure
        (OperationalError, "28P01", False, PersistenceUnavailableError),  # bad password
        (OperationalError, None, False, PersistenceUnavailableError),  # connection lost
        (InterfaceError, None, False, PersistenceUnavailableError),
        (OperationalError, "08006", True, CommitOutcomeUnknownError),  # lost during COMMIT
        (OperationalError, None, True, CommitOutcomeUnknownError),
        (InterfaceError, None, True, CommitOutcomeUnknownError),
        (OperationalError, "57P01", True, CommitOutcomeUnknownError),
        (ProgrammingError, "42501", False, PersistenceError),  # insufficient privilege
        (IntegrityError, "23514", False, PersistenceError),
        (OperationalError, "P0001", False, PersistenceError),  # trigger refused the write
    ],
)
def test_translation_distinguishes_abort_unavailable_unknown_and_internal(
    kind: type[DBAPIError], sqlstate: str | None, committing: bool, expected: type[Exception]
) -> None:
    error = translate(wrapped(kind, sqlstate), committing=committing)
    assert type(error) is expected


def test_pool_exhaustion_and_non_dbapi_errors() -> None:
    assert type(translate(PoolTimeoutError("pool exhausted"), committing=False)) is (
        PersistenceUnavailableError
    )
    assert type(translate(InvalidRequestError("bad"), committing=False)) is PersistenceError
    assert translate(RuntimeError("not a database error"), committing=False) is None
    assert translate(ValueError("x"), committing=True) is None


def test_translated_errors_are_fixed_messages_without_driver_text() -> None:
    for state in ("40P01", "55P03", None, "42501"):
        for committing in (False, True):
            error = translate(wrapped(OperationalError, state), committing=committing)
            assert error is not None
            text = f"{error!s} {error!r} {error.message} {error.details}"
            assert "10.9.8.7" not in text
            assert "Sup3rS3cret" not in text
            assert "SELECT" not in text
            assert error.__cause__ is None


def test_sqlstate_and_constraint_extraction_tolerate_missing_attributes() -> None:
    error = wrapped(IntegrityError, "23505", constraint="uq_agents_key")
    assert (sqlstate_of(error), constraint_of(error)) == ("23505", "uq_agents_key")
    assert (sqlstate_of(RuntimeError()), constraint_of(RuntimeError())) == (None, None)


def test_failure_logs_carry_type_and_sqlstate_only(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        log_failure(wrapped(OperationalError, "40P01"), committing=False)
    assert "OperationalError" in caplog.text or any(
        r.error_type == "OperationalError"
        for r in caplog.records  # type: ignore[attr-defined]
    )
    assert "10.9.8.7" not in caplog.text
    assert "Sup3rS3cret" not in caplog.text
    assert "SELECT" not in caplog.text
