import pytest
from agent_repository_contract import AgentRepositoryContract

from run_agentic.application.ports import AgentRepository
from run_agentic.infrastructure.in_memory_agent_repository import InMemoryAgentRepository


class TestInMemoryAgentRepository(AgentRepositoryContract):
    @pytest.fixture
    def repository(self) -> AgentRepository:
        return InMemoryAgentRepository()
