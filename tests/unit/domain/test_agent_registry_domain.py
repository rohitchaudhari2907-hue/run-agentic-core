import dataclasses
from datetime import datetime, timedelta, timezone

import pytest
from support.builders import NOW, make_agent, make_config, make_version

from run_agentic.domain.agent_registry import (
    AgentLifecycleStatus,
    AgentQuery,
    AgentRole,
    AgentSnapshot,
    ExecutionConfig,
    derive_status,
    query_summaries,
    select_executable_version,
    summarize,
)
from run_agentic.domain.agents import AgentInput, AgentResult
from run_agentic.domain.errors import (
    AgentNotExecutableError,
    AgentVersionNotFoundError,
    InvalidAgentConfigurationError,
    InvalidQueryError,
    InvalidStateTransitionError,
    VersionImmutableError,
    VersionNotExecutableError,
)

S = AgentLifecycleStatus


# --- configuration ----------------------------------------------------------------------


def test_config_is_deeply_immutable_and_detached_from_source() -> None:
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    config = make_config(input_schema=schema)
    schema["properties"]["a"]["type"] = "number"  # type: ignore[index]
    assert config.input_schema["properties"]["a"]["type"] == "string"  # type: ignore[index]
    with pytest.raises(TypeError):
        config.input_schema["properties"]["a"]["type"] = "x"  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        config.display_name = "x"  # type: ignore[misc]


@pytest.mark.parametrize(
    "overrides",
    [
        {"display_name": "  "},
        {"display_name": "x" * 101},
        {"description": "x" * 1001},
        {"input_schema": {"a": float("nan")}},
        {"runtime_config": {1: "a"}},
    ],
)
def test_invalid_config_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(InvalidAgentConfigurationError) as info:
        make_config(**overrides)
    assert info.value.details


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "5"])
def test_invalid_timeout_rejected(timeout: object) -> None:
    with pytest.raises(InvalidAgentConfigurationError):
        ExecutionConfig(timeout_seconds=timeout)  # type: ignore[arg-type]


@pytest.mark.parametrize("key", ["A", "a", "1abc", "has space", "x" * 64, "under_score", ""])
def test_invalid_agent_key_rejected(key: str) -> None:
    with pytest.raises(InvalidAgentConfigurationError):
        make_agent(key=key)


def test_agent_requires_utc_timestamps() -> None:
    with pytest.raises(ValueError, match="UTC"):
        make_agent(created_at=datetime(2026, 1, 1))  # naive
    with pytest.raises(ValueError, match="UTC"):
        make_agent(updated_at=datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=2))))


# --- lifecycle --------------------------------------------------------------------------


def test_valid_transitions_and_timestamps() -> None:
    agent = make_agent()
    draft = make_version(agent, 1)
    later = NOW + timedelta(seconds=5)
    published = draft.transition(S.PUBLISHED, later)
    assert published.status is S.PUBLISHED
    assert published.published_at == later
    assert published.revision == draft.revision + 1
    archived = published.transition(S.ARCHIVED, later)
    assert archived.archived_at == later
    assert draft.status is S.DRAFT  # original untouched
    assert make_version(agent, 2).transition(S.ARCHIVED, later).status is S.ARCHIVED


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (S.DRAFT, S.DRAFT),
        (S.PUBLISHED, S.DRAFT),
        (S.PUBLISHED, S.PUBLISHED),
        (S.ARCHIVED, S.DRAFT),
        (S.ARCHIVED, S.PUBLISHED),
        (S.ARCHIVED, S.ARCHIVED),
    ],
)
def test_invalid_transitions(source: S, target: S) -> None:
    version = make_version(make_agent(), 1, source)
    with pytest.raises(InvalidStateTransitionError):
        version.transition(target, NOW)


@pytest.mark.parametrize("status", [S.PUBLISHED, S.ARCHIVED])
def test_only_drafts_accept_config_changes(status: S) -> None:
    version = make_version(make_agent(), 1, status)
    with pytest.raises(VersionImmutableError):
        version.with_config(make_config("New"), NOW)


def test_draft_config_update_bumps_revision() -> None:
    draft = make_version(make_agent(), 1)
    updated = draft.with_config(make_config("New"), NOW)
    assert updated.revision == draft.revision + 1
    assert updated.config.display_name == "New"


def test_definition_projection_uses_version_number_not_framework_version() -> None:
    agent = make_agent()
    definition = make_version(agent, 3).definition()
    assert definition.id == str(agent.agent_id)
    assert definition.version == "3"


# --- version selection ------------------------------------------------------------------


def test_default_is_highest_published_with_fallback() -> None:
    agent = make_agent()
    v1, v2, v3 = (
        make_version(agent, 1, S.PUBLISHED),
        make_version(agent, 2, S.PUBLISHED),
        make_version(agent, 3, S.DRAFT),
    )
    assert select_executable_version(agent, [v1, v2, v3]).number == 2
    archived_v2 = v2.transition(S.ARCHIVED, NOW)
    assert select_executable_version(agent, [v1, archived_v2, v3]).number == 1


def test_explicit_version_rules() -> None:
    agent = make_agent()
    published = make_version(agent, 1, S.PUBLISHED)
    draft = make_version(agent, 2, S.DRAFT)
    archived = make_version(agent, 3, S.ARCHIVED)
    versions = [published, draft, archived]
    assert select_executable_version(agent, versions, 1) is published
    with pytest.raises(VersionNotExecutableError):
        select_executable_version(agent, versions, 2)
    with pytest.raises(VersionNotExecutableError):
        select_executable_version(agent, versions, 3)
    with pytest.raises(AgentVersionNotFoundError):
        select_executable_version(agent, versions, 9)


def test_no_published_or_archived_agent_is_not_executable() -> None:
    agent = make_agent()
    with pytest.raises(AgentNotExecutableError):
        select_executable_version(agent, [make_version(agent, 1)])
    archived_agent = dataclasses.replace(agent, archived_at=NOW)
    with pytest.raises(AgentNotExecutableError):
        select_executable_version(archived_agent, [make_version(agent, 1, S.PUBLISHED)])
    with pytest.raises(AgentNotExecutableError):
        select_executable_version(archived_agent, [make_version(agent, 1, S.PUBLISHED)], 1)


# --- summaries and queries --------------------------------------------------------------


def test_derived_status_and_summary() -> None:
    agent = make_agent()
    draft = make_version(agent, 1)
    assert derive_status(agent, [draft]) is S.DRAFT
    published = make_version(agent, 1, S.PUBLISHED)
    assert derive_status(agent, [published]) is S.PUBLISHED
    summary = summarize(AgentSnapshot(agent, (published, make_version(agent, 2))))
    assert (summary.default_version, summary.latest_version) == (1, 2)
    assert summary.display_name == "V1"
    archived = dataclasses.replace(agent, archived_at=NOW)
    assert summarize(AgentSnapshot(archived, (published,))).status is S.ARCHIVED
    assert summarize(AgentSnapshot(archived, (published,))).default_version is None


@pytest.mark.parametrize(
    "kwargs",
    [{"sort": "name"}, {"limit": 0}, {"limit": 101}, {"offset": -1}, {"sort": "key; drop"}],
)
def test_query_validation(kwargs: dict[str, object]) -> None:
    with pytest.raises(InvalidQueryError):
        AgentQuery(**kwargs)  # type: ignore[arg-type]


def _summaries(count: int) -> list:
    out = []
    for index in range(count):
        agent = make_agent(f"agent-{index:02d}", created_at=NOW + timedelta(seconds=index // 2))
        out.append(summarize(AgentSnapshot(agent, (make_version(agent, 1),))))
    return out


def test_pagination_is_deterministic_with_tiebreaker() -> None:
    items = _summaries(7)
    query = AgentQuery(sort="-created_at", limit=3)  # pairs share created_at
    first = query_summaries(items, query)
    again = query_summaries(list(reversed(items)), query)
    assert first == again
    assert first.total == 7
    seen = [
        s.agent.key
        for off in (0, 3, 6)
        for s in query_summaries(items, AgentQuery(sort="-created_at", limit=3, offset=off)).items
    ]
    assert len(seen) == len(set(seen)) == 7


def test_search_and_filters() -> None:
    items = _summaries(3)
    assert query_summaries(items, AgentQuery(text="AGENT-01")).total == 1
    assert query_summaries(items, AgentQuery(text="v1")).total == 3
    assert query_summaries(items, AgentQuery(key="agent-02")).total == 1
    assert query_summaries(items, AgentQuery(status=S.PUBLISHED)).total == 0
    assert query_summaries(items, AgentQuery(role=AgentRole.SUPERVISOR)).total == 0
    assert query_summaries(items, AgentQuery(runtime_type="python")).total == 0


# --- legacy/structured M1 contract invariants ---------------------------------------------


def test_agent_input_requires_exactly_one_representation() -> None:
    assert AgentInput("hi").message == "hi"
    assert AgentInput(data={"a": [1]}).data == {"a": (1,)}
    with pytest.raises(ValueError, match="exactly one"):
        AgentInput()
    with pytest.raises(ValueError, match="exactly one"):
        AgentInput("hi", {"a": 1})


def test_agent_result_requires_exactly_one_representation() -> None:
    assert AgentResult(output="x").data is None
    assert AgentResult(data={"a": 1}).output is None
    with pytest.raises(ValueError, match="exactly one"):
        AgentResult()
    with pytest.raises(ValueError, match="exactly one"):
        AgentResult(output="x", data={})


def test_structured_data_is_frozen_and_detached() -> None:
    source = {"a": {"b": 1}}
    data_input = AgentInput(data=source)
    source["a"]["b"] = 2
    assert data_input.data["a"]["b"] == 1  # type: ignore[index]
    with pytest.raises(TypeError):
        data_input.data["a"]["b"] = 3  # type: ignore[index]


@pytest.mark.parametrize("runtime_type", ["", "Python", "a b", "x" * 40, "1abc"])
def test_invalid_runtime_type_identifier_rejected(runtime_type: str) -> None:
    with pytest.raises(InvalidAgentConfigurationError):
        make_agent(runtime_type=runtime_type)
