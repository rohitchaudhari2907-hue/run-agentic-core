# Architecture Overview (M1)

RUN Agentic Core is a **modular monolith** following pragmatic Clean Architecture. See ADR-0001.

```
            HTTP
              │
   ┌──────────▼───────────┐   api            FastAPI routers, Pydantic schemas,
   │         api          │                  middleware, exception handlers
   └──────────┬───────────┘
   ┌──────────▼───────────┐   application    use cases, ports (AgentRuntime Protocol)
   │     application      │
   └──────────┬───────────┘
   ┌──────────▼───────────┐   domain         AgentDefinition, AgentInput, AgentResult,
   │        domain        │                  ExecutionContext, errors (stdlib only)
   └──────────▲───────────┘
   ┌──────────┴───────────┐   infrastructure adapters implementing ports
   │    infrastructure    │                  (MockAgentRuntime; OpenAI/Anthropic/DB later)
   └──────────────────────┘
        core: settings, logging, correlation-ID context (cross-cutting, no business logic)
```

**Rules.** `domain` imports nothing from the other layers or from vendors. `application` imports only `domain`. `infrastructure` implements `application` ports. `api` wires everything together in `api/dependencies.py` (composition root) and may use `domain` types in contracts. `core` is importable by all layers but contains no business rules. Pydantic is used only at API and configuration boundaries; domain models are frozen dataclasses.

## Request flow: `POST /api/v1/agents/mock/execute`

1. `CorrelationIdMiddleware` accepts or generates a correlation ID, binds it to a `ContextVar`, stores it in `scope["state"]`, adds `X-Correlation-ID` to the response and writes one access log line.
2. FastAPI validates the body (`MockExecuteRequest`); the configurable maximum length is checked in the handler. Failures become the standard error envelope (422) with no submitted values.
3. The handler builds an `ExecutionContext` (new `execution_id`, the correlation ID, a monotonic deadline from `RUN_AGENTIC_EXECUTION_TIMEOUT_SECONDS`).
4. `ExecuteAgentUseCase` runs the injected `AgentRuntime` under `asyncio.timeout`. Deadline expiry → `AgentTimeoutError` (504 `AGENT_TIMEOUT`); other runtime exceptions → `AgentExecutionError` (500); caller cancellation propagates untouched.
5. The handler maps the result to `MockExecuteResponse`.

## Execution context

`ExecutionContext` is an immutable per-execution dataclass: `execution_id`, `correlation_id`, `deadline`, read-only `metadata`. There is no shared mutable state between executions. It is designed to gain optional fields (tenant, parent execution, shared state handle, checkpoint, budgets) without breaking runtimes; none of those exist yet.

## Error and logging conventions

- One error envelope for all non-2xx responses (see README); stable `code` values; correlation ID always present, including for unhandled exceptions (handled outside the middleware, so the ID travels via `scope["state"]`).
- Logs are single-line JSON (or console format locally) and carry only explicit non-sensitive fields: IDs, method, path, status, duration, error type. Request bodies, prompts and outputs are never logged. Tracebacks are logged only at `DEBUG`.

## Known extension points

`AgentRuntime` (providers), `Settings` (new `RUN_AGENTIC_*` fields), `api/v1/router.py` (new routers). Future persistence, registry and auth plug in through new application ports and FastAPI dependencies.
