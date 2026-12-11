# Architecture Overview (M1 + M2)

RUN Agentic Core is a **modular monolith** following pragmatic Clean Architecture. See ADR-0001.

```
            HTTP
              |
   +----------v-----------+   api            FastAPI routers, Pydantic schemas, middleware,
   |         api          |                  exception handlers, composition root
   +----------+-----------+
   +----------v-----------+   application    use cases (registry, execution), ports (AgentRuntime,
   |     application      |                  AgentRepository, SchemaValidator, RuntimeProvider),
   +----------+-----------+                  AgentFactory, Python handler registry
   +----------v-----------+   domain         Agent, AgentVersion, AgentConfig, lifecycle rules,
   |        domain        |                  frozen JSON, ExecutionContext, errors (stdlib only)
   +----------^-----------+
   +----------+-----------+   infrastructure adapters implementing ports: in-memory repository,
   |    infrastructure    |                  JSON Schema adapter, mock/python runtime providers,
   +----------------------+                  MockAgentRuntime (OpenAI/Anthropic/PostgreSQL later)
        core: settings, logging, correlation-ID context (cross-cutting, no business logic)
```

**Rules.** `domain` imports nothing from the other layers or from vendors. `application` imports only `domain`. `infrastructure` implements `application` ports. `api` wires everything together in `api/container.py` and `api/dependencies.py` (composition root) and may use `domain` types in contracts. `core` is importable by all layers but contains no business rules. Pydantic is used only at API and configuration boundaries; domain models are frozen dataclasses.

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


## M2: Agent Management

```
 create_app(settings, python_handlers=…, runtime_providers=…)   (host application, at startup)
        │ build_container: InMemoryAgentRepository, JsonSchemaValidatorAdapter,
        │                  frozen PythonHandlerRegistry, AgentFactory(mock, python, …)
        ▼
 /agents… ──▶ AgentRegistryService ──▶ AgentRepository (port) ──▶ in-memory adapter or PostgreSQL adapter (M3)
 /agents/{id}/execute ──▶ ExecuteRegisteredAgentUseCase
        resolve one immutable version snapshot ─▶ freeze + validate input ─▶ AgentFactory.create_runtime
        ─▶ M1 ExecuteAgentUseCase (timeout, errors, cancellation) ─▶ validate output
```

- **Identity vs. version vs. runtime vs. role.** `Agent` (UUID + immutable key + runtime type + role) is separate from numbered `AgentVersion`s holding an immutable-once-published `AgentConfig` (ADR-0007).
- **Immutability.** Configurations and payloads are deeply frozen JSON; repositories return frozen objects, so executions share snapshots safely. Published/archived versions never change.
- **Concurrency.** Atomic repository operations with optimistic revisions; races produce exactly one winner (ADR-0008).
- **Extensibility.** New runtime types register as `RuntimeProvider`s at the composition root; the execution engine is untouched. Python handlers are an explicit, frozen allowlist (ADR-0010).
- **Validation.** Restricted JSON Schema behind a port; limits and honest CPU-bound caveats in ADR-0009.
- **Deadline and resources.** One deadline from request start covers input validation, runtime creation, execution and output validation, with explicit expiry checks between stages. Large validations use a bounded worker pool whose slots are held until the work really ends; the pool is released at application shutdown.
- **Limits of M2.** In-memory data is lost on restart; single process; no authentication; handlers and CPU-bound validation cannot be force-interrupted. See specification 002 §11.

Full specification: [002-agent-management.md](../specifications/002-agent-management.md).
