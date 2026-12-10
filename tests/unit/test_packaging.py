import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _isolated_python(code: str) -> str:
    """Run Python in isolated mode (no cwd / PYTHONPATH), i.e. as an installed package."""
    result = subprocess.run(  # noqa: S603 - fixed arguments, trusted interpreter
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=ROOT.parent,
    )
    return result.stdout.strip()


def test_package_imports_from_installed_src_layout() -> None:
    location = _isolated_python("import run_agentic.main as m; print(m.__file__)")
    assert Path(location).is_relative_to(ROOT / "src")


def test_foundation_does_not_import_ai_vendor_sdks() -> None:
    # FastAPI itself imports the inert opentelemetry *API* package when it is installed, so only
    # the SDK and exporters (which can ship data out) are forbidden here.
    code = (
        "import sys, json; from run_agentic.main import create_app; create_app(); "
        "print(json.dumps(sorted(m for m in sys.modules "
        "if m.split('.')[0] in {'agents', 'openai', 'anthropic', 'boto3'} "
        "or m.startswith(('opentelemetry.sdk', 'opentelemetry.exporter')))))"
    )
    assert json.loads(_isolated_python(code)) == []
