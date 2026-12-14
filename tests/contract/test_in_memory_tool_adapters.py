from uuid import uuid4

import pytest
from tool_invocation_contract import PinnedTool, ToolInvocationContract
from tool_repository_contract import ToolRepositoryContract

from run_agentic.application.ports import ToolInvocationRepository, ToolRepository
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory
from run_agentic.infrastructure.in_memory_tool_repository import InMemoryToolRepository


class TestInMemoryToolRepository(ToolRepositoryContract):
    @pytest.fixture
    def repository(self) -> ToolRepository:
        return InMemoryToolRepository()


class TestInMemoryToolInvocations(ToolInvocationContract):
    @pytest.fixture
    def invocations(self) -> ToolInvocationRepository:
        return InMemoryExecutionHistory()

    @pytest.fixture
    def pinned(self) -> PinnedTool:
        return PinnedTool(uuid4())
