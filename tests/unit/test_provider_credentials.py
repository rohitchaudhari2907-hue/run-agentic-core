"""Provider credentials: kept out of Settings, never echoed, masked in logs; lazy adapter wiring."""

import logging
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from run_agentic.api.container import build_llm_client, build_llm_gateway
from run_agentic.core.config import ProviderCredentials, Settings
from run_agentic.core.logging import configure_logging

KEY = "test-not-a-credential-4f7a"


def credentials(**env: str) -> ProviderCredentials:
    return ProviderCredentials(_env_file=None, **env)  # type: ignore[call-arg]


def test_the_key_comes_from_the_environment_as_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", f"  {KEY}\n")
    loaded = credentials()
    assert loaded.openai_api_key is not None
    assert loaded.openai_api_key.get_secret_value() == KEY  # surrounding whitespace is dropped
    assert loaded.secret_values() == (KEY,)
    assert KEY not in repr(loaded) + str(loaded) + repr(loaded.model_dump())


@pytest.mark.parametrize("value", [None, ""])
def test_a_missing_or_empty_key_is_simply_not_configured(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if value is not None:
        monkeypatch.setenv("OPENAI_API_KEY", value)  # an empty placeholder, as in .env.example
    loaded = credentials()
    assert loaded.openai_api_key is None
    assert loaded.secret_values() == ()


@pytest.mark.parametrize(
    "bad", ["has space", "tab\tinside", "line\nbreak", "café-key", "x" * 513, "ctrl\x07char"]
)
def test_an_implausible_key_is_refused_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", bad)
    with pytest.raises(ValidationError) as info:
        credentials()
    assert bad not in str(info.value) + repr(info.value.errors())
    assert "OPENAI_API_KEY" in str(info.value) or "openai_api_key" in str(info.value)


def test_settings_do_not_carry_provider_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    settings = Settings(_env_file=None)
    assert "openai_api_key" not in Settings.model_fields
    assert KEY not in repr(settings) + str(settings.model_dump())
    assert settings.secret_values() == ()


def test_log_output_masks_extra_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(Settings(_env_file=None, log_format="console"), (KEY,))
    logging.getLogger("run_agentic.test").warning("provider said no for key %s", KEY)
    out = capsys.readouterr().out
    assert KEY not in out
    assert "[REDACTED]" in out


def test_a_missing_sdk_is_a_clear_startup_error_not_a_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "run_agentic.infrastructure.llm.openai_responses", None)
    with pytest.raises(ValueError, match="'openai' extra is not installed") as info:
        build_llm_client("openai", Settings(_env_file=None, llm_providers="openai"))
    assert info.value.__cause__ is None


def test_an_unknown_provider_adapter_is_not_available() -> None:
    with pytest.raises(ValueError, match="not available in this build"):
        build_llm_client("nope", Settings(_env_file=None))


def test_the_openai_provider_is_built_lazily_from_the_environment_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("openai")
    monkeypatch.chdir(tmp_path)  # never read a developer's real .env in tests
    settings = Settings(_env_file=None, llm_providers="openai", llm_allowed_models="openai:*")

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    without_key = build_llm_client("openai", settings)
    assert not without_key.is_configured()  # drafts and discovery work; execution is refused

    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    with_key = build_llm_client("openai", settings)
    assert with_key.is_configured()
    gateway = build_llm_gateway(settings, {"openai": with_key})
    assert gateway.secret_values() == (KEY,)
    assert gateway.configured_providers() == {"openai": True}
    assert KEY not in repr(gateway.configured_providers())


# --- the Anthropic key ------------------------------------------------------------------------

OTHER_KEY = "test-not-a-credential-anthropic-9d2c"


def test_both_provider_keys_are_secrets_and_both_are_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", f" {OTHER_KEY} ")
    loaded = credentials()
    assert loaded.anthropic_api_key is not None
    assert loaded.anthropic_api_key.get_secret_value() == OTHER_KEY
    assert set(loaded.secret_values()) == {KEY, OTHER_KEY}
    assert OTHER_KEY not in repr(loaded) + str(loaded) + repr(loaded.model_dump())


@pytest.mark.parametrize("bad", ["has space", "line\nbreak", "caf\u00e9-key", "x" * 513])
def test_an_implausible_anthropic_key_is_refused_naming_the_variable_not_the_value(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", bad)
    with pytest.raises(ValidationError) as info:
        credentials()
    assert bad not in str(info.value) + repr(info.value.errors())
    assert "ANTHROPIC_API_KEY" in str(info.value)


def test_a_missing_anthropic_sdk_is_a_clear_startup_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "run_agentic.infrastructure.llm.anthropic_messages", None)
    with pytest.raises(ValueError, match="'anthropic' extra is not installed") as info:
        build_llm_client("anthropic", Settings(_env_file=None, llm_providers="anthropic"))
    assert info.value.__cause__ is None


def test_the_anthropic_provider_is_built_lazily_from_the_environment_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("anthropic")
    monkeypatch.chdir(tmp_path)  # never read a developer's real .env in tests
    settings = Settings(_env_file=None, llm_providers="anthropic", llm_allowed_models="anthropic:*")

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert not build_llm_client("anthropic", settings).is_configured()

    monkeypatch.setenv("ANTHROPIC_API_KEY", OTHER_KEY)
    provider = build_llm_client("anthropic", settings)
    assert provider.is_configured()
    gateway = build_llm_gateway(settings, {"anthropic": provider})
    assert gateway.secret_values() == (OTHER_KEY,)
    assert gateway.configured_providers() == {"anthropic": True}
    assert OTHER_KEY not in repr(gateway.configured_providers())


# --- Bedrock: a region setting and lazy wiring, no key at all -------------------------------


def test_bedrock_needs_an_explicit_region_and_the_region_is_validated() -> None:
    with pytest.raises(ValidationError, match="LLM_BEDROCK_REGION"):
        Settings(_env_file=None, llm_providers="bedrock", llm_allowed_models="bedrock:*")
    settings = Settings(
        _env_file=None,
        llm_providers="bedrock",
        llm_allowed_models="bedrock:*",
        llm_bedrock_region="eu-central-1",
    )
    assert settings.llm_bedrock_region == "eu-central-1"
    for bad in ("US-EAST-1", "us-east", "useast1", "us_east_1", "us-east-1; rm", "http://x"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, llm_bedrock_region=bad)
    assert Settings(_env_file=None).llm_bedrock_region is None  # not needed unless enabled


def test_a_missing_aws_sdk_is_a_clear_startup_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "run_agentic.infrastructure.llm.bedrock_converse", None)
    settings = Settings(
        _env_file=None,
        llm_providers="bedrock",
        llm_allowed_models="bedrock:*",
        llm_bedrock_region="us-east-1",
    )
    with pytest.raises(ValueError, match="'bedrock' extra is not installed") as info:
        build_llm_client("bedrock", settings)
    assert info.value.__cause__ is None


def test_the_bedrock_provider_is_built_lazily_from_the_region_without_touching_aws(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("aiobotocore")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    settings = Settings(
        _env_file=None,
        llm_providers="bedrock",
        llm_allowed_models="bedrock:*",
        llm_bedrock_region="us-east-1",
    )
    provider = build_llm_client("bedrock", settings)  # no credential lookup, no I/O
    assert provider.is_configured()
    gateway = build_llm_gateway(settings, {"bedrock": provider})
    assert gateway.configured_providers() == {"bedrock": True}
