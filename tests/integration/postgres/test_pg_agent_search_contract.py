"""The search/sort/paging contract against PostgreSQL (real database, application role)."""

import pytest
from agent_search_contract import AgentSearchContract

from run_agentic.application.ports import AgentRepository
from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository


class TestPostgresAgentSearch(AgentSearchContract):
    @pytest.fixture
    def repository(self, repository: PostgresAgentRepository) -> AgentRepository:
        return repository
