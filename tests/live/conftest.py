"""Fixtures of the LIVE smoke tests: the gate, and the application settings it allows.

Nothing in this directory runs by default. The environment is captured **at import**, because the
autouse fixture in ``tests/conftest.py`` removes ``RUN_AGENTIC_*`` variables from ``os.environ``
for every test.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path

import pytest
from support.live import PROVIDERS, evaluate_gate, model_variable, parse_selection

from run_agentic.core.config import Settings

_ENV = dict(os.environ)


@dataclass(frozen=True)
class LiveConfig:
    provider: str
    model: str
    max_cost_usd: str
    settings: Settings


@pytest.fixture
def live_config(request: pytest.FixtureRequest, tmp_path: Path) -> LiveConfig:
    provider = next(
        (p for p in PROVIDERS if request.node.get_closest_marker(f"live_{p}") is not None), None
    )
    assert provider is not None, "a live test carries exactly one live_<provider> marker"
    try:
        selected = parse_selection(request.config.getoption("--run-live"))
    except ValueError as error:
        raise pytest.UsageError(str(error)) from None
    decision = evaluate_gate(
        provider,
        selected=selected,
        require=bool(request.config.getoption("--require-live")),
        env=_ENV,
    )
    if not decision.run:
        if decision.fail:
            pytest.fail(decision.reason, pytrace=False)
        pytest.skip(decision.reason)

    model = _ENV[model_variable(provider)]
    prices = tmp_path / "live-prices.json"
    prices.write_text(
        json.dumps(
            {
                "table_id": "live-smoke",
                "models": {
                    f"{provider}:{model}": {
                        "input_per_million": _ENV["RUN_AGENTIC_LIVE_PRICE_INPUT_PER_MILLION"],
                        "output_per_million": _ENV["RUN_AGENTIC_LIVE_PRICE_OUTPUT_PER_MILLION"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    extra = {}
    if provider == "bedrock":
        extra["llm_bedrock_region"] = _ENV["RUN_AGENTIC_LLM_BEDROCK_REGION"]
    settings = Settings(
        _env_file=None,
        environment="test",
        log_format="console",
        llm_providers=provider,
        llm_allowed_models=f"{provider}:{model}",
        llm_price_table_path=prices,
        llm_max_attempts=1,
        llm_max_output_tokens=32,
        llm_max_cost_per_execution_usd=_ENV["RUN_AGENTIC_LIVE_MAX_COST_USD"],
        execution_timeout_seconds=30,
        **extra,
    )
    return LiveConfig(provider, model, _ENV["RUN_AGENTIC_LIVE_MAX_COST_USD"], settings)
