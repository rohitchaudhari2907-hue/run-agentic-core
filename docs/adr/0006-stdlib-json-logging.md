# ADR-0006: Standard-library logging with a JSON formatter

Status: Accepted (M1)

## Context
Structured logs with correlation IDs are required; adding dependencies needs justification.

## Decision
Use `logging` with a small `JsonFormatter` (and a console formatter for local use) plus a filter that injects the correlation ID. Uvicorn's loggers are routed through the same handler; its access log is replaced by the application's access log line.

## Consequences
+ No extra dependency; uniform output across app and server.
− Fewer features than `structlog` (processors, bound loggers). Revisit if OpenTelemetry log correlation or richer context binding is needed.
