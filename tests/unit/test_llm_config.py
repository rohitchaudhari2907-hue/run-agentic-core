"""Draft-save validation of ``llm`` runtime_config and the operator publish policy."""

from typing import Any

import pytest
from support.llm import SECONDARY, agent_config, policy, runtime_config

from run_agentic.application.llm_config import (
    RUNTIME_CONFIG_SCHEMA,
    micros_to_usd,
    parse_llm_config,
    usd_to_micros,
)
from run_agentic.domain.errors import InvalidAgentConfigurationError
from run_agentic.domain.json_types import freeze_json_object
from run_agentic.domain.llm import ModelRef
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter


def parse(**overrides: Any) -> Any:
    return parse_llm_config(freeze_json_object(runtime_config(**overrides)), policy())


def issues(raw: dict[str, Any], **policy_overrides: Any) -> list[tuple[tuple[str | int, ...], str]]:
    with pytest.raises(InvalidAgentConfigurationError) as info:
        parse_llm_config(freeze_json_object(raw), policy(**policy_overrides))
    return [(i.loc, i.type) for i in info.value.details]


def test_minimal_config_has_safe_defaults() -> None:
    config = parse()
    assert config.model == ModelRef("fake", "primary")
    assert config.fallbacks == ()
    assert config.strict_output
    assert config.max_attempts == 2
    assert config.max_cost_micros is None
    assert config.temperature is None
    assert config.routes == (config.model,)


def test_full_config() -> None:
    config = parse(
        fallbacks=[{"provider": "fake2", "name": "secondary"}],
        structured_output="validated",
        generation={"max_output_tokens": 50, "temperature": 0},
        limits={"max_attempts": 3, "max_cost_usd": "0.010000"},
    )
    assert config.fallbacks == (SECONDARY,)
    assert not config.strict_output
    assert config.temperature == 0.0
    assert config.max_attempts == 3
    assert config.max_cost_micros == 10_000


def test_operator_caps_clamp_and_reject() -> None:
    capped = parse_llm_config(freeze_json_object(runtime_config()), policy(max_attempts=1))
    assert capped.max_attempts == 1
    assert (("generation", "max_output_tokens"), "limit") in issues(
        runtime_config(generation={"max_output_tokens": 101}), max_output_tokens=100
    )
    assert (("limits", "max_cost_usd"), "limit") in issues(
        runtime_config(limits={"max_cost_usd": "1"}), max_cost_micros=500_000
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"llm_config_version": 2}, (("llm_config_version",), "invalid")),
        ({"model": {"provider": "nope", "name": "m"}}, (("model", "provider"), "unsupported")),
        ({"model": {"provider": "fake", "name": "bad name"}}, (("model", "name"), "invalid")),
        (
            {"model": {"provider": "fake", "name": "m", "api_key": "x"}},
            (("model",), "extra_forbidden"),
        ),
        ({"instructions": "   "}, (("instructions",), "invalid")),
        ({"instructions": "x" * 8001}, (("instructions",), "limit")),
        ({"structured_output": "loose"}, (("structured_output",), "invalid")),
        ({"generation": {"max_output_tokens": 0}}, (("generation", "max_output_tokens"), "limit")),
        (
            {"generation": {"max_output_tokens": True}},
            (("generation", "max_output_tokens"), "type_error"),
        ),
        ({"generation": {}}, (("generation", "max_output_tokens"), "missing")),
        (
            {"generation": {"max_output_tokens": 5, "temperature": 3}},
            (("generation", "temperature"), "invalid"),
        ),
        ({"limits": {"max_attempts": 4}}, (("limits", "max_attempts"), "limit")),
        ({"limits": {"max_cost_usd": 1}}, (("limits", "max_cost_usd"), "invalid")),
        ({"limits": {"max_cost_usd": "0"}}, (("limits", "max_cost_usd"), "invalid")),
        ({"limits": {"max_cost_usd": "0.0000001"}}, (("limits", "max_cost_usd"), "invalid")),
        ({"fallbacks": [{"provider": "fake", "name": "primary"}]}, (("fallbacks",), "duplicate")),
        (
            {"fallbacks": [{"provider": "fake", "name": f"m{i}"} for i in range(3)]},
            (("fallbacks",), "limit"),
        ),
        ({"unexpected": 1}, ((), "extra_forbidden")),
    ],
)
def test_invalid_configs_are_rejected_with_sanitised_locations(
    overrides: dict[str, Any], expected: tuple[tuple[str | int, ...], str]
) -> None:
    assert expected in issues(runtime_config(**overrides))


def test_missing_required_fields_are_all_reported() -> None:
    found = issues({"llm_config_version": 1})
    assert ((("model",), "missing")) in found
    assert ((("instructions",), "invalid")) in found
    assert ((("generation",), "missing")) in found


@pytest.mark.parametrize(
    "secret",
    [
        "use key sk-proj-ABCDEFGHIJKLMNOPQRSTUV",
        "aws AKIAABCDEFGHIJKLMNOP here",
        "-----BEGIN RSA PRIVATE KEY-----",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345",
    ],
)
def test_credentials_in_instructions_are_refused_without_echoing_them(secret: str) -> None:
    with pytest.raises(InvalidAgentConfigurationError) as info:
        parse(instructions=secret)
    assert [(i.loc, i.type) for i in info.value.details] == [
        (("instructions",), "credential_detected")
    ]
    assert secret not in repr(info.value.details) + info.value.message


def test_publish_policy() -> None:
    config = agent_config(fallbacks=[{"provider": "fake2", "name": "secondary"}])
    strict = policy(enabled_providers=frozenset({"fake"}), allowed_models=frozenset())
    assert [(i.loc, i.type) for i in strict.publish_issues(config)] == [
        (("model", "name"), "not_allowed"),
        (("fallbacks", 0, "provider"), "not_enabled"),
        (("fallbacks",), "disabled"),
    ]
    open_policy = policy(fallback_enabled=True)
    assert open_policy.publish_issues(config) == []
    assert (
        policy(
            allowed_models=frozenset({"fake:primary", "fake2:secondary"}), fallback_enabled=True
        ).publish_issues(config)
        == []
    )


def test_budget_is_the_stricter_of_agent_and_operator() -> None:
    config = agent_config(limits={"max_cost_usd": "0.5"})
    assert policy().budget_micros(config) == 500_000
    assert policy(max_cost_micros=100_000).budget_micros(config) == 100_000
    assert policy().budget_micros(agent_config()) is None


def test_policy_rejects_invalid_values() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        policy(max_attempts=4)
    with pytest.raises(ValueError, match="min_attempt_seconds"):
        policy(min_attempt_seconds=-1)


def test_usd_conversion_is_exact() -> None:
    assert usd_to_micros("0.000001") == 1
    assert usd_to_micros("12.5") == 12_500_000
    assert micros_to_usd(107) == "0.000107"
    for bad in ("1e3", "-1", "1.1234567", ""):
        with pytest.raises(ValueError):  # noqa: PT011
            usd_to_micros(bad)


def test_published_runtime_config_schema_is_a_valid_restricted_schema() -> None:
    compiled = JsonSchemaValidatorAdapter().compile_schema(
        freeze_json_object(RUNTIME_CONFIG_SCHEMA)
    )
    assert compiled.validate(freeze_json_object(runtime_config())) == ()
