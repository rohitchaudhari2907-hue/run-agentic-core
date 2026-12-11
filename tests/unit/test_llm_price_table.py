"""The operator price table: format, validation, unit conversion and the budget policy.

A **missing price is never zero**: a model without an entry has no price, its cost is ``null``,
and a cost budget cannot be verified for it. An explicit ``"0"`` is a real (free) price. Errors are
fixed messages that never echo file contents or submitted values.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.llm import (
    OUTPUT_SCHEMA,
    PRIMARY,
    agent_config,
    context,
    gateway,
    ok,
    policy,
)

from run_agentic.api.container import build_llm_gateway
from run_agentic.core.config import Settings
from run_agentic.domain.errors import LlmBudgetExceededError
from run_agentic.domain.json_types import freeze_json_object
from run_agentic.domain.llm import AttemptOutcome, ModelPrice, ModelRef, UsageReport
from run_agentic.infrastructure.llm.price_table import (
    MAX_PRICE_TABLE_BYTES,
    PriceTableError,
    load_price_table,
    parse_price_table,
)
from run_agentic.main import create_app

SCHEMA = freeze_json_object(OUTPUT_SCHEMA)
INPUT = freeze_json_object({"question": "six times seven?"})
SECRET = "SECRET-PRICE-7f21"  # must never appear in an error message


def table(models: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "table_id": "2026-12-01",
        "currency": "USD",
        "models": models
        if models is not None
        else {"fake:primary": {"input_per_million": "0.40", "output_per_million": "1.60"}},
    }
    document.update(top)
    return document


def write(tmp_path: Path, document: Any) -> Path:
    path = tmp_path / "prices.json"
    path.write_text(document if isinstance(document, str) else json.dumps(document), "utf-8")
    return path


# --- a valid table and the unit conversion ----------------------------------------------------


def test_a_valid_table_is_parsed_into_integer_micro_usd_per_million_tokens(tmp_path: Path) -> None:
    loaded = load_price_table(write(tmp_path, table()))
    assert loaded.table_id == "2026-12-01"
    assert loaded.currency == "USD"
    assert loaded.price(PRIMARY) == ModelPrice(400_000, 1_600_000)  # 0.40 and 1.60 USD per M
    assert loaded.price(ModelRef("fake", "other")) is None  # no entry: no price


def test_prices_with_six_decimals_and_whole_numbers_are_exact() -> None:
    parsed = parse_price_table(
        table(
            {
                "fake:a": {"input_per_million": "0.000001", "output_per_million": "12"},
                "fake:b": {"input_per_million": "1000000", "output_per_million": "0.5"},
            }
        )
    )
    assert parsed.price(ModelRef("fake", "a")) == ModelPrice(1, 12_000_000)
    assert parsed.price(ModelRef("fake", "b")) == ModelPrice(10**12, 500_000)


def test_the_unit_conversion_rounds_a_fraction_of_a_micro_dollar_up_never_to_zero() -> None:
    price = ModelPrice(400_000, 1_600_000)  # 0.40 / 1.60 USD per million tokens
    assert price.cost_micros(1_000_000, 0) == 400_000  # 1M input tokens cost 0.40 USD
    assert price.cost_micros(0, 1_000_000) == 1_600_000
    assert price.cost_micros(1, 0) == 1  # 0.4 micro-USD is rounded up
    assert price.cost_micros(1, 1) == 2  # 0.4 + 1.6 = 2.0 exactly
    assert price.cost_micros(0, 0) == 0  # only a measured zero costs zero


async def test_a_known_example_through_the_real_cost_calculation() -> None:
    """1,000 input and 500 output tokens at 0.40 / 1.60 USD per million = 1,200 micro-USD."""
    prices = parse_price_table(table())
    gw, _ = gateway([ok(usage=UsageReport(1000, 500))], prices=prices)
    ctx = context()
    await gw.generate(agent_config(), SCHEMA, INPUT, ctx, ctx.attempts)
    (attempt,) = ctx.attempts.records()
    # 1000 x 0.40 / 1e6 USD = 0.0004 USD = 400 micro-USD; 500 x 1.60 / 1e6 USD = 800 micro-USD
    assert attempt.estimated_cost_micros == 400 + 800
    assert attempt.price_table_id == "2026-12-01"
    summary = ctx.attempts.summary()
    assert summary is not None
    assert (summary.estimated_cost_micros, summary.price_table_id) == (1200, "2026-12-01")


def test_the_api_reports_that_example_as_usd(tmp_path: Path) -> None:
    models = {"fake:echo": {"input_per_million": "0.40", "output_per_million": "1.60"}}
    settings = Settings(
        _env_file=None,
        environment="test",
        log_format="console",
        llm_providers="fake",
        llm_allowed_models="fake:*",
        llm_price_table_path=write(tmp_path, table(models)),
        llm_min_attempt_seconds=0.1,
        llm_validation_reserve_seconds=0.1,
    )
    body = {
        "key": "priced",
        "runtime_type": "llm",
        "config": {
            "display_name": "Priced",
            "input_schema": {"type": "object"},
            "output_schema": {
                "type": "object",
                "properties": {"echo": {"type": "object"}},
                "required": ["echo"],
            },
            "runtime_config": {
                "llm_config_version": 1,
                "model": {"provider": "fake", "name": "echo"},
                "instructions": "Answer.",
                "generation": {"max_output_tokens": 100},
                "limits": {"max_cost_usd": "1"},
            },
        },
    }
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        created = client.post("/api/v1/agents", json=body)
        assert created.status_code == 201, created.text
        agent_id = created.json()["agent"]["id"]
        published = client.post(
            f"/api/v1/agents/{agent_id}/versions/1/publish",
            json={"expected_revision": created.json()["version"]["revision"]},
        )
        assert published.status_code == 200, published.text
        run = client.post(f"/api/v1/agents/{agent_id}/execute", json={"input": {"q": "x"}}).json()
    usage = run["usage"]
    expected = -(-(usage["input_tokens"] * 400_000 + usage["output_tokens"] * 1_600_000) // 10**6)
    assert expected > 0
    assert run["cost"] == {"estimated_usd": f"{expected / 10**6:.6f}", "price_table": "2026-12-01"}


# --- zero is a price; absence is not ----------------------------------------------------------


@pytest.mark.parametrize("zero", ["0", "0.0", "0.000000"])
async def test_an_explicit_zero_rate_is_a_free_model_with_a_known_zero_cost(zero: str) -> None:
    free = parse_price_table(
        table({"fake:primary": {"input_per_million": zero, "output_per_million": zero}})
    )
    assert free.price(PRIMARY) == ModelPrice(0, 0)
    gw, _ = gateway([ok(usage=UsageReport(1000, 500))], prices=free)
    ctx = context()
    await gw.generate(agent_config(), SCHEMA, INPUT, ctx, ctx.attempts)
    (attempt,) = ctx.attempts.records()
    assert attempt.estimated_cost_micros == 0  # known and free
    assert attempt.price_table_id == "2026-12-01"


async def test_a_missing_model_entry_is_an_unknown_cost_never_zero() -> None:
    other = parse_price_table(
        table({"fake:elsewhere": {"input_per_million": "1", "output_per_million": "1"}})
    )
    gw, (provider,) = gateway([ok(usage=UsageReport(1000, 500))], prices=other)
    ctx = context()
    await gw.generate(agent_config(), SCHEMA, INPUT, ctx, ctx.attempts)  # no budget: it still runs
    (attempt,) = ctx.attempts.records()
    assert attempt.outcome is AttemptOutcome.SUCCEEDED
    assert attempt.usage == UsageReport(1000, 500)  # usage is known ...
    assert attempt.estimated_cost_micros is None  # ... the cost is not, and it is not 0
    assert attempt.price_table_id is None
    summary = ctx.attempts.summary()
    assert summary is not None
    assert summary.estimated_cost_micros is None
    assert provider.calls == 1


async def test_no_price_table_at_all_is_the_same_unknown_cost() -> None:
    gw, _ = gateway([ok(usage=UsageReport(1000, 500))], prices=None)
    ctx = context()
    await gw.generate(agent_config(), SCHEMA, INPUT, ctx, ctx.attempts)
    assert ctx.attempts.records()[0].estimated_cost_micros is None


@pytest.mark.parametrize("missing", ["entry", "table"])
async def test_a_mandatory_cost_budget_cannot_run_without_a_price(missing: str) -> None:
    prices = (
        parse_price_table(
            table({"fake:elsewhere": {"input_per_million": "1", "output_per_million": "1"}})
        )
        if missing == "entry"
        else None
    )
    gw, (provider,) = gateway([ok()], prices=prices)
    config = agent_config(limits={"max_cost_usd": "1"})
    ctx = context()
    with pytest.raises(LlmBudgetExceededError):
        await gw.generate(config, SCHEMA, INPUT, ctx, ctx.attempts)
    assert provider.calls == 0  # nothing is sent when the budget cannot be verified
    (attempt,) = ctx.attempts.records()
    assert (attempt.outcome, attempt.dispatched) == (AttemptOutcome.NOT_DISPATCHED, False)
    # ... and publication reports the same problem up front, per route.
    issues = {(i.loc, i.type) for i in gw.publish_issues(config, SCHEMA)}
    assert (("model", "name"), "price_missing") in issues


def test_the_operator_cap_alone_also_requires_a_price_at_publish() -> None:
    gw, _ = gateway([ok()], pol=policy(max_cost_micros=1_000_000), prices=None)
    issues = {(i.loc, i.type) for i in gw.publish_issues(agent_config(), SCHEMA)}
    assert (("model", "name"), "price_missing") in issues


def test_without_any_budget_a_missing_price_is_not_a_publish_problem() -> None:
    gw, _ = gateway([ok()], prices=None)
    assert gw.publish_issues(agent_config(), SCHEMA) == []


# --- invalid tables ---------------------------------------------------------------------------

_GOOD = {"input_per_million": "0.40", "output_per_million": "1.60"}


@pytest.mark.parametrize(
    ("document", "fragment"),
    [
        ([], "must be a JSON object"),
        ("text", "must be a JSON object"),
        ({"table_id": "t", "models": {}, "extra": 1}, "unknown fields"),
        ({"table_id": "t"}, "'models' must be an object"),
        ({"table_id": "t", "models": []}, "'models' must be an object"),
        (table({"no-colon": _GOOD}), "models entry 1 needs a 'provider:model' key"),
        (table({"OpenAI:Bad Provider": _GOOD}), "models entry 1 needs a 'provider:model' key"),
        (table({"fake:": _GOOD}), "models entry 1 needs a 'provider:model' key"),
        (table({"fake:m": []}), "models entry 1 needs input_per_million and output_per_million"),
        (table({"fake:m": {"input_per_million": "1"}}), "needs input_per_million"),
        (
            table({"fake:m": {**_GOOD, "currency": "USD"}}),
            "models entry 1 needs input_per_million and output_per_million",
        ),
        (table({"fake:a": _GOOD, "fake:b": 5}), "models entry 2 needs"),
        (table(table_id=None), "table_id or currency is invalid"),
        (table(table_id="has space"), "table_id or currency is invalid"),
        (table(currency="EUR"), "table_id or currency is invalid"),
    ],
)
def test_malformed_tables_are_rejected_with_a_fixed_message(document: Any, fragment: str) -> None:
    with pytest.raises(PriceTableError) as info:
        parse_price_table(document)
    assert fragment in str(info.value)


@pytest.mark.parametrize(
    "value",
    [
        "-1",  # negative
        "-0.5",
        "NaN",  # not finite
        "Infinity",
        "-Infinity",
        "sNaN",
        "1e3",  # exponent notation
        "1E-3",
        "0.4.5",
        "1.1234567",  # more than six decimals
        "",
        " 1",
        "1 ",
        "1,5",
        "0x10",
        "+1",
        ".5",
        "1000000.000001",  # above the ceiling
        "99999999",
        0.4,  # JSON numbers: binary floats cannot represent a price exactly
        1,
        None,
        True,
        ["1"],
    ],
)
@pytest.mark.parametrize("field", ["input_per_million", "output_per_million"])
def test_invalid_rates_are_rejected_naming_the_entry_and_field_only(value: Any, field: str) -> None:
    models = {"fake:primary": _GOOD, "fake:secret-model": {**_GOOD, field: value}}
    with pytest.raises(PriceTableError) as info:
        parse_price_table(table(models))
    message = str(info.value)
    assert message.startswith(f"models entry 2 {field} ")  # useful: which entry and field
    assert "secret-model" not in message  # but never the model name ...
    assert repr(value) not in message or isinstance(value, bool | type(None))  # ... or the value


def test_the_ceiling_itself_is_accepted() -> None:
    parsed = parse_price_table(
        table({"fake:m": {"input_per_million": "1000000", "output_per_million": "1000000"}})
    )
    assert parsed.price(ModelRef("fake", "m")) == ModelPrice(10**12, 10**12)


# --- the file ---------------------------------------------------------------------------------


def test_a_missing_file_is_reported_without_its_path(tmp_path: Path) -> None:
    with pytest.raises(PriceTableError) as info:
        load_price_table(tmp_path / "no-such-prices.json")
    assert str(info.value) == "The price table file cannot be read."
    assert "no-such-prices" not in str(info.value)


def test_a_directory_is_not_a_price_table(tmp_path: Path) -> None:
    with pytest.raises(PriceTableError, match="cannot be read"):
        load_price_table(tmp_path)


@pytest.mark.parametrize(
    "text",
    ["{", "not json", "", "﻿{}", f'{{"table_id": "{SECRET}"', "[" * 100_000],
)
def test_unparseable_files_are_reported_without_contents(tmp_path: Path, text: str) -> None:
    with pytest.raises(PriceTableError) as info:
        load_price_table(write(tmp_path, text))
    assert str(info.value) == "The price table is not valid JSON."
    assert SECRET not in str(info.value)


def test_invalid_utf8_is_not_valid_json(tmp_path: Path) -> None:
    path = tmp_path / "prices.json"
    path.write_bytes(b'{"table_id": "\xff\xfe"}')
    with pytest.raises(PriceTableError, match="not valid JSON"):
        load_price_table(path)


def test_duplicate_keys_are_refused_instead_of_silently_taking_the_last(tmp_path: Path) -> None:
    text = (
        '{"table_id": "t", "models": {"fake:m": {"input_per_million": "1", '
        '"output_per_million": "1"}, "fake:m": {"input_per_million": "0", '
        '"output_per_million": "0"}}}'
    )
    with pytest.raises(PriceTableError, match="repeats a key"):
        load_price_table(write(tmp_path, text))


def test_an_oversized_file_and_too_many_models_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "big.json"
    path.write_bytes(b" " * (MAX_PRICE_TABLE_BYTES + 1))
    with pytest.raises(PriceTableError, match="too large"):
        load_price_table(path)
    many = {f"fake:m{i}": _GOOD for i in range(1_001)}
    with pytest.raises(PriceTableError, match="too many models"):
        parse_price_table(table(many))


def test_startup_names_the_setting_when_the_table_is_unusable(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        environment="test",
        llm_providers="fake",
        llm_price_table_path=write(tmp_path, table({"fake:m": {"input_per_million": "-1",
                                                             "output_per_million": "1"}})),
    )  # fmt: skip
    with pytest.raises(PriceTableError) as info:
        build_llm_gateway(settings)
    message = str(info.value)
    assert message.startswith("RUN_AGENTIC_LLM_PRICE_TABLE_PATH: models entry 1 input_per_million")
    assert str(tmp_path) not in message
    missing = settings.model_copy(update={"llm_price_table_path": tmp_path / "gone.json"})
    with pytest.raises(
        PriceTableError, match=r"RUN_AGENTIC_LLM_PRICE_TABLE_PATH: .*cannot be read"
    ):
        build_llm_gateway(missing)
