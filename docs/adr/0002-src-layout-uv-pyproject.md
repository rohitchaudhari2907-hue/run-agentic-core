# ADR-0002: `src` layout, pyproject.toml, uv and Hatchling

Status: Accepted (M1)

## Context
CLAUDE.md requires `pyproject.toml` and reproducible versions. The developer works on Windows with several Python versions installed.

## Decision
- `src/run_agentic` layout so tests import the installed package, not the working directory.
- All metadata and tool configuration (Ruff, pytest, coverage) in `pyproject.toml`; Hatchling build backend.
- `uv` manages environments; `uv.lock` is committed; install with `uv sync --frozen --python 3.12`.
- `requires-python = ">=3.12,<3.13"`.
- Runtime dependencies limited to `fastapi`, `uvicorn`, `pydantic`, `pydantic-settings`. Dev group: `pytest`, `pytest-asyncio`, `pytest-cov`, `ruff`, `httpx2` (Starlette 1.10's `TestClient` deprecates plain `httpx`).
- The lockfile is generated from `pyproject.toml`, never by freezing an existing environment.

## Consequences
+ Reproducible, minimal installs; fast resolution.
− Contributors need uv (`pip install uv` works).
− Dependencies for later milestones (SQLAlchemy, OpenAI Agents SDK, …) are added only when used.
