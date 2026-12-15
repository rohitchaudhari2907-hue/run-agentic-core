"""The shared RunRepository contract against real PostgreSQL 17 (``run_agentic_test``)."""

from typing import Any

import pytest
from run_contract import RunContract
from support.pg_history import HistoryWithFixtures


class TestPostgresRuns(RunContract):
    @pytest.fixture
    def history(self, history: HistoryWithFixtures) -> Any:
        return history
