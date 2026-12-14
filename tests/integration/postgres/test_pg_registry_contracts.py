"""The shared prompt, tool and tool-invocation contracts against the PostgreSQL adapters.

Real PostgreSQL 17 (database ``run_agentic_test``, application role). The assertions live in
``tests/contract`` and are the same ones the in-memory adapters pass.
"""

from uuid import uuid4

import pytest
from prompt_repository_contract import PromptRepositoryContract
from support.pg_history import HistoryWithFixtures
from support.tools import NOW, make_tool, make_tool_version
from tool_invocation_contract import PinnedTool, ToolInvocationContract
from tool_repository_contract import ToolRepositoryContract

from run_agentic.application.ports import (
    PromptRepository,
    ToolInvocationRepository,
    ToolRepository,
)
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.prompt_repository import PostgresPromptRepository
from run_agentic.infrastructure.postgres.tool_repository import PostgresToolRepository


async def publish_tool(database: PostgresDatabase, key: str = "add-numbers") -> PinnedTool:
    """A stored, published tool version: what a dispatched call must name."""
    tools = PostgresToolRepository(database)
    tool = make_tool(key, tool_id=uuid4())
    version = make_tool_version(tool, 1)
    await tools.add_tool(tool, version)
    await tools.publish_version(tool.tool_id, 1, expected_revision=version.revision, now=NOW)
    return PinnedTool(version.version_id, 1, key)


class TestPostgresPromptRepository(PromptRepositoryContract):
    @pytest.fixture
    def repository(self, database: PostgresDatabase) -> PromptRepository:
        return PostgresPromptRepository(database)


class TestPostgresToolRepository(ToolRepositoryContract):
    @pytest.fixture
    def repository(self, database: PostgresDatabase) -> ToolRepository:
        return PostgresToolRepository(database)


class TestPostgresToolInvocations(ToolInvocationContract):
    @pytest.fixture
    def invocations(self, history: HistoryWithFixtures) -> ToolInvocationRepository:
        return history  # type: ignore[return-value]  # creates the parent agent and version

    @pytest.fixture
    async def pinned(self, database: PostgresDatabase) -> PinnedTool:
        return await publish_tool(database)
