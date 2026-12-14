"""The M5 demonstration through its PowerShell entry point, on ``run_agentic_test``.

Run twice in a row without clearing anything between: each run uses new registry keys.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import Connection, text

pytest.importorskip("mcp")

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "demo" / "m5_demo.ps1"


def run_demo(powershell: str) -> str:
    finished = subprocess.run(  # noqa: S603 - fixed argument list
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert finished.returncode == 0, finished.stdout + finished.stderr
    passed = re.search(r"DEMO PASSED  15 steps, run tag (\w+)", finished.stdout)
    assert passed, finished.stdout
    return passed.group(1)


def test_the_demonstration_is_repeatable_without_clearing_data(
    clean_tables: None, owner_connection: Connection
) -> None:
    powershell = shutil.which("powershell")
    if powershell is None:
        pytest.skip("needs Windows PowerShell")
    first, second = run_demo(powershell), run_demo(powershell)
    assert first != second
    keys = set(owner_connection.execute(text("SELECT key FROM run_core.prompts")).scalars())
    owner_connection.rollback()
    assert keys == {f"refund-{first}", f"refund-{second}"}
