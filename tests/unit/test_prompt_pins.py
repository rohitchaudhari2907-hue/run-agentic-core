"""PromptPinService and the llm prompt-reference parsing (M5 Phase 2)."""

from typing import Any

import pytest
from support.llm import PRIMARY, agent_config, policy, runtime_config
from support.prompts import VALUE_SENTINEL, make_prompt, make_prompt_config

from run_agentic.application.llm_config import parse_llm_config
from run_agentic.application.prompt_pins import PromptPinService
from run_agentic.domain.errors import (
    InvalidAgentConfigurationError,
    PromptPinUnresolvableError,
    PromptRegistryUnavailableError,
)
from run_agentic.domain.json_types import freeze_json_object
from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.llm import LlmRequest
from run_agentic.domain.prompts import (
    PromptRef,
    PromptVariable,
    PromptVersion,
    VariableType,
    input_variable_names,
    system_variable_names,
)
from run_agentic.infrastructure.in_memory_prompt_repository import InMemoryPromptRepository

S = AgentLifecycleStatus


async def seeded(
    status: S = S.PUBLISHED, **config: Any
) -> tuple[PromptPinService, InMemoryPromptRepository]:
    repository = InMemoryPromptRepository()
    prompt = make_prompt("pin-me")
    from uuid import uuid4

    version = PromptVersion(
        version_id=uuid4(),
        prompt_id=prompt.prompt_id,
        number=1,
        status=status,
        config=make_prompt_config("P", **config),
        created_at=prompt.created_at,
        updated_at=prompt.updated_at,
    )
    await repository.add_prompt(prompt, version)
    return PromptPinService(repository, max_rendered_chars=200), repository


def pin(**variables: Any) -> PromptRef:
    return PromptRef("pin-me", 1, variables)


async def test_an_eligible_pin_has_no_issues_and_renders_the_system_text() -> None:
    service, _ = await seeded()
    assert await service.new_pin_issues(pin(tone="calm"), {}) == []
    assert (await service.render_pinned(pin(tone="calm"), {})).system == "You are a calm assistant."


@pytest.mark.parametrize(
    ("status", "kind"),
    [(S.DRAFT, "not_published"), (S.ARCHIVED, "archived")],
)
async def test_only_published_versions_can_be_newly_pinned(status: S, kind: str) -> None:
    service, _ = await seeded(status)
    issues = await service.new_pin_issues(pin(tone="x"), {})
    assert [(i.loc, i.type) for i in issues] == [(("prompt", "version"), kind)]


async def test_unknown_key_and_version_are_distinct_issues() -> None:
    service, _ = await seeded()
    key = await service.new_pin_issues(PromptRef("other-key", 1), {})
    version = await service.new_pin_issues(PromptRef("pin-me", 5), {})
    assert [(i.loc, i.type) for i in key] == [(("prompt", "key"), "not_found")]
    assert [(i.loc, i.type) for i in version] == [(("prompt", "version"), "not_found")]


async def test_issues_never_contain_constant_values() -> None:
    service, _ = await seeded()
    issues = await service.new_pin_issues(pin(tone=VALUE_SENTINEL * 20, bogus=VALUE_SENTINEL), {})
    assert issues
    assert VALUE_SENTINEL not in repr(issues)


async def test_an_archived_version_still_renders_for_execution() -> None:
    service, _ = await seeded(S.ARCHIVED)
    assert (await service.render_pinned(pin(tone="calm"), {})).system == "You are a calm assistant."


@pytest.mark.parametrize("ref", [PromptRef("nope", 1), PromptRef("pin-me", 9)])
async def test_a_missing_pin_is_unresolvable_at_execution(ref: PromptRef) -> None:
    service, _ = await seeded()
    with pytest.raises(PromptPinUnresolvableError):
        await service.render_pinned(ref, {})


async def test_a_draft_pin_is_unresolvable_at_execution() -> None:
    service, _ = await seeded(S.DRAFT)
    with pytest.raises(PromptPinUnresolvableError):
        await service.render_pinned(pin(tone="x"), {})


async def test_without_a_repository_every_operation_is_unavailable() -> None:
    service = PromptPinService(None)
    with pytest.raises(PromptRegistryUnavailableError):
        await service.new_pin_issues(pin(), {})
    with pytest.raises(PromptRegistryUnavailableError):
        await service.render_pinned(pin(), {})


# --- parse_llm_config -----------------------------------------------------------------------


def prompt_config(**ref: Any) -> dict[str, Any]:
    config = runtime_config(prompt={"key": "pin-me", "version": 1, "variables": {"tone": "x"}})
    del config["instructions"]
    config["prompt"].update(ref)
    return config


def test_a_prompt_reference_parses_and_leaves_instructions_empty() -> None:
    parsed = parse_llm_config(freeze_json_object(prompt_config()), policy())
    assert parsed.prompt == PromptRef("pin-me", 1, {"tone": "x"})
    assert parsed.instructions == ""


def test_inline_configs_carry_no_prompt() -> None:
    assert agent_config().prompt is None


def test_both_sources_or_neither_are_rejected() -> None:
    both = {**prompt_config(), "instructions": "inline"}
    with pytest.raises(InvalidAgentConfigurationError):
        parse_llm_config(freeze_json_object(both), policy())
    neither = prompt_config()
    del neither["prompt"]
    with pytest.raises(InvalidAgentConfigurationError):
        parse_llm_config(freeze_json_object(neither), policy())


def test_too_many_constants_are_rejected() -> None:
    many = {f"v{i}": "x" for i in range(33)}
    with pytest.raises(InvalidAgentConfigurationError):
        parse_llm_config(freeze_json_object(prompt_config(variables=many)), policy())


def test_nul_and_non_scalar_constants_are_rejected() -> None:
    for bad in ("a\x00b", ["x"], {"a": 1}):
        with pytest.raises(InvalidAgentConfigurationError):
            parse_llm_config(freeze_json_object(prompt_config(variables={"tone": bad})), policy())


# --- Phase 3: user templates -----------------------------------------------------------------


def test_variable_sources_are_split_by_template() -> None:
    config = make_prompt_config(
        "P",
        system="{{tone}}",
        user_template="{{question}} {{tone}}",
        variables=tuple(PromptVariable(n, VariableType.STRING) for n in ("tone", "question")),
    )
    assert system_variable_names(config) == {"tone"}
    assert input_variable_names(config) == ("question",)


def test_the_user_message_is_the_input_json_only_when_user_text_is_absent() -> None:
    def request(user_text: str | None) -> LlmRequest:
        return LlmRequest(PRIMARY, "s", {"q": "é"}, {}, False, 1, None, 1.0, user_text)

    assert request(None).user_message() == '{"q": "é"}'
    assert request("").user_message() == ""
    assert request("hello").user_message() == "hello"
