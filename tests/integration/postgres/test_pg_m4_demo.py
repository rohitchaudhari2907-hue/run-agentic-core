"""The M4 demonstration (``scripts/demo/m4_demo.py``) run end to end against ``run_agentic_test``.

It starts the normal launcher and, when all provider SDKs are installed, the part B host with the
real adapters over mocked transports, over real HTTP on localhost. Each run uses fresh agent keys,
so it can be repeated without clearing records. Without the SDKs the script skips part B and says
so; this test then checks part A only and does not claim part B ran.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

from support.database_settings import IntegrationTestDatabaseSettings

ROOT = Path(__file__).resolve().parents[3]
SDKS = ("openai", "anthropic", "aiobotocore")


def test_the_demo_passes_against_the_test_database_at_revision_0002(
    pg_settings: IntegrationTestDatabaseSettings,
) -> None:
    result = subprocess.run(  # noqa: S603 - fixed arguments
        [sys.executable, str(ROOT / "scripts" / "demo" / "m4_demo.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=280,
        check=False,
    )
    out = result.stdout
    assert result.returncode == 0, out[-1500:] + result.stderr[-1500:]
    assert "DEMO PASS" in out
    assert "disposable test database at revision 0002" in out
    assert "restart, same executions" in out  # a fresh process read the same executions back
    assert pg_settings.app_password.get_secret_value() not in out + result.stderr
    if all(importlib.util.find_spec(name) is not None for name in SDKS):
        assert "PART B SKIPPED" not in out
        for provider in ("openai", "anthropic", "bedrock"):
            assert f"{provider}: success - 1 transport request, 0 fallback" in out
            assert (
                f"{provider}: permitted fallback - overload -> 1 transport request, 1 fallback"
                in out
            )
            assert (
                f"{provider}: ambiguous timeout, fallback enabled - 1 transport request, 0 fallback calls"
                in out
            )
        assert "launcher reads the host's executions" in out
    else:
        assert "PART B SKIPPED" in out
