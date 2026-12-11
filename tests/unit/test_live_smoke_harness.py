"""The live smoke harness, verified offline: its gate, its safe defaults and its body.

Nothing here makes a billed call. The subprocess tests run pytest on ``tests/live`` with the
provider credentials removed from the environment, so even a broken gate could not spend money.
"""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.bedrock_wire import offline_network_guard  # noqa: F401 - registers `offline_aws`
from support.live import (
    APPROVAL_VARIABLE,
    COST_CEILING_USD,
    PROVIDERS,
    evaluate_gate,
    missing_requirements,
    model_variable,
    parse_selection,
)

from live.smoke import MAX_OUTPUT_TOKENS, run_smoke
from run_agentic.main import create_app

ROOT = Path(__file__).resolve().parents[2]
SECRET = "SECRET-VALUE-4d8e"


def full_env(provider: str) -> dict[str, str]:
    env = {
        APPROVAL_VARIABLE: "yes",
        model_variable(provider): f"some-{provider}-model",
        "RUN_AGENTIC_LIVE_MAX_COST_USD": "0.01",
        "RUN_AGENTIC_LIVE_PRICE_INPUT_PER_MILLION": "0.5",
        "RUN_AGENTIC_LIVE_PRICE_OUTPUT_PER_MILLION": "1.5",
    }
    env.update(
        {
            "openai": {"OPENAI_API_KEY": SECRET},
            "anthropic": {"ANTHROPIC_API_KEY": SECRET},
            "bedrock": {"RUN_AGENTIC_LLM_BEDROCK_REGION": "us-east-1", "AWS_PROFILE": "p"},
        }[provider]
    )
    return env


# --- the gate ------------------------------------------------------------------------------------


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_fully_configured_selected_provider_runs(provider: str) -> None:
    decision = evaluate_gate(
        provider, selected=frozenset({provider}), require=False, env=full_env(provider)
    )
    assert decision.run
    assert missing_requirements(provider, full_env(provider)) == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_unselected_provider_never_runs_even_if_everything_else_is_set(provider: str) -> None:
    others = frozenset(set(PROVIDERS) - {provider})
    for require in (False, True):
        decision = evaluate_gate(provider, selected=others, require=require, env=full_env(provider))
        assert (decision.run, decision.fail) == (False, False)  # --require-live cannot force it
        assert f"--run-live={provider}" in decision.reason


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_selected_provider_missing_requirements_skips_or_with_require_fails(
    provider: str,
) -> None:
    skipped = evaluate_gate(provider, selected=frozenset({provider}), require=False, env={})
    failed = evaluate_gate(provider, selected=frozenset({provider}), require=True, env={})
    assert (skipped.run, skipped.fail) == (False, False)
    assert (failed.run, failed.fail) == (False, True)
    for needed in (APPROVAL_VARIABLE, model_variable(provider), "RUN_AGENTIC_LIVE_MAX_COST_USD"):
        assert needed in skipped.reason  # it names what is missing


@pytest.mark.parametrize("provider", PROVIDERS)
def test_every_single_requirement_is_enforced_on_its_own(provider: str) -> None:
    base = full_env(provider)
    for name in base:
        env = {k: v for k, v in base.items() if k != name}
        if provider == "bedrock" and name == "AWS_PROFILE":
            assert "AWS_ACCESS_KEY_ID or AWS_PROFILE" in missing_requirements(provider, env)
        else:
            assert missing_requirements(provider, env), f"{name} is not enforced"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (APPROVAL_VARIABLE, "true"),  # only the literal "yes" counts
        (APPROVAL_VARIABLE, "YES"),
        ("RUN_AGENTIC_LIVE_MAX_COST_USD", "0"),
        ("RUN_AGENTIC_LIVE_MAX_COST_USD", "-1"),
        ("RUN_AGENTIC_LIVE_MAX_COST_USD", "1e-2"),
        ("RUN_AGENTIC_LIVE_MAX_COST_USD", str(float(COST_CEILING_USD) + 0.01)),  # above the ceiling
        ("RUN_AGENTIC_LIVE_MAX_COST_USD", "5"),
        ("RUN_AGENTIC_LIVE_PRICE_INPUT_PER_MILLION", "free"),
        ("RUN_AGENTIC_LIVE_PRICE_OUTPUT_PER_MILLION", ""),
    ],
)
def test_invalid_values_do_not_open_the_gate(name: str, value: str) -> None:
    env = {**full_env("openai"), name: value}
    assert missing_requirements("openai", env)
    assert not evaluate_gate("openai", selected=frozenset({"openai"}), require=False, env=env).run


def test_the_cost_cap_may_equal_the_ceiling() -> None:
    env = {**full_env("openai"), "RUN_AGENTIC_LIVE_MAX_COST_USD": COST_CEILING_USD}
    assert missing_requirements("openai", env) == []


def test_reasons_name_variables_but_never_show_values() -> None:
    env = {**full_env("openai"), "RUN_AGENTIC_LIVE_PRICE_INPUT_PER_MILLION": SECRET}
    decision = evaluate_gate("openai", selected=frozenset({"openai"}), require=False, env=env)
    assert "RUN_AGENTIC_LIVE_PRICE_INPUT_PER_MILLION" in decision.reason
    assert SECRET not in decision.reason


def test_the_selection_accepts_repeats_and_commas_and_refuses_unknown_names() -> None:
    assert parse_selection(["openai", "anthropic,bedrock", " OpenAI "]) == frozenset(PROVIDERS)
    assert parse_selection([]) == frozenset()
    with pytest.raises(ValueError, match="accepts only"):
        parse_selection(["openai", "gemini"])


# --- the defaults are safe: proven in a subprocess with no credentials at all ---


def run_pytest(*args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("RUN_AGENTIC_", "AWS_", "OPENAI_", "ANTHROPIC_"))
    }
    return subprocess.run(  # noqa: S603 - fixed arguments, test-only
        [sys.executable, "-m", "pytest", "tests/live", "-p", "no:cacheprovider", "-rs", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_by_default_every_live_test_is_skipped_with_the_reason_to_enable_it() -> None:
    result = run_pytest()
    assert result.returncode == 0, result.stdout[-500:]
    assert "3 skipped" in result.stdout
    for provider in PROVIDERS:
        assert f"--run-live={provider}" in result.stdout


def test_a_selection_without_the_other_gates_skips_and_names_what_is_missing() -> None:
    result = run_pytest("--run-live=openai")
    assert result.returncode == 0
    assert "2 skipped" not in result.stdout  # the anthropic and bedrock tests stay skipped
    assert "OPENAI_API_KEY" in result.stdout
    assert APPROVAL_VARIABLE in result.stdout


def test_require_live_turns_an_unmet_selected_gate_into_a_failure_without_any_call() -> None:
    result = run_pytest("--run-live=openai", "--require-live")
    assert result.returncode == 1  # a failure, not a pass: and nothing was sent
    assert "OPENAI_API_KEY" in result.stdout
    assert "passed" not in result.stdout.splitlines()[-1]
    other = run_pytest("--require-live")  # nothing selected: --require-live alone runs nothing
    assert other.returncode == 0
    assert "3 skipped" in other.stdout


def test_an_unknown_provider_selection_is_refused() -> None:
    result = run_pytest("--run-live=gemini")
    assert result.returncode != 0  # refused, never silently ignored
    assert "accepts only" in result.stdout + result.stderr


# --- the body, dry-run against the mocked adapters (no network, no money) ---


def serve(stack: Any) -> TestClient:
    return TestClient(
        create_app(stack.settings, llm_gateway=stack.gateway), raise_server_exceptions=False
    )


def check(summary: dict[str, Any]) -> None:
    assert summary["usage"] == {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}
    assert summary["cost"]["estimated_usd"] == "0.000010"  # an estimate from the price table
    assert [a["outcome"] for a in summary["attempts"]] == ["succeeded"]


def test_the_smoke_body_against_the_openai_adapter_over_a_mocked_transport() -> None:
    pytest.importorskip("openai")
    from support.openai_stack import Stack, settings
    from support.openai_wire import Wire, ok

    stack = Stack(Wire(ok('{"ok": true}')), settings())
    with serve(stack) as client:
        check(run_smoke(client, provider="openai", model="gpt-test", max_cost_usd="0.01"))
    (sent,) = stack.wire.requests  # exactly one request, with the tiny limits
    assert sent.body["max_output_tokens"] == MAX_OUTPUT_TOKENS
    assert stack.fallback.calls == 0


def test_the_smoke_body_against_the_anthropic_adapter_over_a_mocked_transport() -> None:
    pytest.importorskip("anthropic")
    from support.anthropic_stack import anthropic_stack
    from support.anthropic_wire import ok

    stack = anthropic_stack(ok('{"ok": true}'))
    with serve(stack) as client:
        check(run_smoke(client, provider="anthropic", model="claude-test", max_cost_usd="0.01"))
    (sent,) = stack.wire.requests
    assert sent.body["max_tokens"] == MAX_OUTPUT_TOKENS


@pytest.mark.usefixtures("offline_aws")
def test_the_smoke_body_against_the_bedrock_adapter_over_the_real_sdk_with_mocked_aws() -> None:
    pytest.importorskip("aiobotocore")
    from support.bedrock_stack import MODEL, bedrock_stack
    from support.bedrock_wire import ok

    stack = bedrock_stack(ok('{"ok": true}'))
    with serve(stack) as client:
        summary = run_smoke(client, provider="bedrock", model=MODEL, max_cost_usd="0.01")
    check(summary)
    assert summary["model"]["response_model"] is None  # Converse cannot report the model
    (sent,) = stack.wire.requests
    assert sent.body["inferenceConfig"] == {"maxTokens": MAX_OUTPUT_TOKENS}
