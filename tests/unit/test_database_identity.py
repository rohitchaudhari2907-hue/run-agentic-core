"""The destructive-operation guard: database name, login role and marker must all agree."""

import pytest
from support.database_identity import (
    DISPOSABLE_TEST_DATABASE_MARKER,
    UnsafeTestDatabaseError,
    verify_disposable_test_database,
)

GOOD = {
    "connected_database": "run_agentic_test",
    "connected_login_role": "run_agentic_test_migrator",
    "database_comment": DISPOSABLE_TEST_DATABASE_MARKER,
    "expected_database": "run_agentic_test",
    "expected_login_role": "run_agentic_test_migrator",
}


def test_matching_identity_is_accepted() -> None:
    verify_disposable_test_database(**GOOD)


@pytest.mark.parametrize(
    "override",
    [
        {"connected_database": "run_agentic_db", "expected_database": "run_agentic_db"},
        {"connected_database": "other_test"},  # connected to something other than expected
        {"connected_login_role": "run_agentic_migrator"},
        {"database_comment": None},
        {"database_comment": "run-agentic development database"},
        {"expected_database": "run_agentic_test_2"},  # does not end with _test
    ],
)
def test_any_single_mismatch_refuses_destructive_operations(
    override: dict[str, str | None],
) -> None:
    with pytest.raises(UnsafeTestDatabaseError):
        verify_disposable_test_database(**{**GOOD, **override})  # type: ignore[arg-type]


def test_a_development_named_database_is_never_accepted_even_with_a_forged_marker() -> None:
    forged = {
        **GOOD,
        "connected_database": "run_agentic_db",
        "expected_database": "run_agentic_db",
    }
    with pytest.raises(UnsafeTestDatabaseError, match="_test"):
        verify_disposable_test_database(**forged)  # type: ignore[arg-type]


def test_error_messages_do_not_echo_the_comment_text() -> None:
    with pytest.raises(UnsafeTestDatabaseError) as excinfo:
        verify_disposable_test_database(**{**GOOD, "database_comment": "SECRET-COMMENT"})  # type: ignore[arg-type]
    assert "SECRET-COMMENT" not in str(excinfo.value)
