"""Loads the operator's LLM price table from a JSON file (``RUN_AGENTIC_LLM_PRICE_TABLE_PATH``).

Format::

    {
      "table_id": "2026-12-01",
      "currency": "USD",
      "models": {
        "openai:gpt-4.1-mini": {"input_per_million": "0.40", "output_per_million": "1.60"}
      }
    }

Prices are decimal strings in USD per one million tokens: digits with an optional fractional
part of at most six digits (no sign, no exponent, no ``NaN``/``Infinity``; JSON numbers are
refused because binary floats cannot represent prices exactly). ``"0"`` is a legitimate explicit
price (a free model) and is **not** the same as a missing entry: a model without an entry has
*no price*, so its cost is unknown (``null``) and a cost budget cannot be verified for it. Costs
computed from this table are **estimates**, labelled with ``table_id``; they are not invoices.

Unit conversion: a price is stored as integer micro-USD per million tokens, so
``cost_micros = ceil((input_tokens * input_price + output_tokens * output_price) / 1_000_000)``;
one token at 0.40 USD per million is 0.4 micro-USD and rounds **up** to 1 (never down to 0).

Errors are fixed messages that name the setting, the entry number and the field only; they never
echo file contents, model names or the submitted values.
"""

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from run_agentic.domain.llm import MICROS_PER_UNIT, ModelPrice, ModelRef, PriceTable

MAX_PRICE_TABLE_BYTES = 262_144
MAX_MODELS = 1_000
MAX_PRICE_USD_PER_MILLION: Final = 1_000_000  # keeps every computed cost far inside a bigint
_PRICE: Final = re.compile(r"^\d{1,7}(\.\d{1,6})?$")


class PriceTableError(ValueError):
    """The price table is missing or malformed (fixed messages; no file contents)."""


def _micros(value: object, where: str) -> int:
    if not isinstance(value, str) or not _PRICE.fullmatch(value):
        raise PriceTableError(
            f"{where} must be a non-negative decimal string with at most six decimals."
        )
    amount = Decimal(value)
    if amount > MAX_PRICE_USD_PER_MILLION:
        raise PriceTableError(f"{where} exceeds the maximum price per million tokens.")
    return int(amount * MICROS_PER_UNIT)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise PriceTableError("The price table repeats a key.")
    return dict(pairs)


def parse_price_table(document: object) -> PriceTable:
    if not isinstance(document, dict):
        raise PriceTableError("The price table must be a JSON object.")
    if set(document) - {"table_id", "currency", "models"}:
        raise PriceTableError("The price table has unknown fields.")
    models = document.get("models")
    if not isinstance(models, dict):
        raise PriceTableError("'models' must be an object.")
    if len(models) > MAX_MODELS:
        raise PriceTableError("The price table has too many models.")
    prices: dict[ModelRef, ModelPrice] = {}
    for index, (key, entry) in enumerate(models.items()):
        where = f"models entry {index + 1}"
        provider, sep, model = key.partition(":") if isinstance(key, str) else ("", "", "")
        try:
            ref = ModelRef(provider, model) if sep else None
        except ValueError:
            ref = None
        if ref is None:
            raise PriceTableError(f"{where} needs a 'provider:model' key.")
        if not isinstance(entry, dict) or set(entry) != {"input_per_million", "output_per_million"}:
            raise PriceTableError(f"{where} needs input_per_million and output_per_million.")
        prices[ref] = ModelPrice(
            _micros(entry["input_per_million"], f"{where} input_per_million"),
            _micros(entry["output_per_million"], f"{where} output_per_million"),
        )
    try:
        return PriceTable(
            table_id=document.get("table_id"),  # type: ignore[arg-type]
            prices=prices,
            currency=document.get("currency", "USD"),  # type: ignore[arg-type]
        )
    except (ValueError, TypeError):
        raise PriceTableError("table_id or currency is invalid.") from None


def load_price_table(path: Path) -> PriceTable:
    try:
        raw = path.read_bytes()
    except OSError:
        raise PriceTableError("The price table file cannot be read.") from None
    if len(raw) > MAX_PRICE_TABLE_BYTES:
        raise PriceTableError("The price table file is too large.")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except PriceTableError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise PriceTableError("The price table is not valid JSON.") from None
    return parse_price_table(document)
