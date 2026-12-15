"""The shared RunRepository contract against the in-memory adapter."""

import pytest
from run_contract import RunContract

from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory


class TestInMemoryRuns(RunContract):
    @pytest.fixture
    def history(self) -> InMemoryExecutionHistory:
        return InMemoryExecutionHistory()
