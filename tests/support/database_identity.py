"""Re-exports the destructive-operation guard (implemented in ``src`` so migrations can use it)."""

from run_agentic.infrastructure.postgres.disposable_guard import (
    DISPOSABLE_TEST_DATABASE_MARKER,
    TEST_DATABASE_SUFFIX,
    UnsafeTestDatabaseError,
    verify_disposable_test_database,
)

__all__ = [
    "DISPOSABLE_TEST_DATABASE_MARKER",
    "TEST_DATABASE_SUFFIX",
    "UnsafeTestDatabaseError",
    "verify_disposable_test_database",
]
