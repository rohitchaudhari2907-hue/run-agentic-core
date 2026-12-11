"""The shared ExecutionHistoryRepository contract against real PostgreSQL 17.

Database ``run_agentic_test``, application role. Every record refers to a real agent and version
row (created by the ``history`` fixture) because the table has an exact-version foreign key.
"""

import pytest
from execution_history_contract import ExecutionHistoryContract
from support.pg_history import HistoryWithFixtures

from run_agentic.application.ports import ExecutionHistoryRepository


class TestPostgresExecutionHistory(ExecutionHistoryContract):
    @pytest.fixture
    def history(self, history: HistoryWithFixtures) -> ExecutionHistoryRepository:
        return history  # type: ignore[return-value]
