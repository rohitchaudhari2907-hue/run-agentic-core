"""The shared DelegationRepository contract against real PostgreSQL 17 (``run_agentic_test``)."""

from typing import Any

import pytest
from delegation_contract import DelegationContract
from support.pg_history import HistoryWithFixtures


class TestPostgresDelegations(DelegationContract):
    @pytest.fixture
    def history(self, history: HistoryWithFixtures) -> Any:
        return history
