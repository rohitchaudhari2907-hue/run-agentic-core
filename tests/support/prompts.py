"""Builders for prompt registry tests."""

from datetime import UTC, datetime
from uuid import uuid4

from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.prompts import (
    Prompt,
    PromptConfig,
    PromptVariable,
    PromptVersion,
    VariableType,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
S = AgentLifecycleStatus

# A string that must never appear in logs or error responses (privacy tests).
TEMPLATE_SENTINEL = "TEMPLATE-SECRET-5c1d"
VALUE_SENTINEL = "VALUE-SECRET-9b2e"


def make_prompt_config(
    name: str = "Prompt",
    *,
    system: str = "You are a {{tone}} assistant.",
    variables: tuple[PromptVariable, ...] | None = None,
    **overrides: object,
) -> PromptConfig:
    if variables is None:
        variables = (PromptVariable("tone", VariableType.STRING, required=True),)
    return PromptConfig(
        display_name=name,
        description="d",
        system=system,
        variables=variables,
        **overrides,  # type: ignore[arg-type]
    )


def make_prompt(key: str = "prompt-one", **overrides: object) -> Prompt:
    values: dict[str, object] = {
        "prompt_id": uuid4(),
        "key": key,
        "created_at": NOW,
        "updated_at": NOW,
        "last_version_number": 1,
    }
    values.update(overrides)
    return Prompt(**values)  # type: ignore[arg-type]


def make_prompt_version(
    prompt: Prompt, number: int, status: AgentLifecycleStatus = S.DRAFT
) -> PromptVersion:
    return PromptVersion(
        version_id=uuid4(),
        prompt_id=prompt.prompt_id,
        number=number,
        status=status,
        config=make_prompt_config(f"V{number}"),
        created_at=NOW,
        updated_at=NOW,
    )
