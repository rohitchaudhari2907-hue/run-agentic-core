# ADR-0010: Runtime registry, AgentFactory and trusted Python handlers

Status: Accepted (M2)

## Context
The execution engine must run agents of different runtime types without modification, and the framework must support custom Python agents without allowing arbitrary code execution.

## Decision
- `AgentFactory` is an immutable mapping of runtime type → `RuntimeProvider` (`describe`, `validate_config`, `create_runtime`). `create_runtime` returns a stateless runtime bound to an immutable version snapshot, so the M1 `AgentRuntime` protocol and `ExecuteAgentUseCase` are reused unchanged (a use case instance is created per execution). New runtimes (LLM, M4) are new providers registered at the composition root.
- Providers and the `PythonHandlerRegistry` are supplied by the host application via `create_app(...)` and **frozen before serving**. There is no HTTP API to register either.
- Custom Python agents are async callables registered by key in code. Configurations can only *name* a registered key (`^[a-z][a-z0-9_-]{1,63}$`, no dots). No user-supplied import path is ever resolved; `eval`, `exec`, `compile`, `__import__`, `importlib` are forbidden in `src` by an architecture test. Handlers are trusted, in-process, must be stateless, and cannot be force-interrupted by the timeout.
- The overall deadline starts at request start and covers input validation, runtime creation, execution and output validation; it is never reset. Because `asyncio` timeouts fire only at `await` points, the use case also checks the remaining time explicitly before starting the runtime and before validating the output, so a runtime never starts after the deadline and a late result is reported as `AGENT_TIMEOUT`. Cancellation propagates.
- Business handlers never live in the core; tests use fixture handlers.

## Consequences
+ Extensible without touching the engine; no arbitrary code execution surface.
− A misbehaving trusted handler that blocks the event loop (or burns CPU) cannot be stopped; the timeout is reported after it returns. Hard isolation is a production-readiness item.
