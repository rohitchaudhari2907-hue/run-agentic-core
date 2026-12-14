"""The M5 demonstration (``scripts/demo/m5_demo.py``) in memory mode: real processes and HTTP.

The restart steps need PostgreSQL and are covered by ``test_pg_m5_demo.py``.
"""

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")
pytest.importorskip("httpx2")

DEMO = Path(__file__).resolve().parents[2] / "scripts" / "demo" / "m5_demo.py"


def test_the_demonstration_passes_in_memory_mode() -> None:
    finished = subprocess.run(  # noqa: S603 - fixed argument list
        [sys.executable, str(DEMO), "--backend", "memory"],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert finished.returncode == 0, finished.stdout + finished.stderr
    assert "DEMO PASSED  11 steps" in finished.stdout
    assert "SKIPPED  restart steps" in finished.stdout
    assert "MCP totals: 2 tools/call" in finished.stdout
