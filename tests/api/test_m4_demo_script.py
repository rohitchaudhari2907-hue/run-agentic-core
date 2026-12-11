"""The M4 demonstration in memory mode: the real launcher process over HTTP, no database.

The PostgreSQL variant (restart and readback from the test database) is in
``tests/integration/postgres/test_pg_m4_demo.py``.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SDKS = ("openai", "anthropic", "aiobotocore")


def test_the_memory_mode_demonstration_passes() -> None:
    result = subprocess.run(  # noqa: S603 - fixed arguments
        [sys.executable, str(ROOT / "scripts" / "demo" / "m4_demo.py"), "--backend", "memory"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=280,
        check=False,
    )
    out = result.stdout
    assert result.returncode == 0, out[-1500:] + result.stderr[-1500:]
    assert "DEMO PASS" in out
    assert "restart skipped" in out  # memory mode loses state on restart, by design
    assert "ambiguous call, fallback enabled - HTTP 502 LLM_OUTCOME_UNKNOWN" in out
    assert "permitted fallback" in out
    if all(importlib.util.find_spec(name) is not None for name in SDKS):
        assert out.count("1 transport request, 0 fallback calls") == 3
    else:
        assert "PART B SKIPPED" in out
