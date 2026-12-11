"""The gate for the opt-in live smoke tests (specification 004, section 10; plan section 6).

A live test spends money, so it needs **all** of the following, each by name (values are never
printed or logged):

1. ``--run-live=<provider>`` on the command line (repeatable or comma-separated);
2. the provider credential in the environment (``OPENAI_API_KEY``, ``ANTHROPIC_API_KEY``, or for
   Bedrock a region plus ``AWS_ACCESS_KEY_ID`` or ``AWS_PROFILE``);
3. ``RUN_AGENTIC_LIVE_BILLING_APPROVED=yes``, the operator's explicit acknowledgement that the run
   is billed;
4. ``RUN_AGENTIC_LIVE_<PROVIDER>_MODEL``: the model the operator chose (there is no default);
5. a cost cap ``RUN_AGENTIC_LIVE_MAX_COST_USD`` (at most :data:`COST_CEILING_USD`) and the model's
   prices (``RUN_AGENTIC_LIVE_PRICE_INPUT_PER_MILLION`` / ``..._OUTPUT_PER_MILLION``), so the
   gateway's own budget check can refuse a call that could exceed the cap *before* anything is sent.

Anything missing skips the test (with the missing *names*), or fails it with ``--require-live``,
mirroring ``--require-postgres``. A provider that was not selected is always skipped.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

PROVIDERS: Final = ("openai", "anthropic", "bedrock")
APPROVAL_VARIABLE: Final = "RUN_AGENTIC_LIVE_BILLING_APPROVED"
COST_CAP_VARIABLE: Final = "RUN_AGENTIC_LIVE_MAX_COST_USD"
PRICE_VARIABLES: Final = (
    "RUN_AGENTIC_LIVE_PRICE_INPUT_PER_MILLION",
    "RUN_AGENTIC_LIVE_PRICE_OUTPUT_PER_MILLION",
)
COST_CEILING_USD: Final = "0.05"
_DECIMAL: Final = re.compile(r"^\d{1,6}(\.\d{1,6})?$")


@dataclass(frozen=True, slots=True)
class GateDecision:
    run: bool
    fail: bool  # only meaningful when run is False: --require-live turns the skip into a failure
    reason: str


def model_variable(provider: str) -> str:
    return f"RUN_AGENTIC_LIVE_{provider.upper()}_MODEL"


def parse_selection(values: Iterable[str]) -> frozenset[str]:
    """``--run-live`` values (repeatable, comma-separated). Unknown names raise ``ValueError``."""
    names = {part.strip().lower() for value in values for part in value.split(",") if part.strip()}
    unknown = names - set(PROVIDERS)
    if unknown:
        msg = f"--run-live accepts only {', '.join(PROVIDERS)}"
        raise ValueError(msg)
    return frozenset(names)


def _credential_missing(provider: str, env: Mapping[str, str]) -> list[str]:
    if provider == "openai":
        return [] if env.get("OPENAI_API_KEY") else ["OPENAI_API_KEY"]
    if provider == "anthropic":
        return [] if env.get("ANTHROPIC_API_KEY") else ["ANTHROPIC_API_KEY"]
    missing = (
        [] if env.get("RUN_AGENTIC_LLM_BEDROCK_REGION") else ["RUN_AGENTIC_LLM_BEDROCK_REGION"]
    )
    if not (env.get("AWS_ACCESS_KEY_ID") or env.get("AWS_PROFILE")):
        missing.append("AWS_ACCESS_KEY_ID or AWS_PROFILE")
    return missing


def missing_requirements(provider: str, env: Mapping[str, str]) -> list[str]:
    """Names (never values) of what is still needed, or what is invalid."""
    missing = _credential_missing(provider, env)
    if env.get(APPROVAL_VARIABLE) != "yes":
        missing.append(f"{APPROVAL_VARIABLE}=yes")
    if not env.get(model_variable(provider)):
        missing.append(model_variable(provider))
    cap = env.get(COST_CAP_VARIABLE, "")
    if not cap:
        missing.append(COST_CAP_VARIABLE)
    elif not _DECIMAL.fullmatch(cap) or float(cap) <= 0 or float(cap) > float(COST_CEILING_USD):
        missing.append(f"{COST_CAP_VARIABLE} (a positive decimal of at most {COST_CEILING_USD})")
    for name in PRICE_VARIABLES:
        if not _DECIMAL.fullmatch(env.get(name, "")):
            missing.append(f"{name} (a decimal string)")
    return missing


def evaluate_gate(
    provider: str, *, selected: frozenset[str], require: bool, env: Mapping[str, str]
) -> GateDecision:
    if provider not in selected:
        return GateDecision(False, False, f"live test: pass --run-live={provider} to enable it")
    missing = missing_requirements(provider, env)
    if missing:
        reason = f"live test for {provider} is selected but needs: {', '.join(missing)}"
        return GateDecision(False, require, reason)
    return GateDecision(True, False, "")
