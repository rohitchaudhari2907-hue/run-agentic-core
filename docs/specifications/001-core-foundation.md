# Specification 001 — Core Framework Foundation (M1)

Status: implemented and verified (see ROADMAP M1).

## Scope

Python `src` layout, `pyproject.toml` + `uv.lock`, FastAPI app factory and lifespan, `pydantic-settings` configuration, structured logging with correlation IDs, global exception handling, domain agent contracts, provider-independent async `AgentRuntime`, `MockAgentRuntime`, liveness endpoint, mock execution endpoint, OpenAPI, tests, Ruff, documentation.

Out of scope: database, authentication, registry/factory, real LLM providers, orchestration, frontend.

## Endpoints

### `GET /api/v1/health` (liveness)
200 `{"status":"ok","service":"run-agentic-core","version":<str>,"environment":<str>}`. No dependency checks.

### `POST /api/v1/agents/mock/execute`
Request: `{"message": str}` — stripped, 1..`RUN_AGENTIC_MAX_INPUT_CHARS` characters, unknown fields rejected.
200: `execution_id`, `correlation_id`, `agent_id`, `agent_version`, `status` (`completed`), `output`, `duration_ms`, `usage{input_tokens,output_tokens,total_tokens}`.
Errors: 422 `VALIDATION_ERROR`, 500 `AGENT_EXECUTION_FAILED`, 504 `AGENT_TIMEOUT`.

## Cross-cutting requirements

- `X-Correlation-ID` accepted (`^[A-Za-z0-9._-]{8,64}$`) or generated; returned on every response including errors.
- Error envelope: `{"error":{"code","message","correlation_id","details?"}}`; HTTP exception headers preserved; no stack traces or submitted values.
- Settings validated: environment, log level/format, timeout (0, 600], max input (1..100000); tracing cannot be enabled.
- Domain is stdlib-only; Pydantic only at API/config boundaries.
- Execution deadline enforced; caller cancellation propagates; runtimes are stateless.

## Acceptance criteria

1. Starts on Python 3.12 bound to localhost; Swagger UI reachable at `/docs`.
2. Health returns 200; mock endpoint returns the structured response; invalid input returns the 422 envelope.
3. Correlation IDs present on all responses and isolated between concurrent requests; execution IDs unique and independent.
4. `pytest --cov` passes with ≥ 90% coverage; `ruff check` and `ruff format --check` pass; `uv lock --check` and `uv pip check` pass.
5. No paid LLM API, no secrets committed, external tracing disabled, no vendor SDK imported by the foundation.
6. ROADMAP retains every capability listed in CLAUDE.md.
