# Architecture Overview (v0.6.0)

RUN Agentic Core is a **modular monolith** following pragmatic Clean Architecture. See ADR-0001.

```
            HTTP
              |
   +----------v-----------+   api            FastAPI routers, Pydantic schemas, middleware,
   |         api          |                  exception handlers, composition root
   +----------+-----------+
   +----------v-----------+   application    use cases (registry, execution), ports (AgentRuntime,
   |     application      |                  AgentRepository, SchemaValidator, RuntimeProvider),
   |                      |                  LlmGateway, ToolInvoker, prompt and tool services
   +----------+-----------+                  AgentFactory, Python handler registry
   +----------v-----------+   domain         Agent, AgentVersion, AgentConfig, lifecycle rules,
   |        domain        |                  frozen JSON, ExecutionContext, errors (stdlib only)
   +----------^-----------+
   +----------+-----------+   infrastructure adapters implementing ports: in-memory repository,
   |    infrastructure    |                  JSON Schema adapter, mock/python/llm runtimes,
   +----------------------+                  provider, REST/MCP and PostgreSQL adapters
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

`ExecutionContext` is an immutable per-execution dataclass: `execution_id`, `correlation_id`, `deadline`, read-only `metadata`, and two optional per-execution objects, `attempts` (M4) and `tools` (M5). Since M6 Phase 2 it also carries `parent`, `call_stack`, `agents` and `tree`; `tree` (the delegation count and run budget of one supervisor run) is the only state shared between executions.

## Error and logging conventions

- One error envelope for all non-2xx responses (see README); stable `code` values; correlation ID always present, including for unhandled exceptions (handled outside the middleware, so the ID travels via `scope["state"]`).
- Logs are single-line JSON (or console format locally) and carry only explicit non-sensitive fields: IDs, method, path, status, duration, error type. Request bodies, prompts and outputs are never logged. Tracebacks are logged only at `DEBUG`.

## Known extension points

`AgentRuntime` and `RuntimeProvider`, the repository ports, `LlmProviderClient`, tool executors, `Settings` (new `RUN_AGENTIC_*` fields) and `api/v1/router.py`. Authentication will plug in through application ports and FastAPI dependencies.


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

## M3: Persistence and execution history

`RUN_AGENTIC_REPOSITORY_BACKEND` selects in-memory or PostgreSQL adapters behind the same ports; there is no fallback between them. PostgreSQL mode verifies connectivity, role privileges and the exact schema revision (`0003`) at startup, never migrates, and runs on a selector event loop. History records identifiers, versions, status, timing, usage and safe codes, never inputs or outputs. The start record is written before the runtime runs and fails closed; stale `running` rows are marked `interrupted` and never replayed (ADR-0012 to ADR-0015).

## M4: LLM gateway

The `llm` runtime calls `LlmGateway`, which owns routing, retries, fallback, deadline slicing, budgets and cost. Each adapter (`fake`, OpenAI Responses, Anthropic Messages, Bedrock Converse) makes exactly one request per `invoke`. Each attempt is recorded `in_flight` before dispatch. Live provider behaviour is unverified (ADR-0016, ADR-0017).

## M5: Prompts and tools

```
 AgentConfig ── pins exact versions ──▶ prompt registry ──▶ PromptPinService ──▶ llm runtime
             └─ pins exact versions ──▶ tool registry   ──▶ ToolInvoker ──▶ Python │ REST │ MCP executors
                                                             │ allowlist, policy, schemas, time slice
                                                             └─ record before dispatch, never replay
```

Only trusted Python handlers call tools; no model receives a tool or a tool result. REST and MCP reach only operator-named connections. Tool output is untrusted data (ADR-0018, ADR-0019).

## M6: Orchestration (Phases 1 to 7 implemented)

Implemented: the `supervisor` and `specialist` roles, `AgentConfig.delegates` pins, the `workflow` runtime declaration (`domain/orchestration.py`), publication checks (`DelegatePinService`, `AgentRepository.find_version`) and, in memory mode, delegation through `AgentDelegator`: sequential, conditional and parallel workflow steps, nested supervisors and a terminal handoff (`WorkflowRuntime`). The run's `RunTree` holds the shared counters, the budget and the working-delegate places; only leaf delegates take a place. Children run through the same use case; `DelegationRepository` stores the child record with its parent link in one step and resolves the delegation with the child's terminal write. Without that store (PostgreSQL) a supervisor is refused before anything is recorded.

```
 workflow runtime │ Python supervisor ──▶ AgentDelegator ──▶ ExecuteRegisteredAgentUseCase (child)
                                              │ pins, availability, limits, schema, time slice
                                              └─ delegation record: created → started → resolved
```

Since Phases 4 to 6 the same tree runs on PostgreSQL (`agent_delegations`, revisions `0004`-`0006`), with opt-in pre-dispatch retries, declared compensation, request idempotency, and checkpoint-and-resume of declarative workflows (runs, `workflow_checkpoints`, fencing). The acceptance review is section 17 of the specification.

See [specification 006](../specifications/006-orchestration.md) and ADR-0020 to ADR-0022.
