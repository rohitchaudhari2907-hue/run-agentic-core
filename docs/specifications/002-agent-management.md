# Specification 002 — Agent Management (M2)

Status: implemented and verified (see ROADMAP M2). Decisions: ADR-0007 … ADR-0011.

**In-memory only.** All registry data lives in process memory and **is lost on restart**; it is not shared between processes or workers. Persistence arrives in M3 behind the same `AgentRepository` port.

## 1. Scope

Register, configure, version, publish, archive and execute agents through reusable components and REST APIs. Two runtime types ship: `mock` (structured echo, offline) and `python` (trusted, explicitly registered handlers). No LLM, database, telemetry, orchestration, authentication or environment activation (those are M3–M10).

## 2. Domain model (`domain/agent_registry.py`)

| Concept | Fields / rules |
|---|---|
| **Agent** (identity) | `agent_id` (UUID, server generated), `key` (unique, immutable, `^[a-z][a-z0-9-]{1,62}$`), `runtime_type` (immutable), `role` (immutable), `created_at`, `updated_at` (UTC), `revision`, `last_version_number`, `archived_at`. |
| **AgentVersion** | `version_id` (UUID), `number` (per-agent integer 1…n, monotonic, never reused, unrelated to the framework release version), `status`, `config`, `revision`, `created_at`, `updated_at`, `published_at`, `archived_at`. |
| **AgentConfig** | `config_schema_version` (1), `display_name` (1–100), `description` (≤1000), `input_schema`, `output_schema`, `runtime_config`, `execution{timeout_seconds}`. Unknown fields are rejected. Deeply frozen on construction. |
| **Role** | `standalone`, `supervisor`, `specialist` exist in the model; **only `standalone` can be registered or executed in M2** (`UNSUPPORTED_ROLE`). Orchestration roles are enabled in M6. |
| **Execution settings** | Only `timeout_seconds` (> 0, ≤ `RUN_AGENTIC_EXECUTION_TIMEOUT_SECONDS`). Retries, turns, budgets, model/prompt/tool/workflow references do **not** exist yet and are rejected, not ignored. They will be added as optional fields with defaults. |

`AgentDefinition` (M1) is projected from a version: `id = agent_id`, `name = display_name`, `version = str(number)`.

## 3. Lifecycle

```
DRAFT ──publish──▶ PUBLISHED ──archive──▶ ARCHIVED (terminal)
DRAFT ──archive (discard)─────────────────▶ ARCHIVED
```

Any other transition → 409 `INVALID_STATE_TRANSITION`. Only DRAFT configs change (409 `VERSION_IMMUTABLE` otherwise); a change to published behaviour requires a new draft. At most **one DRAFT per agent**; a new draft copies the base version (default: latest). Agent status is derived: `archived` → `published` (has a published version) → `draft`. Agent archival is irreversible, archives every version atomically and is final; restoration and environment activation are out of scope.

**Default executable version** = highest-numbered PUBLISHED version of a non-archived agent. If it is archived, the next-highest published version becomes the default. This is *version-selection fallback*, not deployment rollback. An explicit `version` must be PUBLISHED. Archived agents/versions never execute (409 `AGENT_NOT_EXECUTABLE` / `VERSION_NOT_EXECUTABLE`) but stay readable.

## 4. Repository port and concurrency policy

`application.ports.AgentRepository` (async). Atomic operations: `add_agent`, `create_draft` (allocates the version number), `update_draft`, `publish_version`, `archive_version`, `archive_agent`, plus consistent reads `get_snapshot`, `list_agents`, `resolve_executable`.

- **Optimistic concurrency.** Version mutations (update, publish, archive version) require the version's `expected_revision`. Draft creation and agent archival require `expected_agent_revision`. The agent `revision` changes when a version is created, published or archived and when the agent is archived (not on draft content edits). Both revisions are returned by the API. Stale → 409 `VERSION_CONFLICT`.
- **Check order** in every mutator: not found → agent archived → lifecycle state → revision. Archived agents accept no drafts, updates, publication or version archival.
- **Races.** Publication vs. draft update, agent archival vs. draft creation, agent archival vs. publication, and concurrent publish/update/create are serialised by the repository; exactly one wins and the rest receive 409. Allocation of version numbers, the one-draft rule and the agent update are one atomic step.
- **Consistent reads.** `resolve_executable` selects the version from one snapshot; execution then uses only that immutable object. Executions already running when an agent is archived may finish; new executions are rejected.
- **Immutability.** All stored objects are frozen dataclasses with deeply frozen JSON (`MappingProxyType`, tuples). Returned objects cannot mutate stored state.
- **In-memory adapter.** One `asyncio.Lock` for mutators; reads take no lock and never await.
- **Contract suite.** `tests/contract/agent_repository_contract.py` is adapter-agnostic; the M3 PostgreSQL adapter must pass it unchanged.

### PostgreSQL mapping (M3, not implemented)

UUID primary keys; `timestamptz` UTC columns; integer `revision` columns; `config` as `JSONB` plus `config_schema_version`. Constraints: `UNIQUE(agents.key)`; `UNIQUE(agent_versions.agent_id, number)`; partial unique index `(agent_id) WHERE status = 'draft'` for the one-draft rule; `CHECK` on status values; optimistic locking via `UPDATE … WHERE revision = :expected` returning the row count; allocation via `UPDATE agents SET last_version_number = last_version_number + 1 … RETURNING`, in the same transaction as the version insert; agent archival via one transaction updating the agent and all its versions. Integrity errors map to the same domain errors.

## 5. Runtime registry and custom Python agents

`AgentFactory` is an immutable map `runtime_type → RuntimeProvider` (`validate_config`, `describe`, `create_runtime(agent, version)`). `create_runtime` returns a stateless runtime bound to the immutable version snapshot, so the M1 `AgentRuntime` protocol is unchanged. Unknown types → 422 `UNSUPPORTED_RUNTIME`. Additional providers are supplied by the host through `create_app(runtime_providers=…)`.

`python` runtime: `runtime_config` must be exactly `{"handler": "<key>"}`. Keys are looked up in a `PythonHandlerRegistry` populated **in code at startup** (`create_app(python_handlers={...})`) and **frozen** before serving. Handlers are `async def handler(request: HandlerRequest) -> HandlerResult`; keys match `^[a-z][a-z0-9_-]{1,63}$` (no dots, no import strings). There is no API to register handlers and no `eval`, `exec`, `importlib` or dynamic import anywhere in `src` (enforced by an architecture test). Unregistered keys → 422 `HANDLER_NOT_REGISTERED`. Handlers are trusted, in-process code. Business handlers live in other repositories; tests use `tests/support/handlers.py`.

## 6. Validation

JSON Schema Draft 2020-12 **subset**, via `jsonschema` behind the `SchemaValidator` port (`infrastructure/json_schema_validator.py`, the only module allowed to import it).

- **Allowed keywords:** `type`, `properties`, `required`, `additionalProperties`, `items`, `prefixItems`, `enum`, `const`, `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `multipleOf`, `minLength`, `maxLength`, `minItems`, `maxItems`, `minProperties`, `maxProperties`, `allOf`, `anyOf`, `oneOf`, `not`, `title`, `description`, `default`, `examples`, `$schema` (2020-12 only). Root must be `type: object`.
- **Rejected:** every reference/identifier keyword (`$ref`, `$dynamicRef`, `$id`, `$anchor`, `$defs` …; internal and external), `pattern`/`patternProperties` (ReDoS), `format`, `uniqueItems`, conditionals and every other keyword. Property names, `enum`/`const`, `default` and `examples` are data and are never interpreted as keywords. No schema retrieval is possible (empty `referencing.Registry`).
- **Limits** (all configurable): schema bytes/nodes/depth, combinator nesting and branching; payload bytes/depth/nodes; finite numbers only; `schema nodes × payload nodes ≤ RUN_AGENTIC_MAX_VALIDATION_WORK`.
- **Honest limits.** These bound but do not *guarantee* validation time. Validation is synchronous CPU work and `asyncio` cannot interrupt it. Validations above a work threshold run in a bounded worker pool (`RUN_AGENTIC_MAX_CONCURRENT_VALIDATIONS`, default 4): a slot is held until the thread really finishes (not when the request times out or is cancelled), so abandoned work cannot pile up; waiting for a slot respects the deadline; failures are logged by type only; shutdown rejects new work and cancels queued jobs. Running threads cannot be killed. Trusted Python handlers likewise cannot be force-stopped by the timeout. Use conservative limits and, in production, process-level isolation (M8/M10, see the production-readiness gate).
- **Errors** contain fixed messages, keyword names from the allowlist and property names the schema itself declares; never submitted values, schema contents or output.
- **Caching.** Compiled validators are cached only for published versions, keyed by `(version_id, input|output)`, in a bounded LRU (`RUN_AGENTIC_COMPILED_SCHEMA_CACHE_SIZE`). Drafts are never cached.

## 7. Dynamic execution

1. Resolve one immutable snapshot (`resolve_executable`). 2. Compute the deadline from request start: `min(server timeout, version timeout)`. 3. Freeze and bound the input; validate against `input_schema` (422 `AGENT_INPUT_INVALID`, 413 `PAYLOAD_TOO_LARGE`). 4. `AgentFactory.create_runtime`. 5. M1 `ExecuteAgentUseCase` (timeout, error wrapping, cancellation). 6. Bound and validate the output against `output_schema` (500 `AGENT_OUTPUT_INVALID`, details never returned). One `asyncio.timeout` covers steps 3–6 and the deadline is never reset; explicit remaining-time checks before step 4/5 and step 6 guarantee the runtime never starts, and a late result is never returned, after the deadline. Cancellation propagates.

M1 compatibility (ADR-0011): `AgentInput` requires exactly one of `message` (legacy) or `data` (structured); `AgentResult` exactly one of `output` or `data`. Both being set or neither raises. M1 endpoints and the `MockAgentRuntime` are unchanged.

## 8. REST API (`/api/v1`)

| Method & path | Success | Notes |
|---|---|---|
| `POST /agents` | 201 + `Location` | Body `{key, runtime_type, role?, config}` → `{agent, version}` (draft v1) |
| `GET /agents` | 200 | `q, status, runtime_type, role, key, sort, limit(1–100, def 20), offset` → `{items,total,limit,offset}`; `sort ∈ key,-key,created_at,-created_at,updated_at,-updated_at`, tie-break by id |
| `GET /agents/{id}` | 200 | `AgentResponse` incl. `revision`, `default_version`, `latest_version` |
| `POST /agents/{id}/archive` | 200 | `{expected_agent_revision}` → `{agent, versions}` |
| `GET /agents/{id}/versions` · `GET …/versions/{n}` | 200 | version includes `revision` and `config` |
| `POST /agents/{id}/versions` | 201 + `Location` | `{expected_agent_revision, base_version?}` |
| `PUT /agents/{id}/versions/{n}` | 200 | `{expected_revision, config}` (draft only) |
| `POST …/versions/{n}/publish` · `…/archive` | 200 | `{expected_revision}` |
| `POST /agents/{id}/execute` | 200 | `{input, version?}` → `{execution_id, correlation_id, agent_id, agent_key, version, version_id, status, output, duration_ms, usage}` |
| `GET /runtimes` | 200 | `{items:[{type, description, runtime_config_schema, details}], supported_roles}` |

Request models reject unknown fields. The M1 `GET /health` and `POST /agents/mock/execute` are unchanged (the static mock route is registered before `/agents/{agent_id}`).

### Errors (standard envelope)

| HTTP | Code |
|---|---|
| 404 | `AGENT_NOT_FOUND`, `AGENT_VERSION_NOT_FOUND` |
| 409 | `AGENT_KEY_CONFLICT`, `VERSION_CONFLICT`, `DRAFT_ALREADY_EXISTS`, `VERSION_IMMUTABLE`, `INVALID_STATE_TRANSITION`, `AGENT_ARCHIVED`, `AGENT_NOT_EXECUTABLE`, `VERSION_NOT_EXECUTABLE` |
| 413 | `PAYLOAD_TOO_LARGE` (request body, payload, validation budget) |
| 422 | `VALIDATION_ERROR`, `INVALID_AGENT_CONFIGURATION`, `UNSUPPORTED_RUNTIME`, `UNSUPPORTED_ROLE`, `HANDLER_NOT_REGISTERED`, `AGENT_INPUT_INVALID` |
| 500 | `AGENT_OUTPUT_INVALID`, `AGENT_EXECUTION_FAILED`, `INTERNAL_ERROR` |
| 504 | `AGENT_TIMEOUT` |

`details` items are `{loc, msg, type}` with fixed vocabulary only.

## 9. Request body limit

`BodySizeLimitMiddleware` counts bytes on the ASGI request stream (`RUN_AGENTIC_MAX_REQUEST_BODY_BYTES`, default 1 MiB). It does not rely on `Content-Length`, works for chunked bodies, never buffers past the limit and yields 413 `PAYLOAD_TOO_LARGE` in the standard envelope with the correlation ID. It applies to all routes.

## 10. Configuration

See `.env.example` (`RUN_AGENTIC_MAX_REQUEST_BODY_BYTES`, `MAX_SCHEMA_*`, `MAX_PAYLOAD_*`, `MAX_VALIDATION_WORK`, `COMPILED_SCHEMA_CACHE_SIZE`, `MAX_CONCURRENT_VALIDATIONS`). Validation errors list at most 50 details.

## 11. Known limitations

In-memory data loss; single-process only (the repository lock and revisions protect one process, not several workers); no authentication/authorization/tenant isolation/rate limiting (M8); no persistence of executions (M3); unrestorable archival; offset pagination; validation/handler CPU time not interruptible; roles other than `standalone` and all orchestration deferred (M6); `description`/`display_name` free text is not sanitised for display (Studio must escape it).
