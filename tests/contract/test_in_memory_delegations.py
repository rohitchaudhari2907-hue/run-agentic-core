"""The shared DelegationRepository contract against the in-memory adapter."""

import pytest
from delegation_contract import DelegationContract
from support.executions import T0

from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory


class TestInMemoryDelegations(DelegationContract):
    @pytest.fixture
    def history(self) -> InMemoryExecutionHistory:
        return InMemoryExecutionHistory(clock=lambda: T0)
