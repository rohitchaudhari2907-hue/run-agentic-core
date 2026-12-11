"""Memory-backed run of the search/sort/paging contract."""

import pytest
from agent_search_contract import AgentSearchContract

from run_agentic.application.ports import AgentRepository
from run_agentic.infrastructure.in_memory_agent_repository import InMemoryAgentRepository


class TestInMemoryAgentSearch(AgentSearchContract):
    @pytest.fixture
    def repository(self) -> AgentRepository:
        return InMemoryAgentRepository()
