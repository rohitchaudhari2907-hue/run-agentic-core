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
uv run python -m run_agentic serve --host 127.0.0.1 --port 8000
```

`serve` is the supported launcher. It runs uvicorn on a **selector event loop**, which PostgreSQL mode needs on Windows (psycopg's async mode does not work on the default `ProactorEventLoop`; see [specification 003](docs/specifications/003-postgresql-persistence.md), decision D1). Memory mode also works with plain uvicorn (`uv run uvicorn run_agentic.main:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log`); for PostgreSQL with plain uvicorn add `--loop run_agentic.loops:selector_loop_factory`.

The server binds to localhost only. Then open:

- Swagger UI: <http://127.0.0.1:8000/docs>
- ReDoc: <http://127.0.0.1:8000/redoc>
- OpenAPI JSON: <http://127.0.0.1:8000/openapi.json>

### Storage backends

| `RUN_AGENTIC_REPOSITORY_BACKEND` | Behaviour |
|---|---|
| `memory` (default) | No database and no credentials. Agents and execution history live in the process and are **lost on restart**; run exactly one worker. Rejected when `RUN_AGENTIC_ENVIRONMENT=production`. |
| `postgresql` | Agents, versions and execution history are stored in PostgreSQL 17 (schema `run_core`). Requires the `RUN_AGENTIC_DATABASE_*` settings for the **application role** and a database migrated to revision `0001`. |

In PostgreSQL mode the application never falls back to memory and never migrates. At startup it verifies, in order, that the database is reachable with valid credentials, that the runtime role is **not** over-privileged (no superuser, no CREATE on the database or schemas) and that the schema revision is exactly `0001`; only then does it reconcile stale executions and serve. A failure stops the process with one sanitised reason: `DATABASE_UNAVAILABLE`, `DATABASE_AUTH_FAILED`, `DATABASE_SCHEMA_MISSING`, `DATABASE_SCHEMA_INCOMPATIBLE` or `DATABASE_ROLE_TOO_PRIVILEGED`. Create roles and migrate explicitly: [docs/database/setup.md](docs/database/setup.md).

`GET /api/v1/health` is liveness (never touches the database). `GET /api/v1/health/ready` checks the selected backend within `RUN_AGENTIC_READINESS_TIMEOUT_SECONDS` and returns the standard 503 `NOT_READY` envelope when the database is unreachable or the schema is wrong; it recovers on its own when connectivity returns.

The 18-step demonstration (`powershell -ExecutionPolicy Bypass -File scripts\demo\m3_demo.ps1`, test database only) and the Windows operating guide are in [docs/database/operations.md](docs/database/operations.md).

Operator command (independent of the automatic startup reconciliation): `uv run python -m run_agentic reconcile-executions [--dry-run] [--grace-seconds N]` marks executions that stayed RUNNING past their deadline plus grace as `interrupted` (the outcome is unknown; agents are never re-run).

`--reload` is available with plain uvicorn during development. `--no-access-log` avoids duplicate lines; the app writes its own structured access log.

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

### Agent management (M2)

> **In memory mode (the default) registry data is lost when the server stops and lives in a single process:** run exactly one worker, otherwise each process has its own registry. Use `RUN_AGENTIC_REPOSITORY_BACKEND=postgresql` for durable, multi-process-safe storage (see *Storage backends*).

Register, publish and run an agent with the built-in `mock` runtime (see [specification 002](docs/specifications/002-agent-management.md) for every endpoint):

```powershell
$base = "http://127.0.0.1:8000/api/v1"
$cfg = @{ display_name="Demo"; description="demo"
          input_schema=@{type="object"; properties=@{text=@{type="string"}}; required=@("text")}
          output_schema=@{type="object"}; runtime_config=@{} }
$agent = Invoke-RestMethod "$base/agents" -Method Post -ContentType "application/json" `
  -Body (@{ key="demo-agent"; runtime_type="mock"; config=$cfg } | ConvertTo-Json -Depth 10)
$id = $agent.agent.id
Invoke-RestMethod "$base/agents/$id/versions/1/publish" -Method Post -ContentType "application/json" `
  -Body (@{ expected_revision=$agent.version.revision } | ConvertTo-Json)
Invoke-RestMethod "$base/agents/$id/execute" -Method Post -ContentType "application/json" `
  -Body (@{ input=@{ text="hello" } } | ConvertTo-Json)
```

Key rules: versions are `DRAFT → PUBLISHED → ARCHIVED`; published versions are immutable (create a new draft to change them); every mutation sends the `revision` it last saw (409 `VERSION_CONFLICT` if stale); the default version is the highest published one (archiving it falls back to the next); only the `standalone` role is supported until M6. `GET /api/v1/runtimes` lists runtime types, config schemas and registered Python handlers.

**Custom Python agents** are registered by the host application in code, never through the API:

```python
from run_agentic.application.python_handlers import HandlerRequest, HandlerResult
from run_agentic.main import create_app


async def my_handler(request: HandlerRequest) -> HandlerResult:
    return HandlerResult({"text": str(request.input["text"]).upper()})


app = create_app(python_handlers={"my-handler": my_handler})  # then use runtime_type "python",
# runtime_config {"handler": "my-handler"}
```

Schemas use a restricted JSON Schema 2020-12 subset (no `$ref`, no `pattern`); see the specification. Large validations use a bounded worker pool (`RUN_AGENTIC_MAX_CONCURRENT_VALIDATIONS`); validation and trusted handlers still cannot be force-interrupted by the timeout, which is tracked in the production-readiness gate.

## Configuration

All framework settings use the `RUN_AGENTIC_` prefix; see [.env.example](.env.example) (kept in sync with the code by a test). External tracing is disabled and cannot be enabled in M1. Vendor variables (for example `OPENAI_AGENTS_DISABLE_TRACING`) are documented separately in that file. **Never commit `.env` or API keys.**

## Security status and deployment prerequisites

The service is a **localhost development foundation**. It has no authentication, authorization or rate limiting, so it must not be exposed to a network. Request bodies are limited on the stream (default 1 MiB, `RUN_AGENTIC_MAX_REQUEST_BODY_BYTES`), but a reverse-proxy limit is still required. Before any external deployment these are mandatory (tracked in the production-readiness gate in [docs/ROADMAP.md](docs/ROADMAP.md)): authentication, role-based authorization, tenant isolation, rate limiting, secret management, dependency vulnerability scanning, TLS, and the other listed items.

Safe defaults already in place: server binds to 127.0.0.1 in the documented command; `production` rejects `LOG_LEVEL=DEBUG` and turns API docs off by default; external tracing cannot be enabled; logs never contain request bodies, prompts or outputs; validation errors never echo submitted values.

## Develop

```powershell
uv run pytest --cov            # tests + coverage (fails below 90%); only tests/ is collected
uv run ruff check .            # lint
uv run ruff format --check .   # formatting (use `uv run ruff format .` to fix)
uv lock --check                # lockfile matches pyproject.toml
uv pip check                   # installed dependencies are consistent
```

## Layout

```
src/run_agentic/
  api/             FastAPI routers, schemas, middleware, exception handlers, composition root
  application/     use cases and ports (AgentRuntime, AgentRepository, SchemaValidator, ...)
  domain/          pure dataclasses, lifecycle rules and errors (standard library only)
  infrastructure/  adapters (in-memory and PostgreSQL repositories, JSON Schema, mock/python runtimes)
  core/            settings, logging, correlation-ID context
tests/             unit/, contract/ (repository contract suite), api/ and support/ (test-only handlers)
docs/              ROADMAP, architecture, specifications, ADRs
```

Dependencies point inward only: `api → application → domain`; `infrastructure → application/domain`. Details in [docs/architecture/overview.md](docs/architecture/overview.md) and [docs/adr/](docs/adr/).

## Versioning

The **framework release version** (currently `0.3.0`) is defined once, in `src/run_agentic/__init__.py`; `pyproject.toml` reads it dynamically and the health endpoint and OpenAPI document report it. It is unrelated to **agent version numbers** (`1, 2, 3 …` per agent), which are managed through the Agent Management API.

## Repositories

- `run-agentic-core` — this repository.
- `run-agentic-studio` — Angular frontend and visual agent platform.
- `run-agentic-agents` — sample and reusable business agents.

The core never depends on business-specific agents.
