# ADR-0005: Correlation IDs and standard error envelope

Status: Accepted (M1)

## Decision
- Pure ASGI middleware reads `X-Correlation-ID` (valid pattern `^[A-Za-z0-9._-]{8,64}$`, otherwise a new UUID), binds it to a `ContextVar`, mirrors it in `scope["state"]` and returns it on every response. The state copy exists because Starlette runs the catch-all `Exception` handler *outside* user middleware.
- `execution_id` is generated separately for each execution.
- All errors return `{"error": {"code", "message", "correlation_id", "details?"}}`. Validation → 422 (`loc`, `msg`, `type` only; submitted values and Pydantic `input`/`ctx` are dropped). `AGENT_TIMEOUT` → 504. Other framework/unexpected errors → 500 with generic messages. `HTTPException` headers (for example `Allow`) are preserved.
- Logs are structured JSON with explicit non-sensitive fields; bodies, prompts and outputs are never logged; tracebacks only at `DEBUG` because exception text may contain sensitive data.

## Consequences
+ Clients and operators can correlate any request across logs and responses.
− At `INFO`, unexpected failures log only the exception type; enable `DEBUG` locally to see tracebacks.
