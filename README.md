# run-agentic-core

**RUN Agentic Solution — Reason. Unify. Navigate.**

A reusable, modular and provider-independent enterprise Agentic AI framework: core framework, backend APIs, agent runtime and (later) Python SDK. See [docs/ROADMAP.md](docs/ROADMAP.md) for the full plan and status.

**Status: M1 — Core Framework Foundation.** FastAPI app, configuration, structured logging with correlation IDs, standard error handling, agent contracts, a provider-independent runtime interface and a mock runtime. No LLM, database or network access is used or required.

## Requirements

- Windows 10/11, PowerShell
- Python **3.12** (the project is pinned to `>=3.12,<3.13`)
- [uv](https://docs.astral.sh/uv/) for dependency management

> If several Pythons are installed, `python` may not be 3.12. Use the launcher: `py -3.12`.

## Setup (Windows PowerShell)

```powershell
# 1. Install uv once (any of these)
py -3.12 -m pip install --user uv        # then call it as: py -3.12 -m uv ...
# winget install --id=astral-sh.uv -e    # alternative; gives a plain `uv` command

# 2. Create the environment from the lockfile (reproducible install)
uv sync --frozen --python 3.12

# 3. Create your local configuration (never commit .env)
Copy-Item .env.example .env
```

`uv sync --frozen` installs exactly what is pinned in `uv.lock` into `.venv`. Use `uv lock` after editing dependencies in `pyproject.toml`, and commit both files. Replace `uv` with `py -3.12 -m uv` if `uv` is not on your PATH.

## Run

```powershell
uv run uvicorn run_agentic.main:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
```

The server binds to localhost only. Then open:

- Swagger UI: <http://127.0.0.1:8000/docs>
- ReDoc: <http://127.0.0.1:8000/redoc>
- OpenAPI JSON: <http://127.0.0.1:8000/openapi.json>

Add `--reload` during development. `--no-access-log` avoids duplicate lines; the app writes its own structured access log.

### Try the API

```powershell
curl.exe http://127.0.0.1:8000/api/v1/health

'{"message":"Hello, agent!"}' | Set-Content -NoNewline body.json
curl.exe -X POST http://127.0.0.1:8000/api/v1/agents/mock/execute `
  -H "Content-Type: application/json" -H "X-Correlation-ID: demo-request-001" `
  --data-binary "@body.json"
```

Every response carries an `X-Correlation-ID` header (a valid inbound value of 8–64 characters from `A-Za-z0-9._-` is reused, otherwise a UUID is generated). Every error uses one envelope:

```json
{"error": {"code": "VALIDATION_ERROR", "message": "Request validation failed.",
           "correlation_id": "…", "details": [{"loc": ["body", "message"], "msg": "…", "type": "…"}]}}
```

| Status | Code | Meaning |
|---|---|---|
| 422 | `VALIDATION_ERROR` | Invalid input (submitted values are never echoed) |
| 404 / 405 | `NOT_FOUND` / `METHOD_NOT_ALLOWED` | Unknown route / method |
| 500 | `AGENT_EXECUTION_FAILED` / `INTERNAL_ERROR` | Runtime or unexpected failure (no stack traces) |
| 504 | `AGENT_TIMEOUT` | Execution exceeded `RUN_AGENTIC_EXECUTION_TIMEOUT_SECONDS` |

## Configuration

All framework settings use the `RUN_AGENTIC_` prefix; see [.env.example](.env.example) (kept in sync with the code by a test). External tracing is disabled and cannot be enabled in M1. Vendor variables (for example `OPENAI_AGENTS_DISABLE_TRACING`) are documented separately in that file. **Never commit `.env` or API keys.**

## Security status and deployment prerequisites

M1 is a **localhost development foundation**. It has no authentication, authorization, rate limiting or request-body size limit, so it must not be exposed to a network. Before any external deployment these are mandatory (tracked in the production-readiness gate in [docs/ROADMAP.md](docs/ROADMAP.md)): request-body size limits, authentication, role-based authorization, tenant isolation, rate limiting, secret management, dependency vulnerability scanning, TLS, and the other listed items.

Safe defaults already in place: server binds to 127.0.0.1 in the documented command; `production` rejects `LOG_LEVEL=DEBUG` and turns API docs off by default; external tracing cannot be enabled; logs never contain request bodies, prompts or outputs; validation errors never echo submitted values.

## Develop

```powershell
uv run pytest --cov            # tests + coverage (fails below 90%)
uv run ruff check .            # lint
uv run ruff format --check .   # formatting (use `uv run ruff format .` to fix)
uv lock --check                # lockfile matches pyproject.toml
uv pip check                   # installed dependencies are consistent
```

## Layout

```
src/run_agentic/
  api/             FastAPI routers, schemas, middleware, exception handlers
  application/     use cases and ports (AgentRuntime interface)
  domain/          pure dataclasses and errors (no framework imports)
  infrastructure/  adapters (mock runtime; real providers arrive later)
  core/            settings, logging, correlation-ID context
tests/             unit/ and api/ tests
docs/              ROADMAP, architecture, specifications, ADRs
```

Dependencies point inward only: `api → application → domain`; `infrastructure → application/domain`. Details in [docs/architecture/overview.md](docs/architecture/overview.md) and [docs/adr/](docs/adr/).

## Repositories

- `run-agentic-core` — this repository.
- `run-agentic-studio` — Angular frontend and visual agent platform.
- `run-agentic-agents` — sample and reusable business agents.

The core never depends on business-specific agents.
