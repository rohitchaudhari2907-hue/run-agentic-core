"""The body of the live smoke test, independent of any provider or of the network.

``run_smoke`` drives an application through the public API: register an LLM agent whose only route
is the provider under test, publish it, execute it once and read the execution back. The live tests
call it with the real provider (billed); ``tests/unit/test_live_smoke_harness.py`` calls the very
same function against the mocked adapters, so the logic is verified without spending anything.

The call is deliberately tiny: a one-field schema, at most 32 output tokens, one attempt, and the
agent's own ``max_cost_usd`` cap (the gateway refuses a call whose worst case could exceed it,
before anything is sent). Model output is never printed.
"""

from typing import Any

from fastapi.testclient import TestClient

BASE = "/api/v1"
SMOKE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
MAX_OUTPUT_TOKENS = 32


def run_smoke(
    client: TestClient, *, provider: str, model: str, max_cost_usd: str, key: str = "live-smoke"
) -> dict[str, Any]:
    created = client.post(
        f"{BASE}/agents",
        json={
            "key": key,
            "runtime_type": "llm",
            "config": {
                "display_name": "Live smoke",
                "description": "one tiny call; see tests/live/smoke.py",
                "input_schema": {
                    "type": "object",
                    "properties": {"ping": {"type": "string", "maxLength": 20}},
                    "required": ["ping"],
                    "additionalProperties": False,
                },
                "output_schema": SMOKE_SCHEMA,
                "runtime_config": {
                    "llm_config_version": 1,
                    "model": {"provider": provider, "name": model},
                    "instructions": 'Reply with exactly the JSON object {"ok": true}.',
                    "generation": {"max_output_tokens": MAX_OUTPUT_TOKENS},
                    "limits": {"max_attempts": 1, "max_cost_usd": max_cost_usd},
                },
            },
        },
    )
    assert created.status_code == 201, created.status_code
    agent = created.json()
    agent_id = agent["agent"]["id"]
    published = client.post(
        f"{BASE}/agents/{agent_id}/versions/1/publish",
        json={"expected_revision": agent["version"]["revision"]},
    )
    assert published.status_code == 200, published.status_code

    response = client.post(f"{BASE}/agents/{agent_id}/execute", json={"input": {"ping": "hello"}})
    assert response.status_code == 200, response.json().get("error", {}).get("code")
    data = response.json()
    record = client.get(f"{BASE}/executions/{data['execution_id']}").json()

    assert data["status"] == "completed"
    assert data["output"] == {"ok": True} or isinstance(data["output"].get("ok"), bool)
    assert data["model"]["provider"] == provider
    assert data["model"]["name"] == model  # the requested identity
    assert data["attempt_count"] == 1
    assert data["usage_status"] == "reported"  # a real provider reports its usage
    assert data["usage"]["input_tokens"] > 0
    assert 0 < data["usage"]["output_tokens"] <= MAX_OUTPUT_TOKENS
    assert data["cost"] is not None  # an estimate from the operator's price table
    assert float(data["cost"]["estimated_usd"]) <= float(max_cost_usd)
    assert record["status"] == "completed"
    assert [a["outcome"] for a in record["attempts"]] == ["succeeded"]
    assert record["usage"] == data["usage"]
    return {
        "execution_id": data["execution_id"],
        "usage": data["usage"],
        "cost": data["cost"],
        "model": data["model"],
        "attempts": record["attempts"],
    }
