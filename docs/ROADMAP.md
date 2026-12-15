# RUN Agentic Solution — Master Roadmap

Status legend: ✅ implemented and verified · 🟨 in progress · ⬜ planned. Nothing is marked ✅ unless it is implemented and verified by tests or an executed check. Last updated at M6 Phase 7 (version 0.6.0 prepared locally). **v0.5.0 is released** (tag `v0.5.0` at `034bc04`, merged to `main`); M4 **live-provider acceptance is pending** and the development database `run_agentic_db` has not been migrated (operator follow-ups, see M3 and M4).

Repositories: **core** = `run-agentic-core` (framework, APIs, runtime, SDK) · **studio** = `run-agentic-studio` (Angular UI) · **agents** = `run-agentic-agents` (sample and business agents). The core never depends on `agents`; client-specific code stays out of the core.

## Milestone overview and dependencies

| ID | Milestone | Repo | Depends on | Status |
|---|---|---|---|---|
| M1 | Core Framework Foundation | core | — | ✅ |
| M2 | Agent Management | core | M1 | ✅ |
| M3 | Persistence and Execution History | core | M1 | ✅ (test-database scope) |
| M4 | LLM Gateway and Providers | core | M2 (M3 for usage storage) | 🟨 (v0.4.0 released; live acceptance pending) |
| M5 | Prompt and Tool Management | core | M2, M3 | ✅ (test-database and loopback scope; released as v0.5.0) |
| M6 | Orchestration | core | M2, M3, M4, M5 | 🟨 (Phase 6 of 7) |
| M7 | Knowledge and Memory | core | M3, M4 | ⬜ |
| M8 | Security and Governance | core | M3 (auth foundations start earlier, see below) | ⬜ |
| M9 | Observability and Evaluation | core | M3, M4, M6 | ⬜ |
| M10 | Deployment, Versioning and SDK | core | M2, M3, M5, M6 | ⬜ |
| S1–S6 | RUN Agentic Studio | studio | matching core APIs (see Studio) | ⬜ |
| A1–A3 | Sample and Business Agents | agents | M2, M4, M5, M6 | ⬜ |

Sequencing notes: M8 authentication/tenant context should be introduced before any multi-user deployment and before M10 publishing; tenant identity is added to `ExecutionContext` at that point. Execution limits (timeout) exist from M1; turn/recursion limits arrive with M4/M6. Studio work starts only after the matching APIs are stable.

---

## M1 — Core Framework Foundation ✅
**Acceptance:** see [docs/specifications/001-core-foundation.md](specifications/001-core-foundation.md).

- ✅ `src/run_agentic` layout, `pyproject.toml`, `uv.lock`, Ruff, pytest, coverage
- ✅ FastAPI app factory, lifespan, Swagger/OpenAPI
- ✅ `pydantic-settings` configuration, `.env.example`
- ✅ Structured logging, correlation IDs (core part of *Monitoring: structured application logging, correlation IDs*)
- ✅ Global exception handling, standard error envelope
- ✅ Agent definition/input/result contracts, `ExecutionContext`
- ✅ Provider-independent async `AgentRuntime` port; **Mock runtime** (part of *LLM Management*)
- ✅ Execution timeout enforcement (part of *Security: execution limits*)
- ✅ `GET /api/v1/health` (liveness), `POST /api/v1/agents/mock/execute`
- ✅ README (Windows), architecture overview, ADRs 0001–0006

## M2 — Agent Management (core) ✅
**Acceptance:** see [docs/specifications/002-agent-management.md](specifications/002-agent-management.md). Data is **in memory and lost on restart**; PostgreSQL arrives in M3 behind the same `AgentRepository` port.

Scope note: the `supervisor` and `specialist` roles were rejected in M2. Since M6 Phase 1 they can be registered and published, and since Phase 2 supervisors execute in memory mode only, so both capabilities stay open and are not part of M2 completion.

- ✅ Agent Registry (register, get, list/search/paginate, drafts, versions, publish, archive)
- ✅ Agent Factory and runtime registry (`mock` and `python` runtimes; extensible providers)
- ✅ Agent configuration (configuration-driven agents; unimplemented settings rejected)
- ✅ Custom Python agents (trusted, explicitly registered, frozen allowlist; no dynamic imports)
- 🟨 Supervisor agents (registered and published with exact delegate pins; execute in memory mode since M6 Phase 2 and on PostgreSQL since Phase 4)
- 🟨 Specialist sub-agents (directly executable; delegated to in memory mode since M6 Phase 2)
- ✅ Agent versioning (immutable published versions, default-version selection, archive fallback)
- ✅ Structured input and output schemas (restricted JSON Schema 2020-12, bounded validation)
- ✅ Agent lifecycle management (DRAFT / PUBLISHED / ARCHIVED, optimistic concurrency)
- ✅ Request-body size limit on the ASGI stream (application level; see production gate)
- ✅ ADRs 0007–0011, specification 002

## M3 — Persistence and Execution History (core) ✅ (released as v0.3.0)
**Specification:** [003-postgresql-persistence.md](specifications/003-postgresql-persistence.md) (accepted, v0.3.0). **Release scope:** verified on PostgreSQL 17 using `run_agentic_test`. Backup creation and archive inspection passed; a restore rehearsal and deployment to the development database `run_agentic_db` are outstanding operator steps (tracked below). **Progress:** Phases 0–7 done: dependencies, bootstrap, settings and redaction, the Windows event-loop spike (verified against the test database), execution history with in-memory adapters (Phase 2, memory-backed tests) and the SQLAlchemy models plus Alembic migration `0001` (Phase 3) and `PostgresAgentRepository` passing the unchanged M2 repository contract plus the search/sort/paging contract (Phase 4), and `PostgresExecutionHistoryRepository` passing the shared history contract with real-database race, reconciliation and reopen tests (Phase 5); Phases 3–5 are verified on the disposable PostgreSQL test database. Phase 6 wiring: the application selects PostgreSQL storage, verifies connectivity, role privileges and schema revision `0001` at startup, serves readiness, and runs from the selector-loop launcher (verified with a live server process against `run_agentic_test`); Phase 7: the 18-step demonstration (PowerShell script and automated test, both 18/18), the acceptance review (all 13 criteria met on the test database; outstanding operator items: migrating `run_agentic_db` and rehearsing a restore), ADRs 0012–0015 and operating docs are done. **Not yet demonstrated:** restoring a backup into a separate database. The release (version number, merge, tag `v0.3.0`) is done.

**Acceptance:** PostgreSQL 17 schema managed by Alembic migrations; repositories behind application ports; execution records persisted and queryable; readiness endpoint checks the database; tests run against a real PostgreSQL instance.

- ✅ PostgreSQL 17, SQLAlchemy 2 (async), Alembic migrations (migration 0001 verified on the test database)
- ✅ Persistent registry storage for M2 entities (verified end to end through the application on the PostgreSQL test database)
- ✅ Execution history (recorded, queried and reconciled through the live application on the test database)
- ✅ Health readiness endpoint (database and schema check verified, including outage and recovery)
- ✅ Environment-specific configuration for databases (settings, validation, redaction and PostgreSQL startup verified)
- ⬜ Operator follow-ups: apply migration `0001` to `run_agentic_db` (after an owner-role backup) and rehearse a restore into a separate database

## M4 — LLM Gateway and Providers (core) 🟨 (v0.4.0 released; live acceptance pending)
**Specification:** [004-llm-gateway.md](specifications/004-llm-gateway.md) · ADR-0016 (gateway, provider SDKs, decision D3), ADR-0017 (attempt history and crash boundary, revision 0002).

**Progress:** Phase 1 (domain, gateway, fake provider, `llm` runtime, configuration checks, the error/retry/fallback matrix), Phase 2 (revision `0002`, durable attempts, history API, reconciliation) and Phase 3 (the direct OpenAI Responses API adapter) Phase 4 (the Anthropic Messages adapter) and Phase 5 (the Amazon Bedrock Converse adapter) are implemented and verified **offline**, on memory and on the PostgreSQL test database (`run_agentic_test`, left at revision `0002`). **No live provider call has ever been made:** the OpenAI and Anthropic adapters are verified only against mocked HTTP transports with dummy keys, and the Bedrock adapter against the real AWS SDK with the HTTP send mocked and no AWS access possible; the opt-in live smoke tests are plan items, not run (they need explicit billing approval). Phase 6 (end-to-end demo `scripts/demo/m4_demo.py`, opt-in live smoke harness, acceptance review in specification 004 section 10, documentation, version `0.4.0` on the branch) is verified offline. **Released as v0.4.0** (merged to `main`, tag `v0.4.0` at `71d60fd`). M4 stays 🟨 because the acceptance sentence below requires a live provider. Per-provider status: fake ✅ verified · OpenAI 🟨 offline-verified, live unverified · Anthropic 🟨 offline-verified, live unverified · Bedrock 🟨 offline-verified, live unverified. The development database `run_agentic_db` has not been migrated. **Open operator follow-ups:** the live acceptance run of at least one provider (explicit billing approval required) and migrating `run_agentic_db` (owner-role backup first; a migration now runs through `0003`).

**Acceptance:** one provider-independent gateway serves mock and at least one live provider; routing and fallback are configuration-driven; token usage and cost are recorded per execution; budgets and max-turn/recursion limits are enforced. Live provider tests are opt-in and require explicit billing approval.

- 🟨 Provider-independent LLM Gateway (port, gateway and fake provider verified; no live adapter yet)
- 🟨 OpenAI integration (direct Responses API adapter per D3; offline-verified with a mocked transport; live behaviour unverified; the Agents SDK is not used, ADR-0021)
- 🟨 Anthropic integration (Messages API adapter; offline-verified with a mocked transport; live behaviour unverified; no temperature, see specification 004 section 8.1)
- 🟨 Extensible AWS Bedrock integration (Converse adapter on `aiobotocore`; native structured output instead of the planned forced tool use; offline-verified against the real SDK with mocked AWS; live behaviour unverified; the Converse API reports no model identity, see specification 004 section 8.2)
- ✅ Model configuration (versioned `runtime_config`; draft, publish and execution checks verified offline)
- 🟨 Model routing (static ordered routes from the published version; verified with the fake provider)
- 🟨 Model fallback policies (double opt-in, only after rate limit, quota or outage; verified with the fake provider)
- 🟨 Token usage tracking (provider-reported, unknown distinct from zero, persisted per attempt and execution; verified with the fake provider)
- 🟨 Execution budgets (worst-case pre-flight per attempt; verified with the fake provider)
- 🟨 Cost management (estimates from an operator price table, labelled and never presented when usage or price is unknown; the price loader and unit conversion are fully tested; no real provider prices have been loaded or checked)
- 🟨 Maximum turns and recursion limits (M4 fixes one turn; recursion limits move to M6)

## M5 — Prompt and Tool Management (core) ✅ (acceptance met; released as `v0.5.0` (tag at `034bc04`, merged to `main`))
**Specification:** [005-prompt-and-tool-management.md](specifications/005-prompt-and-tool-management.md) · ADR-0018 (pinned prompt and tool references), ADR-0019 (tool execution security, invocation records, revision 0003). **Progress:** Phase 0 (specification, ADRs, assumption checks, roadmap and CLAUDE.md sync) **Phase 1 (the prompt registry, memory mode only)** and **Phase 2 (llm agents pin an exact prompt version)** are done and verified, as is **Phase 3 (user templates; the three adapters verified offline only)** (Phase 2: 1906 passed, 3 skipped, 97.56% branch coverage on `run_agentic_test`; details in specification 005 sections 14-15). **Phase 4 (tool registry, Python tools and invocation core)** and **Phase 5 (agents pin and call tools)** are done and verified in memory mode (specification 005 sections 17-18), as are **Phase 6 (REST tools through operator-named connections)** (section 19) and **Phase 7 (MCP tools over Streamable HTTP)** (section 20), both verified against loopback services only. **Phase 8 (revision `0003`, PostgreSQL storage for prompts, tools and tool calls)** is done and verified on `run_agentic_test` (section 21); `run_agentic_db` has not been migrated. **Phase 9 (repeatable demonstration, walkthrough, acceptance review, version `0.5.0`)** is done; the review maps every item below to tests and demo steps (specification 005 section 22). **Dependencies:** the roadmap requires M2 and M3 only. M5 does **not** depend on M4 live acceptance or on migrating `run_agentic_db`; it is verified on memory and on `run_agentic_test`. Two couplings are tracked: Phase 3 (`user_text`) edits the OpenAI, Anthropic and Bedrock adapters whose live behaviour is unverified (offline verification only), and Phase 8 added revision `0003`, so a later `run_agentic_db` migration runs through `0003`. Out of M5 by decision: a model-driven tool loop (since moved to the tracked later items) and recursion limits (M6), approval workflows, authentication, roles and tenants (M8), tool traces and metrics (M9), a standalone tool-invoke endpoint, stdio MCP.

**Acceptance:** prompts and tools are registered, versioned and referenced by agents; tool arguments and outputs are validated; tool permissions and allowlists are enforced; MCP and REST tools work against test servers.

- ✅ Prompt Registry; system prompts; prompt variables (verified in memory mode and on PostgreSQL)
- ✅ User prompt templates (Phase 3; verified offline, live provider behaviour unverified)
- ✅ Prompt versioning; published prompt versions; prompt testing (dry-run render and agent pinning; memory mode and PostgreSQL)
- ✅ Tool Registry (memory mode and PostgreSQL)
- ✅ Python function tools (agents call pinned tools)
- ✅ REST API tools (named connections; loopback services only; no TLS or remote host)
- ✅ MCP server integrations (Streamable HTTP only, named connections; loopback servers only; stdio not supported)
- ✅ Tool input and output validation (Python, REST and MCP tools)
- ✅ Tool permissions (per-agent-version allowlist; no roles or tenants until M8)
- ✅ Tool execution policies (enabled kinds, approval refusal, size, count and time limits in the core)
- ✅ Treatment of tool output as untrusted content (size-capped, schema-checked, never logged or stored; no model receives it in M5)

## M6 — Orchestration (core)
**Acceptance:** workflows combining sequential, parallel and conditional steps, handoffs and nested workflows run under shared context with timeouts and retries; interrupted runs resume from checkpoints; idempotency keys prevent duplicate side effects. LangGraph is evaluated at the start of this milestone (ADR) and adopted only if justified.

**Specification:** [006-orchestration.md](specifications/006-orchestration.md) · ADR-0020 (LangGraph evaluated, not adopted), ADR-0021 (delegation contract), ADR-0022 (recovery, retries, checkpoints and duplicate protection). **Branch:** `feature/m6-orchestration` from `v0.5.0`. **Status:** ✅ verified (version `0.6.0` prepared locally; tag, merge and push are the owner's decision). **Progress:** Phase 0 (design, offline spike) accepted. Phase 1 (roles, delegate pins, `workflow` declaration and publication checks) is implemented and verified in memory and on the test database, without a migration. Phase 2 (sequential delegation, `request.agents`, operator disablement, limits, shared budget, parent/child history) is implemented and verified **in memory mode only**; a memory-mode history is lost on restart (PostgreSQL mode: Phase 4). Phase 3 (conditional steps, bounded parallel groups, terminal handoff, nested supervisors, tree-wide concurrency, lower supervisor limits, offline conditional routing) is implemented and verified **in memory mode only**. Phase 4 (revision `0004`, `agent_delegations`, supervisors on PostgreSQL, parent/child lookup, tree reconciliation, concurrency and real-process crash tests) is implemented and verified on `run_agentic_test`, left at `0004`; and committed locally. Phase 5 (revision `0005`, opt-in delegation retries only on positive evidence that the handler never started, `on_error` and declared compensation, linked attempt and compensation records) is implemented and verified in memory and on `run_agentic_test`, and committed locally. Phase 6 (revision `0006`: runs, checkpoints, request-key idempotency via `Idempotency-Key`, durable budget reservations, `POST /api/v1/executions/{id}/resume` for declarative workflows) is implemented and verified in memory and on `run_agentic_test` (left at `0006`, including real host-process kills and concurrent processes); and committed locally. Phase 7 (end-to-end demonstration `scripts\demo\m6_demo.ps1`, acceptance review, beginner guide, version `0.6.0`) is implemented and verified; the acceptance review, which maps every criterion below to a named test or demo step, is [specification 006, section 17](specifications/006-orchestration.md). Version `0.6.0` is prepared locally and is **not tagged, merged or pushed**. `run_agentic_db` is not migrated and live-provider acceptance is pending (separate follow-ups).

The acceptance phrase "idempotency keys prevent duplicate side effects" is met in M6 by two separate mechanisms, *request deduplication* (a repeated request starts nothing) and *completed-step reuse* (a resume does not repeat a successful step). Neither is *external side-effect deduplication*, which only a target can provide and which M6 does not include; a fresh submission can repeat a side effect (specification 006, section 11).

- ✅ Supervisor-based orchestration (memory and PostgreSQL)
- ✅ Sequential execution
- ✅ Parallel execution (bounded, tree-wide cap)
- ✅ Conditional execution (an invalid route starts no downstream specialist)
- ✅ Agent handoffs (terminal handoff)
- ✅ Nested workflows (a nested supervisor is one opaque step to a resume)
- ✅ Shared execution context (one correlation ID, deadline, tree limits and budget across the tree; no model-visible shared memory, M7)
- ✅ State management (run states and fencing; declarative workflows)
- ✅ Checkpointing and resume (declarative workflows only; Python supervisors delegate but are not resumable; retention gates the resume claim)
- ✅ Timeout and retry policies (each execution has its own timeout; retries have one owner each: the gateway for model attempts, the orchestrator only before a handler provably started; tool calls are not retried)
- ✅ Failure recovery (reconciliation, blocked runs, resume)
- ✅ Idempotency (request deduplication and completed-step reuse; not external side-effect deduplication)
- ✅ Compensation and reconciliation (including across a resume)
- ✅ Separation of deterministic workflows from LLM-driven decisions

## M7 — Knowledge and Memory (core)
**Acceptance:** documents can be ingested, embedded and searched; retrieval is authorization-filtered; agents can use conversation and execution memory; RAG answers cite sources in tests.

- ⬜ Conversation memory
- ⬜ Execution memory
- ⬜ Knowledge base integration
- ⬜ Document ingestion
- ⬜ Embeddings
- ⬜ Vector search
- ⬜ RAG
- ⬜ Retrieval authorization

## M8 — Security and Governance (core)
**Acceptance:** all non-public endpoints require authentication; role-based and tenant-scoped authorization is enforced and tested; secrets come from a secret manager or environment, never code; sensitive actions require approval; audit log records security-relevant events.

- ⬜ Authentication
- ⬜ Role-based authorization
- ⬜ Tenant isolation
- ⬜ Secret management
- ⬜ Input and output validation (extended beyond M1 request validation)
- ⬜ Prompt injection protection
- ⬜ Tool allowlists
- ⬜ Human-in-the-loop approval
- ⬜ Audit logging
- ⬜ Rate limiting
- ⬜ Data privacy and retention
- ⬜ Execution limits (turns, recursion, budgets, timeouts — consolidated)

## M9 — Observability and Evaluation (core)
**Acceptance:** each execution has a persisted trace of agent and tool steps with token and cost data; metrics and error monitoring are exposed; evaluation suites run against agent versions and detect regressions. External telemetry export is opt-in, reviewed and approved.

- ⬜ Execution history views (API)
- ⬜ Agent execution traces
- ⬜ Tool execution traces
- ⬜ Token and cost monitoring
- ⬜ Performance metrics
- ⬜ Error monitoring
- ⬜ OpenTelemetry integration (opt-in)
- ⬜ Agent evaluations
- ⬜ Regression testing

## M10 — Deployment, Versioning and SDK (core)
**Acceptance:** published agent and workflow versions are immutable; activation and rollback work per environment with history; the SDK installs from a wheel and runs an agent end to end; CI (GitHub Actions) runs lint, tests and a Docker build.

- ⬜ Immutable published agent versions (version immutability and default selection exist since M2; this item covers immutable *deployments* and workflow versions)
- ⬜ Workflow versioning
- ⬜ Environment-specific configuration
- ⬜ Publishing and activation
- ⬜ Configuration rollback
- ⬜ Deployment history
- ⬜ Reusable Python SDK
- ⬜ Agent plugin mechanism
- ⬜ Docker packaging
- ⬜ GitHub Actions CI

## Production-readiness gate (core) — mandatory before any external deployment
No instance may be reachable from outside localhost until every item below is ✅. Items are owned by the milestone shown but tracked here so none is lost. The service is a localhost development foundation only: it has **no authentication, no authorization and no rate limiting** (request bodies are size-limited on the stream since M2). Authentication and authorization are deliberately **not** part of M2.

| Requirement | Owner | Status |
|---|---|---|
| Request-body size limits (application and reverse proxy) | M2 (application ✅), M8 (reverse proxy) | 🟨 |
| Strong execution isolation: CPU-bound schema validation and trusted Python handlers run in-process and cannot be force-interrupted; needs process-level isolation with hard CPU/memory/time limits (M2 only bounds concurrency: worker-pool slots are held until work really ends) | M8, M10 | ⬜ |
| Persistent, multi-process-safe agent registry (PostgreSQL repository with row locks and revision checks; verified on the test database, development-database deployment outstanding) | M3 | ✅ |
| Authentication | M8 | ⬜ |
| Role-based authorization | M8 | ⬜ |
| Tenant isolation | M8 | ⬜ |
| Rate limiting | M8 | ⬜ |
| Secret management (no secrets in env files or logs; rotation) | M8 | ⬜ |
| Agent execution security: tool allowlists, execution sandboxing, turn/recursion/budget limits, prompt-injection protection, human approval for sensitive actions | M5, M6, M8 | ⬜ |
| Production-safe logging: ✅ no bodies/prompts/outputs logged; ✅ DEBUG rejected in production; ⬜ log redaction filter, retention and access policy | M1 (partial), M8, M9 | 🟨 |
| Resource safeguards verified in M2: ✅ bounded validation worker pool, ✅ single execution deadline incl. validation, ✅ no runtime start after expiry, ✅ bounded error details, ✅ bounded compiled-schema cache; ⬜ per-client quotas and rate limiting | M2 (partial), M8 | 🟨 |
| Production-safe configuration: ✅ docs off by default and DEBUG rejected in production, ✅ tracing cannot be enabled; ⬜ startup config audit | M1 (partial), M10 | 🟨 |
| Durable checkpointing (persisted, resumable, tested under failure) | M6 (LangGraph evaluation) | ⬜ |
| Agent evaluation and regression testing in CI | M9, M10 | ⬜ |
| Wheel packaging verification (build wheel, install in clean env, run smoke test) | M10 | ⬜ |
| Docker deployment (non-root image, healthcheck, pinned base image) | M10 | ⬜ |
| CI/CD (GitHub Actions: lock check, ruff, pytest+coverage, build, deploy) | M10 | ⬜ |
| Dependency vulnerability scanning (for example `pip-audit` / `uv audit`, Dependabot) in CI | M10 | ⬜ |
| Backup and recovery (PostgreSQL backups, restore drills, RPO/RTO): ✅ backup creation and archive inspection verified; ⬜ restore rehearsal, RPO/RTO | M3 (design), M10 | 🟨 |
| TLS termination and trusted-proxy configuration | M10 | ⬜ |

## RUN Agentic Studio (studio — Angular, TypeScript, Angular Material)
Starts after M3 for read-only screens; each screen requires its core API. No work starts until M1 is accepted.

| ID | Capabilities | Needs | Status |
|---|---|---|---|
| S1 | Application shell, Dashboard, Administration and settings | M3, M8 | ⬜ |
| S2 | Agent Registry, Agent Builder, Supervisor and sub-agent configuration | M2, M3 | ⬜ |
| S3 | Prompt Registry, Tool Registry, LLM Provider configuration | M4, M5 | ⬜ |
| S4 | Visual Workflow Builder, Agent Playground | M6 | ⬜ |
| S5 | Execution monitoring, Human approvals, Usage and cost dashboard | M8, M9 | ⬜ |
| S6 | Knowledge management, Deployment management | M7, M10 | ⬜ |

**Acceptance (all Studio milestones):** feature works against the real core API, has component and end-to-end tests, and respects authorization.

## Sample and business agents (agents)

| ID | Scope | Needs | Status |
|---|---|---|---|
| A1 | Sample agents and demonstration workflows using the mock runtime | M2 | ⬜ |
| A2 | Reusable business agents (RAG, tools, supervisors) | M4–M7 | ⬜ |
| A3 | Evaluation datasets for the agents above | M9 | ⬜ |

## Tracked later items (not yet assigned to a milestone)

| Item | Origin | Needs |
|---|---|---|
| Multi-turn model tool loop and model-selected delegation, with turn limits | deferred from M5 to M6, then out of M6 (ADR-0021) | M6; tool calling in the gateway and adapters; its own specification |
| Replay against targets that enforce deduplication | specification 006 section 11.3 | M6; operator declaration and conformance tests |

## Capability coverage check (CLAUDE.md §6)

Agent Management → M2 · Orchestration → M6 · LLM Management → M1 (mock), M4 · Prompt Management → M5 · Tool Management → M5 · Knowledge and Memory → M7 · Deployment and Versioning → M10 · Monitoring and Evaluation → M1 (logging, correlation IDs), M9 · Security → M1 (validation, execution timeout), M8 · RUN Agentic Studio → S1–S6.

## Technology decisions pending

LangGraph (decided: not adopted in M6, ADR-0020) · vector store choice (M7) · authentication provider (M8) · tracing backend (M9). Each requires an ADR before implementation.
