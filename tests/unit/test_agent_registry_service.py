import asyncio
from typing import Any
from uuid import uuid4

import pytest
from support.handlers import ALL
from support.wiring import (
    Stack,
    build_stack,
    config_input,
    mock_command,
    python_command,
)

from run_agentic.application.agent_registry import AgentRegistryService, RegisterAgentCommand
from run_agentic.domain.agent_registry import AgentLifecycleStatus, AgentQuery, AgentRole
from run_agentic.domain.errors import (
    AgentArchivedError,
    AgentKeyConflictError,
    AgentNotFoundError,
    AgentVersionNotFoundError,
    DraftAlreadyExistsError,
    HandlerNotRegisteredError,
    InvalidAgentConfigurationError,
    InvalidStateTransitionError,
    UnsupportedRoleError,
    UnsupportedRuntimeError,
    VersionConflictError,
    VersionImmutableError,
)
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter

S = AgentLifecycleStatus


@pytest.fixture
def stack() -> Stack:
    return build_stack()


# --- registration -------------------------------------------------------------------------------


async def test_register_creates_agent_and_draft_version_one(stack: Stack) -> None:
    snapshot = await stack.registry.register(python_command())
    agent, (version,) = snapshot.agent, snapshot.versions
    assert (agent.key, agent.runtime_type, agent.role) == (
        "echo-agent",
        "python",
        AgentRole.STANDALONE,
    )
    assert (agent.revision, agent.last_version_number) == (1, 1)
    assert (version.number, version.status, version.revision) == (1, S.DRAFT, 1)
    assert version.agent_id == agent.agent_id != version.version_id
    assert version.config.runtime_config == {"handler": "echo"}
    summary = await stack.registry.get_agent(agent.agent_id)
    assert (summary.status, summary.default_version, summary.latest_version) == (S.DRAFT, None, 1)


async def test_duplicate_key_is_a_conflict_and_stores_nothing(stack: Stack) -> None:
    await stack.registry.register(python_command("same-key"))
    with pytest.raises(AgentKeyConflictError):
        await stack.registry.register(mock_command("same-key"))
    assert (await stack.registry.list_agents(AgentQuery())).total == 1


async def test_unsupported_runtime_rejected(stack: Stack) -> None:
    command = RegisterAgentCommand("llm-agent", "openai", AgentRole.STANDALONE, config_input())
    with pytest.raises(UnsupportedRuntimeError):
        await stack.registry.register(command)
    assert (await stack.registry.list_agents(AgentQuery())).total == 0


@pytest.mark.parametrize("role", [AgentRole.SUPERVISOR, AgentRole.SPECIALIST])
async def test_a_service_may_restrict_the_supported_roles(stack: Stack, role: AgentRole) -> None:
    restricted = AgentRegistryService(
        stack.repository,
        stack.factory,
        JsonSchemaValidatorAdapter(),
        max_timeout_seconds=5.0,
        supported_roles=frozenset({AgentRole.STANDALONE}),
    )
    command = RegisterAgentCommand("role-agent", "python", role, config_input())
    with pytest.raises(UnsupportedRoleError) as info:
        await restricted.register(command)
    assert info.value.code == "UNSUPPORTED_ROLE"
    assert restricted.supported_roles == (AgentRole.STANDALONE,)
    assert set(stack.registry.supported_roles) == set(AgentRole)


async def test_unregistered_handler_rejected_with_prefixed_location(stack: Stack) -> None:
    with pytest.raises(HandlerNotRegisteredError) as info:
        await stack.registry.register(python_command(runtime_config={"handler": "missing"}))
    assert info.value.details[0].loc == ("runtime_config", "handler")


@pytest.mark.parametrize("field", ["input_schema", "output_schema"])
async def test_invalid_schemas_rejected_with_field_location(stack: Stack, field: str) -> None:
    schema = {"type": "object", "properties": {"a": {"$ref": "http://evil.example/s"}}}
    with pytest.raises(InvalidAgentConfigurationError) as info:
        await stack.registry.register(python_command(**{field: schema}))
    assert info.value.details[0].loc[0] == field
    assert "evil.example" not in repr(info.value.details)


async def test_invalid_basic_fields_rejected(stack: Stack) -> None:
    with pytest.raises(InvalidAgentConfigurationError):
        await stack.registry.register(python_command("Bad Key"))
    with pytest.raises(InvalidAgentConfigurationError):
        await stack.registry.register(python_command(name=" "))
    with pytest.raises(InvalidAgentConfigurationError, match="invalid"):
        await stack.registry.register(python_command(timeout_seconds=999))


async def test_registered_config_is_detached_from_caller_data(stack: Stack) -> None:
    schema: dict[str, Any] = {"type": "object", "properties": {"a": {"type": "string"}}}
    snapshot = await stack.registry.register(python_command(input_schema=schema))
    schema["properties"]["a"]["type"] = "number"
    stored = (await stack.registry.get_version(snapshot.agent.agent_id, 1)).config
    assert stored.input_schema["properties"]["a"]["type"] == "string"  # type: ignore[index]


# --- drafts, publication, archival ----------------------------------------------------------------


async def _registered(stack: Stack):
    snapshot = await stack.registry.register(python_command())
    return snapshot.agent, snapshot.versions[0]


async def test_update_draft_changes_config_and_bumps_revision(stack: Stack) -> None:
    agent, v1 = await _registered(stack)
    updated = await stack.registry.update_draft(
        agent.agent_id,
        1,
        expected_revision=v1.revision,
        config=config_input("Renamed", runtime_config={"handler": "shout"}),
    )
    assert updated.config.display_name == "Renamed"
    assert updated.revision == v1.revision + 1
    assert updated.config.runtime_config == {"handler": "shout"}


async def test_update_is_validated_and_stale_revisions_rejected(stack: Stack) -> None:
    agent, v1 = await _registered(stack)
    with pytest.raises(HandlerNotRegisteredError):
        await stack.registry.update_draft(
            agent.agent_id,
            1,
            expected_revision=v1.revision,
            config=config_input(runtime_config={"handler": "nope"}),
        )
    await stack.registry.update_draft(
        agent.agent_id, 1, expected_revision=v1.revision, config=config_input("One")
    )
    with pytest.raises(VersionConflictError):
        await stack.registry.update_draft(
            agent.agent_id, 1, expected_revision=v1.revision, config=config_input("Stale")
        )
    assert (await stack.registry.get_version(agent.agent_id, 1)).config.display_name == "One"


async def test_missing_agent_and_version(stack: Stack) -> None:
    with pytest.raises(AgentNotFoundError):
        await stack.registry.get_agent(uuid4())
    with pytest.raises(AgentNotFoundError):
        await stack.registry.list_versions(uuid4())
    agent, _ = await _registered(stack)
    with pytest.raises(AgentVersionNotFoundError):
        await stack.registry.get_version(agent.agent_id, 7)
    with pytest.raises(AgentVersionNotFoundError):
        await stack.registry.publish(agent.agent_id, 7, expected_revision=1)
    with pytest.raises(AgentVersionNotFoundError):
        await stack.registry.create_draft(agent.agent_id, expected_agent_revision=1, base_version=7)


async def test_publish_makes_version_immutable_and_changes_require_new_draft(
    stack: Stack,
) -> None:
    agent, v1 = await _registered(stack)
    published = await stack.registry.publish(agent.agent_id, 1, expected_revision=v1.revision)
    assert published.status is S.PUBLISHED
    with pytest.raises(VersionImmutableError):
        await stack.registry.update_draft(
            agent.agent_id, 1, expected_revision=published.revision, config=config_input("X")
        )
    with pytest.raises(InvalidStateTransitionError):
        await stack.registry.publish(agent.agent_id, 1, expected_revision=published.revision)
    summary = await stack.registry.get_agent(agent.agent_id)
    assert (summary.status, summary.default_version) == (S.PUBLISHED, 1)

    draft = await stack.registry.create_draft(
        agent.agent_id, expected_agent_revision=summary.agent.revision
    )
    assert draft.number == 2
    assert draft.config == published.config  # copied from the latest version
    assert (await stack.registry.get_version(agent.agent_id, 1)).status is S.PUBLISHED


async def test_create_draft_rules(stack: Stack) -> None:
    agent, v1 = await _registered(stack)
    with pytest.raises(DraftAlreadyExistsError):
        await stack.registry.create_draft(agent.agent_id, expected_agent_revision=1)
    await stack.registry.publish(agent.agent_id, 1, expected_revision=v1.revision)
    with pytest.raises(VersionConflictError):
        await stack.registry.create_draft(agent.agent_id, expected_agent_revision=1)  # stale
    current = await stack.registry.get_agent(agent.agent_id)
    draft = await stack.registry.create_draft(
        agent.agent_id, expected_agent_revision=current.agent.revision, base_version=1
    )
    assert draft.number == 2


async def test_publish_revalidates_the_configuration(stack: Stack) -> None:
    agent, v1 = await _registered(stack)
    # A registry whose handler allowlist no longer contains the handler must refuse to publish.
    reduced = build_stack(handlers={"shout": ALL["shout"]}, repository=stack.repository)
    with pytest.raises(HandlerNotRegisteredError):
        await reduced.registry.publish(agent.agent_id, 1, expected_revision=v1.revision)
    assert (await stack.registry.get_version(agent.agent_id, 1)).status is S.DRAFT


async def test_archived_agent_accepts_no_changes(stack: Stack) -> None:
    agent, v1 = await _registered(stack)
    await stack.registry.publish(agent.agent_id, 1, expected_revision=v1.revision)
    current = await stack.registry.get_agent(agent.agent_id)
    archived = await stack.registry.archive_agent(
        agent.agent_id, expected_agent_revision=current.agent.revision
    )
    assert archived.agent.is_archived
    assert {v.status for v in archived.versions} == {S.ARCHIVED}
    revision = archived.agent.revision
    with pytest.raises(AgentArchivedError):
        await stack.registry.create_draft(agent.agent_id, expected_agent_revision=revision)
    with pytest.raises(AgentArchivedError):
        await stack.registry.update_draft(
            agent.agent_id, 1, expected_revision=1, config=config_input()
        )
    with pytest.raises(AgentArchivedError):
        await stack.registry.publish(agent.agent_id, 1, expected_revision=1)
    with pytest.raises(AgentArchivedError):
        await stack.registry.archive_agent(agent.agent_id, expected_agent_revision=revision)
    assert (await stack.registry.get_agent(agent.agent_id)).status is S.ARCHIVED


async def test_archive_version_keeps_it_readable(stack: Stack) -> None:
    agent, v1 = await _registered(stack)
    archived = await stack.registry.archive_version(
        agent.agent_id, 1, expected_revision=v1.revision
    )
    assert archived.status is S.ARCHIVED
    assert (await stack.registry.list_versions(agent.agent_id))[0].status is S.ARCHIVED


async def test_search_and_listing(stack: Stack) -> None:
    await stack.registry.register(python_command("alpha-agent", name="Alpha helper"))
    await stack.registry.register(mock_command("beta-agent", name="Beta"))
    assert (await stack.registry.list_agents(AgentQuery(text="helper"))).total == 1
    page = await stack.registry.list_agents(AgentQuery(runtime_type="mock"))
    assert [s.agent.key for s in page.items] == ["beta-agent"]
    assert (await stack.registry.list_agents(AgentQuery(limit=1, offset=1))).items[
        0
    ].agent.key == "beta-agent"


async def test_concurrent_publish_of_same_draft_has_one_winner(stack: Stack) -> None:
    agent, v1 = await _registered(stack)
    results = await asyncio.gather(
        *(
            stack.registry.publish(agent.agent_id, 1, expected_revision=v1.revision)
            for _ in range(10)
        ),
        return_exceptions=True,
    )
    assert sum(not isinstance(r, BaseException) for r in results) == 1
    assert all(
        isinstance(r, VersionConflictError | InvalidStateTransitionError)
        for r in results
        if isinstance(r, BaseException)
    )
