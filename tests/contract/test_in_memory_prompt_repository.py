import pytest
from prompt_repository_contract import PromptRepositoryContract

from run_agentic.application.ports import PromptRepository
from run_agentic.infrastructure.in_memory_prompt_repository import InMemoryPromptRepository


class TestInMemoryPromptRepository(PromptRepositoryContract):
    @pytest.fixture
    def repository(self) -> PromptRepository:
        return InMemoryPromptRepository()
