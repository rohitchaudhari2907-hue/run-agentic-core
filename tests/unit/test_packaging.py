import json
import re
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


def test_pytest_is_scoped_to_the_official_tests_directory() -> None:
    import tomllib

    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pytest_options = config["tool"]["pytest"]["ini_options"]
    assert pytest_options["testpaths"] == ["tests"]
    assert "--ignore=test_openai.py" in pytest_options["addopts"]
    ruff_excludes = config["tool"]["ruff"]["extend-exclude"]
    assert "test_openai.py" in ruff_excludes


def test_runtime_dependencies_are_the_approved_set_and_exclude_ai_vendors() -> None:
    import tomllib

    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = {
        re.split(r"[<>=!~ \[]", dependency, maxsplit=1)[0].lower()
        for dependency in config["project"]["dependencies"]
    }
    # M3 added exactly the persistence stack approved in the M3 plan (ADR-0012).
    assert names == {
        "fastapi",
        "uvicorn",
        "pydantic",
        "pydantic-settings",
        "jsonschema",
        "referencing",
        "sqlalchemy",
        "psycopg",
        "alembic",
    }


def test_memory_mode_never_imports_database_libraries() -> None:
    """Memory mode must run without DB drivers loaded: no import-time connections or engines."""
    code = (
        "import sys, json; from run_agentic.core.config import Settings; "
        "from run_agentic.main import create_app; "
        "create_app(Settings(_env_file=None, environment='test')); "
        "print(json.dumps(sorted(m for m in sys.modules "
        "if m.split('.')[0] in {'sqlalchemy', 'psycopg', 'psycopg_binary', 'alembic', 'asyncpg'})))"
    )
    assert json.loads(_isolated_python(code)) == []


def test_framework_release_version_has_a_single_source_and_is_consistent() -> None:
    """The release version (not an agent version number) lives only in run_agentic/__init__.py."""
    import tomllib
    from importlib.metadata import version

    from fastapi.testclient import TestClient

    from run_agentic import __version__
    from run_agentic.core.config import Settings
    from run_agentic.main import create_app

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in pyproject["project"]
    assert "version" in pyproject["project"]["dynamic"]
    assert pyproject["tool"]["hatch"]["version"]["path"] == "src/run_agentic/__init__.py"

    assert __version__ == "0.3.0"  # update together with the release tag
    assert version("run-agentic-core") == __version__
    app = create_app(Settings(_env_file=None, environment="test"))
    assert app.version == __version__
    with TestClient(app) as client:
        assert client.get("/api/v1/health").json()["version"] == __version__
        assert client.get("/openapi.json").json()["info"]["version"] == __version__
