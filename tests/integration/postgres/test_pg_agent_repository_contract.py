"""The shared AgentRepository contract, unchanged, against the PostgreSQL adapter.

Real PostgreSQL 17 (database ``run_agentic_test``, application role). The assertions live in
``tests/contract/agent_repository_contract.py`` and are the same ones the in-memory adapter passes.
"""

import pytest
from agent_repository_contract import AgentRepositoryContract

from run_agentic.application.ports import AgentRepository
from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository


class TestPostgresAgentRepository(AgentRepositoryContract):
    @pytest.fixture
    def repository(self, repository: PostgresAgentRepository) -> AgentRepository:
        return repository
