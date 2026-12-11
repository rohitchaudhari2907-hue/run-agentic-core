"""LIVE smoke test of bedrock. BILLED. Disabled unless every gate in tests/support/live.py is met.

Run it deliberately, after approving the spend::

    uv run pytest tests/live/test_live_bedrock.py -m live_bedrock --run-live=bedrock --require-live

It makes exactly one tiny call (at most 32 output tokens, one attempt, under the agent's cost cap)
and never prints model output. It has not been run as part of M4.
"""

import pytest
from fastapi.testclient import TestClient

from live.conftest import LiveConfig
from live.smoke import run_smoke
from run_agentic.main import create_app


@pytest.mark.live_bedrock
def test_(live_config: LiveConfig) -> None:
    pytest.importorskip("aiobotocore")  # the optional extra for this provider
    with TestClient(create_app(live_config.settings), raise_server_exceptions=False) as client:
        summary = run_smoke(
            client,
            provider=live_config.provider,
            model=live_config.model,
            max_cost_usd=live_config.max_cost_usd,
        )
    print(f"live smoke ok: usage={summary['usage']} cost={summary['cost']}")
