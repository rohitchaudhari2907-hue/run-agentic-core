# Specification 005 - Prompt and Tool Management (M5)

Status: **implemented; acceptance review complete (section 22).** Phases 0-9 are done. Version `0.5.0` was built on branch `feature/m5-prompt-tool-management`, created from the released tag `v0.4.0` (`71d60fd`), and is released as `v0.5.0` (tag at `034bc04`, merged to `main`). Verification is on memory and on the disposable database `run_agentic_test`, with the offline fake model provider and loopback REST and MCP servers only. The summaries in sections 14-21 describe the state when each phase was verified. Decisions: ADR-0018 (pinned prompt and tool references) and ADR-0019 (tool execution security, invocation records, revision 0003).

## 1. Goal and roadmap acceptance

> Prompts and tools are registered, versioned and referenced by agents; tool arguments and outputs are validated; tool permissions and allowlists are enforced; MCP and REST tools work against test servers. (docs/ROADMAP.md, M5)

The M1-M4 guarantees stay: one execution deadline, history that fails closed, no prompts, inputs, outputs or tool payloads in logs or history, no external tracing, no secrets in configuration.

Roadmap requirement versus design choice is separated in section 12. Out of scope: a model-driven tool-calling loop and recursion limits (M6), human approval workflows, authentication, roles and tenants (M8), tool trace views and metrics (M9), a standalone tool-invoke HTTP endpoint (deferred, decision D9), stdio MCP servers.

## 2. User stories

**Story A - an LLM agent uses a versioned prompt.** As an agent developer I register the prompt `refund-policy`, publish version 1, and publish an `llm` agent whose configuration pins `refund-policy` version 1. Executing the agent through `POST /api/v1/agents/{id}/execute` renders that exact version and sends it to the model as system instructions. Publishing prompt version 2 does not change the agent; a new agent version that pins version 2 does. An existing agent that carries inline `instructions` keeps working unchanged.

**Story B - a Python agent uses an allowlisted tool.** As an agent developer I register a tool `order-lookup`, publish version 1, and publish a Python agent whose configuration pins `order-lookup` version 1. Executing the agent runs the trusted handler, which calls the tool through the invoker scoped to that agent version's pinned allowlist. Arguments and result are validated; the result is untrusted data. A call to a tool the agent does not pin is refused before anything is sent and is visible in history. The same flow serves Python, REST and MCP tools.

The two stories are independent: neither requires the other, and the prompt track (Phases 1-3) ships without any tool code.

## 3. Contracts

### 3.1 Pinning, archiving and operator restrictions (ADR-0018)

1. A published agent version pins **exact** prompt and tool versions (`{key, version}`); `latest` does not exist. A pin must resolve to a **published** version when the agent version is **published**; drafts may save unresolved pins so they can be authored before their dependencies exist (the same draft/publish split as M4).
2. **Archiving a prompt or tool version blocks new references** (publication of an agent version that pins it; a draft only checks the shape of a pin). Agent versions that already pin it **keep working**: an archived version stays readable and executable by existing pins. Archiving the prompt or tool itself archives all its versions and has the same effect.
3. **Current operator restrictions apply before every dispatch, including calls made by older published agents.** A pin grants the agent a *candidate* capability only. At each invocation the invoker re-checks the *current* settings: the tool kind is enabled, the named connection exists and is usable, the tool version's `requires_approval` and the per-execution invocation count, size and time limits. The operator can therefore switch off a kind, remove a connection or lower a limit and every older agent is affected at its next call. A refusal here is a pre-dispatch denial (section 3.5).
4. For prompts, the current rendered-size cap (section 4.2) is applied at every render, not only at publish.

### 3.2 Permissions in M5

- M5 enforces **per-agent-version tool allowlists**: the invoker handed to a handler can call only the tools pinned by that agent version. Calling any other key is `TOOL_NOT_PERMITTED`, whether or not the tool exists.
- A tool version with `requires_approval = true` **fails closed**: it can be registered and published, but every invocation is denied before dispatch (`TOOL_APPROVAL_REQUIRED`). Human-in-the-loop approval workflows, roles and tenant scoping remain later work (M8).
- There is no endpoint that invokes a tool outside an agent execution (decision D9, changed from the proposal). REST and MCP tools are demonstrated through published demo agents and the normal execute endpoint.

### 3.3 One deadline

Every tool invocation draws on the execution's single `ExecutionContext.deadline`. An invocation receives `min(tool timeout, remaining - reserve)`; none starts with less than `RUN_AGENTIC_TOOLS_MIN_INVOCATION_SECONDS` left (a pre-dispatch denial, `TOOL_TIMEOUT` with `dispatched = false`). Tools never extend the deadline, and the invoker adds no timer of its own beyond the slice it passes to the executor. The execution use case remains the only component that turns deadline expiry into `AGENT_TIMEOUT`.

### 3.4 Record before dispatch, fail closed, never replay

For each invocation that passes every pre-dispatch check the invoker, in this order:

1. announces an `in_flight` invocation record in its own short transaction (`ToolInvocationRepository.record_started`), bounded by `execution_history_write_timeout_seconds`;
2. **fails closed**: if the announcement cannot be stored (or the execution is no longer `running`) nothing is sent and the caller gets `PERSISTENCE_UNAVAILABLE`, exactly as for M4 model attempts;
3. dispatches through the executor;
4. resolves the record exactly once.

An invocation that may have reached the tool and has no definitive result is `outcome_unknown` and is **never replayed or retried** by M5 (decision D13); a crash leaves the record `in_flight`, and reconciliation (the existing `reconcile_stale` pass, extended) resolves it as `outcome_unknown` with `dispatched = true`. As in ADR-0017, "announced but possibly never sent" is deliberately indistinguishable from "sent": over-reporting possibility is the safe error.

### 3.5 Two kinds of non-success: denied before dispatch versus unknown delivery

| Class | `dispatched` | Examples (provisional codes) | Record |
|---|---|---|---|
| **Pre-dispatch denial** - positive evidence that nothing was sent | `false` | `TOOL_NOT_PERMITTED`, `TOOL_NOT_FOUND`, `TOOL_KIND_DISABLED`, `TOOL_CONNECTION_UNAVAILABLE`, `TOOL_APPROVAL_REQUIRED`, `TOOL_INPUT_INVALID`, `TOOL_LIMIT_EXCEEDED`, `TOOL_TIMEOUT` (no time left), the announcement could not be stored | One row written once with outcome `not_dispatched` and a safe code; never `in_flight`. A failed write of a denial row is logged and the denial is still returned (nothing was sent, so there is nothing to fail closed on). |
| **Delivered, outcome known** | `true` | success; `TOOL_OUTPUT_INVALID` (the tool answered, RUN's validation failed); a definitive rejection from the tool | Resolved `succeeded`, `output_invalid` or `rejected`. |
| **Delivery or processing unknown** | `true` | connection lost, read timeout or cancellation after dispatch, any response of a `write` tool that cannot prove it was not processed (for example a 5xx) | Resolved `outcome_unknown` (`TOOL_OUTCOME_UNKNOWN`). Never retried. |
| **Definitively not delivered** | `false` | connection refused before any byte was sent | `not_dispatched`, `TOOL_UNAVAILABLE`. May be reported only on positive evidence from the transport. |

An execution fails with the invocation's error code (these are `RunAgenticError`s, so they pass through the existing `except RunAgenticError` path of the use case unchanged). Two distinct unknowns, as in ADR-0017: an *execution* may be `interrupted` (nobody knows how it ended); an *invocation* is `outcome_unknown` (nobody knows whether it was sent or what it did).

### 3.6 Untrusted data and the instruction boundary

1. Tool output is **untrusted data throughout**: it is returned inside a `ToolResult` envelope marked `trust = "untrusted"`, size-capped, validated against the tool version's output schema, never logged, never persisted (only byte counts), and never interpreted as instructions, configuration, a tool name or a URL.
2. **Runtime input and tool output never enter system instructions.** A prompt's system template accepts only variables whose values are constants bound in the pinned agent configuration. Per-execution input may appear only in the user message (user templates, Phase 3) or as structured input, never in the system role.
3. Rendered prompt size is **bounded** (section 4.2) and the bound is enforced at render time with the current setting.
4. M5 has no path from a tool result to a model. Whatever a trusted Python handler does with a result is its own responsibility; M6 must pass tool results to a model only in a data role, never as system text.
5. Errors, logs and history carry identifiers, tool key and version, outcome, safe codes, durations and byte counts only; never arguments, results, URLs with credentials, headers or provider messages.

## 4. Prompt management

### 4.1 Domain

`Prompt` (identity: `prompt_id`, immutable `key` matching the agent key pattern, revision, `last_version_number`, `archived_at`) and numbered `PromptVersion` with the M2 lifecycle (DRAFT, PUBLISHED, ARCHIVED; optimistic revisions; at most one draft; immutable once published). The lifecycle enum and transition table move to `domain/lifecycle.py` and are re-exported from `domain/agent_registry.py` so existing imports and behaviour are unchanged.

`PromptVersion.config`:

```json
{
  "display_name": "Refund policy",
  "description": "Tone and rules for refund answers.",
  "system": "You are a {{tone}} refund assistant. Follow policy {{policy_id}}.",
  "user_template": null,
  "variables": [
    {"name": "tone", "type": "string", "required": true, "max_length": 40},
    {"name": "policy_id", "type": "string", "required": false, "default": "P-1", "max_length": 40}
  ]
}
```

- Placeholders are `{{name}}`. Names match `^[a-z][a-z0-9_]{0,31}$`. The engine is a strict substitution (decision D4): no expressions, filters, loops, includes or attribute access; a placeholder without a declared variable, a declared variable never used, a duplicate name, an unterminated `{{`, and a value containing NUL are errors. Supported types: `string`, `integer`, `number`, `boolean` (rendered canonically). Values are inserted verbatim and are never re-scanned for placeholders (no recursion).
- Credential-like text is refused in templates and defaults, with the same patterns as M4 instructions (`credential_detected`).
- `user_template` uses the same engine; its variables are bound from declared fields of the agent's structured input (Phase 3).

### 4.2 Bounds

- Template: at most 8000 characters (equal to the current inline `instructions` cap), at most 32 variables.
- **Rendered system text and rendered user text**: at most `RUN_AGENTIC_PROMPTS_MAX_RENDERED_CHARS` (default 8000, the current inline cap; upper bound 32000). Exceeding it is a validation error at render preview and at execution (`PROMPT_RENDER_TOO_LARGE`), checked before any model call.
- Variable values: at most `max_length` (declared) and never more than the rendered cap.

### 4.3 Prompt testing

"Prompt testing" in M5 is a **deterministic dry run**: `POST /api/v1/prompts/{id}/versions/{n}/render` with sample variables returns the rendered text, its length and the variables used. It never calls a provider and never costs anything. Error responses name fields and never echo submitted values. Model-backed evaluation of prompts is M9.

### 4.4 Referencing prompts from `llm` agents (Phase 2)

Inside `runtime_config`, exactly one of `instructions` (M4, unchanged) or `prompt` is required:

```json
"prompt": {"key": "refund-policy", "version": 1, "variables": {"tone": "formal"}}
```

- **Preservation:** a configuration with `instructions` and no `prompt` is accepted, published and executed exactly as in v0.4.0; `llm_config_version` stays `1`; the request sent to the provider is byte-identical. Supplying both, or neither, is `InvalidAgentConfigurationError`.
- Draft save: shape only (key pattern, positive version, constant variable values of the declared type). Publish: the pin must resolve to a published prompt version, the supplied constants must satisfy its declared variables, and the rendered system text must fit the cap. Execution: the runtime resolves the pinned version through an async resolver (`PromptPinService`, inside `execute()`, because `RuntimeProvider.create_runtime` is synchronous and unchanged), renders, re-checks the current cap, and passes the text as `LlmAgentConfig.instructions` to the unchanged gateway.
- A prompt variable of a system template may be bound only to a constant in `prompt.variables`; there is no syntax to bind it to execution input (section 3.6).
- The execution response gains an additive `prompt: {key, version}` (null for inline). The pin is part of the immutable agent version, so history needs no new column.
- The offline fake provider gains a model name `echo-prompt` that returns the received instructions, so the demonstration can prove which prompt version ran (the fake provider is refused in production).

### 4.5 User templates (Phase 3)

**Binding.** A variable used by the system template is a *system variable*: it is bound only to a constant in `prompt.variables` (or its default), and has that same value wherever it also appears in the user template. A variable used only by the user template is an *input variable*: it is read from the input field of the same name, and a constant may not be bound to it. Input fields that no input variable names are never read, and with a user template the input itself is not sent.

**Publication** checks, for each input variable, that `input_schema.properties` declares the field with a single matching `type` (`string`; `integer`; `number` or `integer` for number; `boolean`), and that a required variable is in `input_schema.required`. Issue types: `invalid` (a constant for an input variable), `input_field_missing`, `input_type_mismatch`, `input_field_optional`, located at `runtime_config.prompt.variables.<name>`. The system text, and the fixed part of the user template, must fit the cap.

**Execution** renders both texts with the Phase 1 renderer (single pass, typed, bounded) before the gateway is called: `PROMPT_VARIABLE_INVALID` or `PROMPT_RENDER_TOO_LARGE`, with no provider request. The budget estimate measures the rendered user text. A user message rendered to the empty string stays empty (it is not replaced by the JSON input); a live provider may reject it.


**Request.** `LlmRequest` gains an optional `user_text: str | None = None`. When it is `None` every adapter behaves exactly as today. When it is set the adapter sends it as the user message instead of the JSON serialisation of `input`, which is then not sent. Checkout evidence (section 11): all three adapters build the user message from `json.dumps(request.input)` (OpenAI `openai_responses.py:274`, Anthropic `anthropic_messages.py:225`, Bedrock `bedrock_converse.py:335`) and keep instructions in a separate system field, so the change is three small additive edits. These adapters have never made a live call; the change is verified offline only (section 10).

## 5. Tool management

### 5.1 Domain

`Tool` (identity: `tool_id`, immutable `key`, immutable `kind` in `python`, `rest`, `mcp`) and numbered `ToolVersion` with the same lifecycle. `ToolVersion.config`:

```json
{
  "display_name": "Order lookup",
  "description": "Reads one order.",
  "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"], "additionalProperties": false},
  "output_schema": {"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]},
  "side_effect": "read",
  "requires_approval": false,
  "timeout_seconds": 5,
  "binding": {"connection": "orders-test", "method": "GET", "path": "/orders/{order_id}"}
}
```

- `side_effect` is `none`, `read` or `write`; it drives what a failed or ambiguous call may be reported as (section 3.5) and is a property of the *version*, so a stricter version can be published later. `requires_approval` is also per version.
- `binding` depends on the kind. **Python:** `{"handler": "<key in the frozen python tool registry>"}`. **REST:** a named connection, a method (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`) and a path template whose `{name}` parts come from declared input properties (path parts are percent-encoded; the rest go in the query string for `GET` and `DELETE` and in a JSON body otherwise). **MCP:** `{"connection": "<name>", "tool": "<remote tool name>"}`.
- A tool configuration **never contains a URL, a host, a header value or a secret** (ADR-0019). Input and output schemas use the existing restricted JSON Schema validator and limits (ADR-0009).

### 5.2 Registration and kinds

- **Python tools** are async callables registered in code at startup, `create_app(python_tools={...})`, into a frozen allowlist that mirrors `python_handlers` (ADR-0010). There is no HTTP registration and no dynamic import. A published version names a registered handler key.
- **REST tools** call a **named connection** defined by the operator in `RUN_AGENTIC_TOOLS_CONNECTIONS_FILE` (section 7): base URL, optional auth by *environment-variable name*. Redirects are not followed. `http` is accepted only for loopback hosts and is rejected when the environment is `production`; other hosts require `https`. Responses are read with a hard byte cap and must be JSON.
- **MCP tools** use the same connections file, **streamable HTTP only** (decision D7). At publish the server is contacted once to confirm the remote tool exists and to pin a hash of its advertised name, input schema and output schema (section 20); at execution a mismatch is `TOOL_SCHEMA_CHANGED` (pre-dispatch). Stdio servers are not supported in M5; whether subprocess transport can work under the selector-loop launcher on Windows is **untested and open** (section 11).
- The MCP SDK is an **optional extra** (`mcp`), not part of the base install, like the provider SDKs.

### 5.3 The invoker

`ToolInvoker` is built per execution for one agent version: pinned allowlist, current policy, execution context (deadline, correlation id), the invocation collector and the executors. `HandlerRequest` gains an optional `tools: ToolInvoker | None = None`, so every existing handler and test runs unchanged. Order of checks for `invoke(key, arguments)`:

1. key is in the pinned allowlist (`TOOL_NOT_PERMITTED`);
2. the pinned published or archived version is loaded (`TOOL_NOT_FOUND` if it vanished);
3. current operator restrictions: kind enabled, connection usable, `requires_approval`, invocation count and argument size limits (3.1.3);
4. arguments frozen and validated against `input_schema` (`TOOL_INPUT_INVALID`, details sanitised);
5. time slice (3.3);
6. announcement (3.4) and dispatch through the kind's `ToolExecutor`;
7. result size cap, JSON decode, output schema validation (`TOOL_OUTPUT_INVALID`, details dropped);
8. resolution of the record and return of `ToolResult(data, trust="untrusted")`.

### 5.4 Demonstration agents

Registered by the demo host, not by the framework: one trusted Python handler `tool-runner` takes `{"tool": "<key>", "arguments": {...}}` and calls `request.tools.invoke(...)`. Four published agents wrap it, each pinning a different allowlist: one pinning a Python tool, one a REST tool, one an MCP tool, and one pinning nothing (to show the refusal). This is a demonstration pattern; a real handler would call fixed, named tools.

## 6. API (provisional)

Prompts: `POST /api/v1/prompts`, `GET /api/v1/prompts`, `GET /prompts/{id}`, `POST /prompts/{id}/versions`, `GET /prompts/{id}/versions[/{n}]`, `PUT /prompts/{id}/versions/{n}`, `POST …/publish`, `POST …/archive`, `POST …/versions/{n}/render`.
Tools: the same shape under `/api/v1/tools`, plus `GET /api/v1/tools/kinds` (enabled kinds and connection names, never URLs or secrets). **No invoke endpoint** (D9).
Agents: `config.tools: [{"key", "version"}]` (optional, default empty); `runtime_config.prompt` (section 4.4). `GET /api/v1/executions/{id}` gains an additive `tool_calls` list (sequence, tool key and version, kind, outcome, `dispatched`, error code, duration, byte counts; no payloads). Execution responses gain `prompt` and a `tool_calls` summary.
`GET /api/v1/runtimes` is unchanged except that `details` may list enabled tool kinds.
Errors use the existing envelope; new codes: `PROMPT_NOT_FOUND`, `PROMPT_RENDER_TOO_LARGE`, `PROMPT_VARIABLE_INVALID`, `TOOL_NOT_FOUND`, `TOOL_NOT_PERMITTED`, `TOOL_KIND_DISABLED`, `TOOL_CONNECTION_UNAVAILABLE`, `TOOL_APPROVAL_REQUIRED`, `TOOL_INPUT_INVALID`, `TOOL_OUTPUT_INVALID`, `TOOL_LIMIT_EXCEEDED`, `TOOL_TIMEOUT`, `TOOL_UNAVAILABLE`, `TOOL_SCHEMA_CHANGED`, `TOOL_OUTCOME_UNKNOWN`.

`AgentConfig` gains `tools: tuple[ToolRef, ...] = ()`. **`config_schema_version` is `2` only when `tools` is non-empty and `1` otherwise**, so a stored configuration that uses neither tools nor a prompt reference is byte-identical to v0.4.0 and an existing M4 inline configuration works unchanged on M5 (a v0.4.0 reader refuses any `config_schema_version` above 1, `postgres/mappers.py:107`). The outer version is **not** a compatibility promise for M5 features: a configuration that carries a prompt reference keeps `config_schema_version` 1 and `llm_config_version` 1 but requires an M5-aware runtime; a v0.4.0 runtime refuses the unknown `prompt` field when parsing, it does not ignore it. `AgentConfigRequest` is strict (unknown fields forbidden), so the new field is added explicitly.

## 7. Settings (provisional)

| Setting | Default | Meaning |
|---|---|---|
| `RUN_AGENTIC_PROMPTS_MAX_RENDERED_CHARS` | 8000 (max 32000) | Rendered prompt bound |
| `RUN_AGENTIC_TOOLS_ENABLED_KINDS` | empty (no tool executes) | Subset of `python`, `rest`, `mcp` |
| `RUN_AGENTIC_TOOLS_CONNECTIONS_FILE` | unset | JSON file of named connections |
| `RUN_AGENTIC_TOOLS_MAX_ARGUMENT_BYTES` / `_MAX_RESULT_BYTES` | 64 KiB / 256 KiB | Hard caps |
| `RUN_AGENTIC_TOOLS_DEFAULT_TIMEOUT_SECONDS` / `_MIN_INVOCATION_SECONDS` | 10 / 1 | Time slice rules |
| `RUN_AGENTIC_TOOLS_MAX_INVOCATIONS_PER_EXECUTION` | 8 | Bound per execution |

Connections file (read once at startup; never contains a secret value):

```json
{"connections": [
  {"name": "orders-test", "kind": "rest", "base_url": "http://127.0.0.1:8801",
   "auth": {"header": "Authorization", "secret_env": "ORDERS_TEST_TOKEN", "prefix": "Bearer "}},
  {"name": "mcp-test", "kind": "mcp", "url": "http://127.0.0.1:8802/mcp"}
]}
```

`secret_env` names a process environment variable; the value is read at startup into a secret holder that is never logged or returned, and a missing variable makes the connection unusable (`TOOL_CONNECTION_UNAVAILABLE`), not the server unbootable. Startup fails with one sanitised reason if the file is malformed. The connections file and `.env*` files are not read by Claude or by tests that print them (CLAUDE.md section 11).

## 8. Persistence: revision `0003` (implemented in Phase 8)

Revision 0002 is **not** sufficient: it adds only LLM attempt columns and `agent_execution_attempts`. Agent references (`tools`, `prompt`) need **no DDL**: `agent_versions.config` is JSONB and its only CHECK requires the four existing top-level keys (`input_schema`, `output_schema`, `runtime_config`, `execution`) to be present, so an additional `tools` key is allowed, and `config_schema_version` is its own column that only has to be at least 1 (`models.py`, `config_shape` and `config_schema_version_positive`). The Postgres mapper must be extended to write and read `tools` (`config_document` and `config_from`).

Revision `0003` adds, all additive (no existing row or column changes, nothing backfilled), with the same owner-role and grants model as 0001 and 0002:

- `run_core.prompts`: `prompt_id uuid pk`, `key varchar(63) unique` (agent key pattern CHECK), `revision int`, `last_version_number int`, `created_at`, `updated_at`, `archived_at`.
- `run_core.prompt_versions`: `version_id uuid pk`, `prompt_id fk (restrict)`, `number`, `status`, `display_name`, `description`, folded search columns, `config_schema_version smallint`, `config jsonb`, `revision`, timestamps; `unique(prompt_id, number)`, `unique(version_id, prompt_id, number)`, the same status and lifecycle-timestamp CHECKs, a partial unique index for one draft per prompt, and a `config_shape` CHECK requiring `system`, `variables`.
- `run_core.tools` and `run_core.tool_versions`: the same structure; `tools` additionally has `kind varchar(16)` with `CHECK (kind IN ('python','rest','mcp'))`; `tool_versions.config` requires `input_schema`, `output_schema`, `side_effect`, `requires_approval`, `binding`. `tool_versions` also has `contract_hash varchar(64)` (added by Phase 7; 64 hex digits, never on a draft, immutable afterwards) and `unique(version_id, number)`, the target of the invocation's exact-version foreign key.
- `run_core.tool_invocations`: primary key `(execution_id, sequence)`, `execution_id` references `agent_executions` (restrict); `tool_key`, `tool_version`, `tool_version_id` (references `tool_versions`), `kind`, `side_effect`, `state` (`in_flight` or `resolved`), `outcome`, `dispatched boolean`, `error_code`, `announced_at`, `resolved_at`, `duration_ms`, `argument_bytes`, `result_bytes`; CHECKs tie `state`, `outcome` and `resolved_at` together; a trigger permits exactly one `in_flight` to resolved transition and refuses any change to a resolved row (as in 0002). **No column can hold an argument, result, URL or message.**
- **Exact version of a dispatch.** Every record with `dispatched = true` (which includes every `in_flight` one) has `tool_version`, `tool_version_id`, `kind` and `side_effect` (CHECK), and `(tool_version_id, tool_version)` is a foreign key to `tool_versions (version_id, number)`.
- **Refusal before dispatch.** One row, inserted already `resolved` with `outcome = not_dispatched`, `dispatched = false` and an error code (or the resolution of an announced call when the executor proves nothing was sent). It names only what was known: a key the agent does not pin has no version column at all (and `tool_key = invalid-key` if the text is not a possible key); a pinned version that could not be read has `tool_version` only; a refusal by policy, schema or limits after the version was read has all four. `sequence` is the number of the call within its execution in every case.
- Grants to `run_agentic_app`: SELECT, INSERT, UPDATE on the new tables, no DELETE, TRUNCATE or DDL; the invocation table's UPDATE is limited by its trigger.
- `agent_executions` is **not changed**: the prompt a run used is derived from the immutable pinned agent version.

`upgrade` is one revision. `downgrade` drops the new tables (destructive: prompts, tools and invocation history are lost) and runs only behind `ensure_destructive_allowed` (database name, role and disposable marker must agree). The application requires exactly `0003`: startup refuses anything else (`DATABASE_SCHEMA_INCOMPATIBLE`) and readiness reports it. A v0.4.0 build refuses a `0003` database, so the order is migrate first, then deploy. Migration stays an explicit command.

## 9. Phases and acceptance criteria

| Ph | Deliverable | Acceptance (measurable) |
|---|---|---|
| 0 | This specification, ADR-0018 and 0019, roadmap and CLAUDE.md sync, verification of assumptions | Documents reviewed and approved; section 11 filled from the checkout |
| 1 | Prompt registry on memory adapters, `/prompts` API, render dry run. **First user-visible result.** | **Done (memory mode).** See sections 9.1 and 14 |
| 2 | `prompt` reference in `llm` agents, `PromptResolver`, fake `echo-prompt` | An agent pinned to v1 still renders v1 after v2 is published; an unresolved pin fails publish with 422; inline-instruction agents are byte-identical; M4 suites unchanged |
| 3 | `user_text` and user templates in the three adapters | `user_text=None` leaves every adapter request identical to v0.4.0 (existing adapter tests pass unmodified); with it set, the user message is the rendered text and `input` is not sent |
| 4 | Tool registry, invoker core, Python tools | Argument and result violations give `TOOL_INPUT_INVALID` and `TOOL_OUTPUT_INVALID`; announcement-before-dispatch and fail-closed proven with a failing history double; nothing logged (sentinel test) |
| 5 | `AgentConfig.tools`, `HandlerRequest.tools`, allowlist, execution context collector | Unpinned call gives `TOOL_NOT_PERMITTED`; operator restrictions applied to an older published agent; existing handlers unchanged |
| 6 | REST tools against a local test server | Success, 4xx, 5xx, timeout, oversized body, redirect refused, unknown connection; ambiguous outcome never retried |
| 7 | MCP tools (streamable HTTP) against a local test server | Success, remote error, schema drift refused, server down |
| 8 | Revision `0003`, PostgreSQL adapters, startup check, reconciliation | **Done.** Shared contract suites green on `run_agentic_test`; upgrade and guarded downgrade verified; stale `in_flight` becomes `outcome_unknown` (section 21) |
| 9 | Demo script, manual guide, acceptance review, version `0.5.0` on the branch | **Done.** Every row of section 10 met or listed as a limitation (section 22) |

Compatibility checks at every phase: the full M1-M4 suite unchanged and green; a v0.4.0-shaped agent configuration registers, publishes and executes identically; `POST /agents/mock/execute` unchanged; the OpenAPI diff is additive only; a revision-0002 execution row reads correctly; `AgentRepository` and `ExecutionHistoryRepository` contract suites pass unmodified.

### 9.1 Phase 1 acceptance criteria

1. `POST /api/v1/prompts` registers a prompt with a draft version 1 (201, `Location` header); a duplicate key is 409; an invalid key or template is 422 listing field locations only.
2. The lifecycle matches agents: one draft at a time; `publish` and `archive` require the current `expected_revision`; a stale revision is 409; `PUT` on a published or archived version is 409 `VERSION_IMMUTABLE`.
3. Listing supports the M2 filters, deterministic sorting and pagination.
4. `render` returns the exact expected text for a declared-variable set (golden tests) and never calls a provider (asserted with a provider double that fails if touched).
5. `render` rejects, with 422 and without echoing any submitted value: an undeclared variable, a missing required variable, a wrong type, an over-length value, a value containing NUL, an unterminated or undeclared placeholder, and output above the rendered cap (`PROMPT_RENDER_TOO_LARGE`).
6. A value that contains `{{other}}` is inserted verbatim and not expanded.
7. The in-memory repository passes a new contract suite written against the `PromptRepository` port (reusable against PostgreSQL in Phase 8); concurrent publish of one draft has exactly one winner.
8. No template, variable value or rendered text appears in any log record (sentinel test).
9. Lifecycle code moved to `domain/lifecycle.py` changes nothing: the M2 agent tests and contract suites pass unmodified, and the OpenAPI diff for existing paths is empty.
10. `uv run ruff check`, `ruff format --check` and `pytest` pass; no new runtime dependency.

## 10. Acceptance mapping

| Requirement | Automated check | Manual observation |
|---|---|---|
| Prompts registered, versioned, published | Prompt contract suite, API tests | Walkthrough steps 2-4 |
| Prompt variables, bounds, testing | Renderer and render-endpoint tests | Step 3 |
| Prompts referenced by agents; pinning | Publish-pin, v1 versus v2 tests; inline-preservation test | Steps 5-6 |
| Tools registered and versioned | Tool contract suite | Step 7 |
| Python, REST and MCP tools work | Phases 4, 6, 7 against local servers; demo-agent test | Step 8 |
| Argument and output validation | Invoker tests per kind | Step 9 |
| Allowlists and permissions | Unpinned call, approval-required, operator-restriction tests | Step 10 |
| Single deadline, record-before-dispatch, no replay | Failing-history double, ambiguous-outcome test, reconcile test | Step 11 |
| Output untrusted, no payload in logs or history | Envelope and sentinel tests | Step 8 |
| Existing behaviour preserved | Full M1-M4 suite; adapter suites unmodified; OpenAPI diff | `uv run pytest -q` |
| Persistence | Contract suites and restart test on `run_agentic_test` | Step 13: the same execution ID read after restart |

Phase 9 also checks the limits that are verified only offline (section 11) and states them in the acceptance review.

## 11. Verified assumptions (Phase 0, from the checkout at `71d60fd`)

| Assumption | Finding |
|---|---|
| REST client dependency | The locked HTTP client is **`httpx2` 2.18.1** (`uv.lock`). It is declared only in the `dev` dependency group (`pyproject.toml`) and arrives transitively through the `openai` 3.66.0 SDK and `mcp` 2.3.0. The **base install has no HTTP client**, so REST tools need an explicit runtime dependency (proposal: declare `httpx2` in a new optional extra with the MCP SDK, and justify it in ADR-0019). The provider adapters already silence the `httpx2` logger. Nothing in `src/` imports `httpx2` directly today. |
| How providers build messages | All three real adapters send the instructions in a separate system field and serialise `request.input` with `json.dumps` into the single user message (OpenAI `instructions` plus a user input item; Anthropic `system` plus a user message; Bedrock `system` plus a user content text). The fake provider hashes instructions plus the input. A `user_text` field therefore needs three small, symmetric changes (section 4.5). |
| Database checks on agent config | `agent_versions` constrains only `jsonb_typeof(config) = 'object'`, the presence of four top-level keys (`?&`), and `config_schema_version >= 1`. It does **not** constrain `runtime_config` contents or reject additional top-level keys, so `tools` and the `prompt` reference need no DDL. The mapper writes a fixed key set and must be extended; `config_from` refuses `config_schema_version` above the code's constant, which is why version 2 is written only when `tools` are present. |
| `mcp` SDK availability | `mcp` 2.3.0 is already in the lock (through `openai-agents`, part of the `openai` extra) and depends on `httpx2`, `pydantic`, `jsonschema`, `starlette`, `uvicorn` and, on Windows, `pywin32`. It is not a base dependency. An independent `mcp` extra is needed. |
| Python 3.12, uv | `uv` is not on the Git Bash PATH of this machine; use the README's `py -3.12 -m uv` form. |

**Not verified, kept open:**

1. **MCP over stdio under the selector-loop launcher on Windows.** `loops.py` returns `asyncio.SelectorEventLoop`; asyncio subprocess support on Windows is believed to need the proactor loop. Not tested; stdio is out of M5 scope for this reason.
2. **The MCP streamable HTTP client and server on the selector loop on Windows**, including the `pywin32` transitive requirement. To be proven by the Phase 7 spike before any other MCP work; if it fails, MCP is reported as a limitation, not marked complete. **Resolved in Phase 7: it works (section 20).**
3. **Behaviour of `httpx2` under the selector loop** for the REST executor: the provider adapters already run on that loop with mocked transports only, so real socket behaviour on Windows is also unproven; the Phase 6 local-server tests are the first evidence.
4. **The exact MCP protocol revision and SDK API surface** (`mcp` 2.3.0): to be read from the installed package in Phase 7, not assumed. **Resolved in Phase 7 (section 20).**
5. **Live provider behaviour** of the `user_text` change (M4 live acceptance is still pending).

## 12. Roadmap requirement versus design choice

| Source | Content |
|---|---|
| **Roadmap requirement** | Prompt Registry, system prompts, user prompt templates, prompt variables, versioning, published versions, prompt testing; Tool Registry, Python, REST and MCP tools; validation of arguments and outputs; permissions and execution policies; tool output treated as untrusted; REST and MCP tools work against test servers |
| **Design choices of this specification** | Exact pins (D2), strict `{{name}}` engine (D4), constants-only system variables (D5), `user_text` (D6), streamable HTTP MCP only (D7), operator-named connections and secret-by-name (D8), no standalone invoke endpoint (D9), approval-required fail-closed (D10), invocation records in M5 (D11), archived pins keep working under current restrictions (D12), no retries (D13), one late revision `0003` (D3), `config_schema_version` 2 only with tools |

## 13. Manual walkthrough (delivered in Phase 9)

- Guide: [docs/testing/m5-manual-walkthrough.md](../testing/m5-manual-walkthrough.md).
- Entry point: `scripts/demo/m5_demo.ps1` (automatic, or `-Serve` for Swagger), driven by `scripts/demo/m5_demo.py`, which is also the only source of the request bodies.
- Host: the existing `scripts/demo/m5_tool_host.py`, with the `tool-runner` handler of section 5.4. The separately named host and the mirror test proposed in Phase 0 were not created.
- Each run uses new registry keys, so earlier demonstration data never has to be cleared.

## 14. Phase 1 verification summary (memory mode)

All ten criteria of section 9.1 are met in memory mode. With the PostgreSQL backend the prompt endpoints return `503 PROMPT_REGISTRY_UNAVAILABLE` (no silent fallback to memory) until Phase 8 adds revision `0003` and the PostgreSQL adapter; agents cannot reference prompts until Phase 2.

- **Full suite on the final tree:** 1863 passed, 3 skipped (the three opt-in live-provider smoke tests). Ruff check and format check clean. **Coverage was not measured in this run and no percentage is reported.**
- **New tests:** the reusable `PromptRepository` contract suite (27 tests, including one-winner concurrency for publish, draft creation and key registration), prompt domain tests (51: template grammar, configuration validation, strict single-pass rendering, the exact size cap and one character beyond it, error details that never contain template text or submitted values), prompt API tests, and lifecycle re-export tests.
- **Rendering makes zero provider calls:** asserted with a counting fake provider and a counting gateway.
- **Existing route-list test changed:** `tests/api/test_agents_contract_and_security.py::test_openapi_operations_match_the_approved_plan_exactly` pins the exact set of API operations, so it was extended with `M5_APPROVED_OPERATIONS` (the 11 prompt operations): operations 17 to 28, URL paths 14 to 22. No other existing test was changed.
- **OpenAPI compatibility, verified separately:** `tests/api/test_openapi_compatibility.py` compares the live schema with `tests/api/baseline/openapi_v0_4_0.json`, generated from the released v0.4.0 code before any M5 change. All 17 baseline operations and all 39 baseline schemas are identical; only `/api/v1/prompts...` paths and the `Prompt Registry` tag were added.
- **Compatibility:** the M2, M3 and M4 test and contract files are byte-identical to v0.4.0 (`git diff v0.4.0` is empty for them); the PostgreSQL integration tests ran against the disposable `run_agentic_test` database and passed; `run_agentic_db` was not touched. No runtime dependency and no migration were added.
- **Manual walkthrough:** the six Swagger steps (create, render, invalid variable, stale and valid publish, rejected edit) were run against a real server in memory mode and matched the documented statuses.
- **Limits:** prompts are lost on restart (memory mode); a literal `{{` cannot be written in a template.

## 15. Phase 2 summary (agents pin a prompt version)

- **Configuration:** `runtime_config.prompt = {key, version, variables}` beside `instructions`; exactly one is required (both or neither: 422 `INVALID_AGENT_CONFIGURATION`, at `runtime_config.prompt` or `runtime_config.instructions`). Draft save checks shape only (key pattern, version 1..1,000,000, at most 32 scalar constants, names, no NUL, no credential-like text, 8000-character strings); a draft may reference a prompt that does not exist yet.
- **Publication** (new optional async provider hook `avalidate_for_publish`; the synchronous `RuntimeProvider` contract is unchanged): the exact key and version must exist, be published and not archived, have no user template (refused as `unsupported` until Phase 3), and render with the bound constants within the cap. Failures are 422 `INVALID_AGENT_CONFIGURATION` with issue types `not_found` (`prompt.key` or `prompt.version`), `not_published`, `archived`, `unsupported`, plus the renderer's `missing`, `extra_forbidden`, `limit` and similar. Issues never contain template text or constant values. Without prompt storage (PostgreSQL before Phase 8): 503 `PROMPT_REGISTRY_UNAVAILABLE`.
- **Execution:** `LlmAgentRuntime.execute` resolves the pinned version (published or archived; never latest), renders it with the current cap (`PROMPT_RENDER_TOO_LARGE` if exceeded, before any provider call) and hands the text to the unchanged gateway as `instructions`, so the budget estimate and the request both see it. A pin that cannot be resolved (integrity failure) raises `PROMPT_PIN_UNRESOLVABLE`. Execution input stays in the user role; it cannot override a constant of the same name.
- **Response:** `AgentExecuteResponse.prompt = {key, version}` (null for inline agents); no new history column.
- **Fake provider:** model `echo-prompt` returns the received instructions (offline demos only).
- **Verification:** the full suite with `--require-postgres` on `run_agentic_test` and branch coverage: 1906 passed, 3 skipped (opt-in live tests), exit 0, total coverage 97.56%. The four-step proof (provider receives v1, v1, v2, v1; the rejected publication sends no request) runs through the API in `tests/api/test_prompt_pinning_api.py`. One baseline assertion changed: `test_every_baseline_schema_is_unchanged` now allows `AgentExecuteResponse` to gain exactly the optional property `prompt`; all operations and every other schema are still compared exactly.
- **Temporary restriction at this checkpoint:** a prompt with a `user_template` cannot be pinned (`unsupported`), so that the template is never silently ignored. Phase 3 lifts it (section 16).
- **Real-server walkthrough (memory mode, fake provider):** publish prompt v1 and an agent pinned to it, execute (v1); publish prompt v2, execute (still v1); publish agent v2 pinned to prompt v2, execute (v2); archive prompt v1, execute agent v1 explicitly (v1); publishing a new pin to the archived version is refused (422, `runtime_config.prompt.version` / `archived`). Launch, with every mode set explicitly so that an untracked `.env` cannot change it:

  ```powershell
  cd D:\RadiQ\AI-Framework\run-agentic-core
  $env:RUN_AGENTIC_ENVIRONMENT="local"
  $env:RUN_AGENTIC_REPOSITORY_BACKEND="memory"
  $env:RUN_AGENTIC_LLM_PROVIDERS="fake"
  $env:RUN_AGENTIC_LLM_ALLOWED_MODELS="fake:*"
  .\.venv\Scripts\python.exe -m run_agentic serve
  ```

## 16. Phase 3 summary (user templates)

- **Implemented** as specified in section 4.5. `LlmRequest.user_message()` is the single source of the user-role text for the OpenAI Responses, Anthropic Messages and Bedrock Converse adapters: the rendered template when `user_text` is set, else the same JSON serialisation of `input` as before. The Phase 2 `unsupported` restriction is removed.
- **Proven at the request boundary** (real SDKs, mocked transport, `tests/api/test_user_templates_adapters.py`, the same five cases for each of the three adapters): exact system and user text in the HTTP body; unreferenced input not sent and a same-named input unable to override a system constant; unchanged JSON serialisation without a template; an empty rendered message sent as empty; an expansion over budget sends no transport request while a short one succeeds; no template, constant or input sentinel in logs, execution history or the error body.
- **Verification:** the full suite with `--require-postgres` on `run_agentic_test` and branch coverage: 1936 passed, 3 skipped (opt-in live tests), exit 0, total coverage 97.59%. Ruff check and format check clean. The M4 adapter test files are unchanged. Changed Phase 2 tests: the `unsupported` pin test was removed with the restriction, and the pin-service tests follow the new signatures. No OpenAPI change, no new dependency, no migration.
- **Real-server walkthrough** (memory mode, fake provider, `echo-prompt`): publish a system and user template, dry run, pin, execute, override attempt, over-length input (422 `PROMPT_VARIABLE_INVALID`), missing input binding refused at publication.
- **Not verified:** no live call to any provider. Whether a live provider accepts an empty user message is unknown.

## 17. Phase 4 summary (tool registry, Python tools, invocation core)

- **Implemented:** tool domain models, `ToolRepository` and `ToolInvocationRepository` ports with in-memory adapters, the registry service, eleven management operations under `/api/v1/tools`, the frozen registry behind `create_app(python_tools={...})`, the invoker of section 5.3 and the `RUN_AGENTIC_TOOLS_*` settings except the connections file. No invoke endpoint (D9).
- **Decisions made here:** `rest` and `mcp` tools are refused at registration (422, `kind` / `unsupported`) until Phases 6 and 7. A Python binding is checked for shape when a draft is saved and for a registered handler at publication (`binding.handler` / `not_registered`). Python tools have no definitive-rejection path: every exception, expired time slice or swallowed cancellation is `TOOL_OUTCOME_UNKNOWN`, never retried. The dispatch deadline keeps a fixed 0.1 s reserve of the execution deadline. Every `invoke` call counts towards the per-execution limit, including refused ones.
- **Verified:** the invoker is exercised directly with an execution-scoped context (`tests/unit/test_tool_invoker.py`); `test_a_valid_call_executes_add_numbers_exactly_once` runs the handler. Refusals, invalid input and a failed announcement call it zero times; invalid output is detected after exactly one call. Argument and result sentinels stay out of logs, errors and records. The repository and invocation contract suites are written so the PostgreSQL adapters can run them unchanged.
- **Not yet wired:** agents cannot call tools (Phase 5), so nothing over HTTP runs a tool function. Invocation records live only in memory and are not part of execution history (Phase 5); the check that the execution is still running and the reconciliation of rows left in flight arrive with that integration and Phase 8.
- **Manual check:** `scripts/demo/m5_tool_host.py` registers `add-numbers` so a tool version can be published from Swagger. No migration, no new dependency, no network access by tools.

## 18. Phase 5 summary (agents call pinned tools)

- **Implemented:** `config.tools` (exact `{key, version}` pins), publication-time eligibility, `HandlerRequest.tools`, one invoker per execution scoped to the version's pins and closed when the handler returns, invocation records in the memory execution history, `tool_calls` on the execute response and on `GET /executions/{id}`, and HTTP statuses for invocation errors.
- **Decisions made here:**
  - A key may be pinned once: the same version twice and two versions of one tool are both refused at draft save (`tools.<n>.key` / `duplicate`). At most 16 pins.
  - Only `python` agents may pin tools (`tools` / `unsupported` otherwise), so no configuration is silently ignored.
  - `config_schema_version` is 2 only when pins exist. PostgreSQL stores pins in the existing JSONB column; revision stays 0002.
  - Every registered-agent execution gets an interface, so an unpinned call is `TOOL_NOT_PERMITTED` and recorded even for an agent without pins.
  - A call after the execution ends is `TOOL_NOT_PERMITTED` and adds nothing to that execution's history.
  - The three limits count different things. **Pins** (16): entries of `config.tools` in one agent version. **Invocations** (`RUN_AGENTIC_TOOLS_MAX_INVOCATIONS_PER_EXECUTION`, 8): every `invoke` call on an open interface in one execution, refused ones included, not only dispatches; a call numbered above the limit is never dispatched. **Recorded attempts** (4 x that limit, 32): history rows of one execution; calls numbered above it are refused `TOOL_LIMIT_EXCEEDED` without a row. A call on a closed interface counts towards neither of the last two.
  - **Scope boundary.** The interface closes when the handler returns, before its output is validated. A call not yet dispatched then is never sent (`TOOL_NOT_PERMITTED`). A call already dispatched may run to completion; if the execution has been finalised by then, its row stays `outcome_unknown` (history is not rewritten) and its caller gets `PERSISTENCE_UNAVAILABLE`.
  - The memory history adapter implements `ToolInvocationRepository` (methods `record_call_started`, `record_call_resolved`, `record_call_denied`, `list_calls`): no record is added to an execution that is not running; finalisation and stale reconciliation close unresolved calls as `outcome_unknown`; records are evicted with their execution. The separate Phase 4 store was removed and the contract suite updated accordingly.
  - Statuses: 403 `TOOL_NOT_PERMITTED`, `TOOL_APPROVAL_REQUIRED`; 409 `TOOL_KIND_DISABLED`; 422 `TOOL_INPUT_INVALID`, `TOOL_LIMIT_EXCEEDED`; 502 `TOOL_OUTPUT_INVALID`, `TOOL_OUTCOME_UNKNOWN`; 503 `TOOL_UNAVAILABLE`; 504 `TOOL_TIMEOUT`.
- **Limitations:** memory mode only for tool storage and records. With PostgreSQL, a draft with pins saves, publishing or executing it answers 503 `TOOL_REGISTRY_UNAVAILABLE`, and an unpinned call is refused but not recorded. A tool call a handler leaves running in a background task when it returns is not cancelled; its record is closed as `outcome_unknown`. `GET /executions` (list) has no correlation-ID filter.
- **Manual check:** `scripts/demo/m5_tool_host.py` (handler `sum-with-tool`, tool `add-numbers`, demo-only counter and policy routes).

## 19. Phase 6 summary (REST tools)

- **Implemented:** the operator connections file (`RUN_AGENTIC_TOOLS_CONNECTIONS_FILE`), REST binding rules, `HttpRestExecutor` behind a `ToolExecutor` port used by the existing invoker, the optional `rest` extra (`httpx2`), publication refusal for a connection the operator has not configured (`binding.connection` / `not_configured`) and client shutdown with the application.
- **Request rules:** the method and path come from the published version; the address and credential come only from the connection. A path is literal or whole `{name}` segments (`/orders/{order_id}`, not `/x{id}`). Path names must be required scalar input properties and the input schema must set `additionalProperties: false`. Path values are percent-encoded; empty, `.`, `..` and over 512 characters are `TOOL_INPUT_INVALID`. `GET` and `DELETE` send the other properties (scalars only) as a query string, other methods as a JSON body. No redirects, retries, cookies, proxy environment, compression or connection reuse.
- **Connection rules:** `http` only for a loopback host and never in production; no user info, query, fragment, `%`, backslash or dot segments in a base URL; reserved headers (such as `Host`) cannot be the auth header. A malformed file stops startup without quoting it; a missing or unusable secret makes only that connection `TOOL_CONNECTION_UNAVAILABLE`.
- **Outcomes:**

| What happened | Record outcome, `dispatched` | Code (HTTP) |
|---|---|---|
| Connection refused or not established, nothing written | `not_dispatched`, false | `TOOL_UNAVAILABLE` (503) |
| Interface closed while connecting, nothing written | `not_dispatched`, false | `TOOL_NOT_PERMITTED` (403) |
| Connection removed, secret missing | `not_dispatched`, false | `TOOL_CONNECTION_UNAVAILABLE` (503) |
| Timeout, hang-up or cancellation after writing began | `outcome_unknown`, true | `TOOL_OUTCOME_UNKNOWN` (502) |
| `write` tool: any non-2xx except 4xx other than 408 | `outcome_unknown`, true | `TOOL_OUTCOME_UNKNOWN` (502) |
| Any other non-2xx, redirects included | `rejected`, true | `TOOL_REJECTED` (502, new code) |
| Too large, compressed, not UTF-8 JSON, or output schema failure | `output_invalid`, true | `TOOL_OUTPUT_INVALID` (502) |

- **Verified on real loopback sockets** (`tests/api/test_rest_tools_api.py`, selector loop, `tests/support/orders_server.py`): success and argument mapping; refused connection with no request received; timeout and hang-up with exactly one request and `outcome_unknown`; redirect not followed; oversized, unsized, malformed, compressed and schema-failing answers; 4xx/5xx; unknown, removed or unusable connection; disabled kind; failed announcement with zero requests; the last-moment check before headers are written; privacy sentinels; client closed at shutdown. **Mocked transport only** (`tests/unit/test_rest_tool_executor.py`): classification of connect, read, write and protocol errors and of status codes by side effect. Binding and connections-file rules are tested without a transport. No TLS connection and no host other than 127.0.0.1 was contacted.
- **Manual check:** `scripts/demo/m5_tool_host.py` now also runs an orders test service on 127.0.0.1:8801 behind the `orders-test` connection (`m5_connections.json`); handler `lookup-order`; `orders_requests` in `/demo/counters`.
- **Limitations:** memory mode only. Answers must be JSON, so a 204 is `output_invalid`. A refused connection on Windows takes about 2 s to be reported. If the execution is finalised while a connection is still being opened, the row stays `outcome_unknown` although nothing was sent (history is not rewritten). `TOOL_REJECTED` is not yet in the section 6 list. MCP connections are parsed but nothing uses them until Phase 7.

## 20. Phase 7 summary (MCP tools)

- **Compatibility spike (Windows 11, the launcher's selector loop, loopback):** passed. `mcp` 2.3.0, `mcp-types` 2.3.0, `httpx2` 2.18.1. Negotiated protocol **2026-07-28** (`server/discover`, no session) with a server that supports it; **2025-11-25** (`initialize`) as the fallback for one that does not. Discovery, one `tools/call`, a timeout that the server saw as a cancellation, and shutdown with no task left over all worked. The spike also showed that the SDK transport **follows same-origin redirects**, which shaped the adapter below.
- **Implemented:** the `mcp` extra; `McpExecutor` (`infrastructure/mcp_tool_executor.py`, the only module importing the SDK); MCP binding rules (`{connection, tool}`; a tool name of letters, digits, `_ . - /`, at most 128); discovery at publication; `contract_hash` on the published version (read-only in the API); `TOOL_SCHEMA_CHANGED` (409). The existing invoker, pins, connections file, policy checks, deadline, schema validation and history are unchanged in meaning.
- **One session per operation:** negotiate, `tools/list` (at most 10 pages), at most one `tools/call`, close. No connection, session or listing is reused or cached.
- **Pinned contract:** SHA-256 of the canonical JSON (sorted keys) of the advertised `name`, `inputSchema` and `outputSchema`. **Not** pinned: description, title, annotations, icons and `_meta` (free text and hints; none reaches a model in M5), and the server's identity or version. A changed, missing or renamed tool is refused before `tools/call`. Arguments and results are still validated against RUN's own version schemas, which are separate from the advertised ones. Drift that appears between the listing and the call is not detected.
- **SDK behaviour deliberately bypassed:** `Client.call_tool` can resend a call and re-validates output, so `tools/call` is sent once through `ClientSession.send_request`. An HTTP transport under the SDK refuses redirects, compression, oversized answers and a second `tools/call`, and records whether the call's headers were written. The `mcp` and `client` loggers are silenced (they log whole messages).
- **Results:** `structuredContent` when present; otherwise text-only content becomes `{"text": [...]}`. Images, audio and resources, or an `input_required` result, are `TOOL_OUTPUT_INVALID`. The tool version's `output_schema` describes whichever shape applies.
- **Outcomes:**

| What happened | Record outcome, `dispatched` | Code (HTTP) |
|---|---|---|
| Failure before `tools/call` was written (refused, TLS, negotiation, listing, too slow) | `not_dispatched`, false | `TOOL_UNAVAILABLE` (503) |
| Advertised contract differs | `not_dispatched`, false | `TOOL_SCHEMA_CHANGED` (409) |
| Timeout, lost stream or cancellation after writing began | `outcome_unknown`, true | `TOOL_OUTCOME_UNKNOWN` (502) |
| `isError` result, JSON-RPC error, HTTP error or redirect; `read` or `none` tool | `rejected`, true | `TOOL_REJECTED` (502) |
| The same, `write` tool | `outcome_unknown`, true, except invalid-params, method-not-found or a 4xx other than 408, which are `rejected` | `TOOL_OUTCOME_UNKNOWN` (502) |
| Oversized, compressed, unparsable or unsupported content; output-schema failure | `output_invalid`, true | `TOOL_OUTPUT_INVALID` (502) |

- **Time and size:** connecting and listing may use 80% of the invocation's slice; after the call is written only the invoker's deadline applies; closing may use half of what is left, so a slow close cannot lose an answer (found by review, reproduced by a test, fixed). Wire answers are capped at the larger of 1 MiB and twice the result limit plus 16 KiB; the data is then held to `RUN_AGENTIC_TOOLS_MAX_RESULT_BYTES`.
- **Publication** contacts the server even while `mcp` execution is disabled (registration and publication are not dispatches), bounded by `RUN_AGENTIC_TOOLS_DEFAULT_TIMEOUT_SECONDS`. Unreachable is 503 `TOOL_UNAVAILABLE` and the draft stays a draft; a missing tool is 422 `binding.tool`.
- **Verified on real loopback sockets** (`tests/api/test_mcp_tools_api.py`, `tests/support/mcp_server.py`, the application and server on the selector loop): both protocol generations; publication; success; drift; text content; refused connection; slow listing; the ambiguous timeout with exactly one `tools/call`; every outcome row above; operator disablement and removal with no request at all; failed history write with no request; the last check before writing; privacy at DEBUG; cleanup. The only injected fault is the history write. **Without sockets** (`tests/unit/test_mcp_tool_rules.py`): binding rules, the single-send guard, the missing extra.
- **Which process ran what:** through the standard launcher (`python -m run_agentic serve`) only MCP tool **publication** was checked (one `server/discover`, one `tools/list`, no `tools/call`); that command registers no Python handler, so nothing can call a tool there. Tool **execution** was verified in the demo host and in the tests, which use the same selector-loop factory.
- **Not verified:** TLS, any host but 127.0.0.1, any server not built on this SDK, authorization flows (OAuth is not supported; only a static header).
- **Limitations:** stdio is out of M5. A server that requires listing over more than 10 pages is treated as not having the tool. `mcp` creates OpenTelemetry spans (method name and request id) through the API package; nothing is exported unless the host configures an OpenTelemetry SDK.
- **Manual check:** `scripts/demo/m5_tool_host.py` also runs `scripts/demo/m5_mcp_server.py` (127.0.0.1:8802) behind the `mcp-test` connection; handler `echo-via-mcp`; `POST /demo/mcp-contract` shows drift.

## 21. Phase 8 summary (PostgreSQL persistence)

- **Revision `0003`** (`migrations/versions/0003_m5_prompts_and_tools.py`): the five tables of section 8, their triggers and grants. Additive; nothing in `0001` or `0002` is altered and nothing is backfilled. Applied to `run_agentic_test` only; `run_agentic_db` was not touched.
- **Adapters:** `PostgresPromptRepository` and `PostgresToolRepository` share one implementation of the registry rules (`versioned_registry.py`); `PostgresExecutionHistoryRepository` also implements `ToolInvocationRepository`, as the in-memory history does. They use the application's one engine. Memory mode imports neither SQLAlchemy nor a database setting.
- **Record before dispatch:** the announcement is its own transaction, committed before the call, with the execution row locked `FOR SHARE`; no transaction is open while a tool runs. Resolution is a compare-and-swap on `state = 'in_flight'`. Finishing or reconciling an execution closes unresolved calls as `outcome_unknown` in the same transaction.
- **One rule tightened in both adapters:** an announcement must be in flight, `dispatched` and name its exact version (`ToolInvocationRecord.ensure_announcement`). The invoker already wrote exactly that; the shared contract suite was updated to the same shape (its records previously named no version). Tool `input_schema`, `output_schema` and `binding` now refuse U+0000 in both adapters, as agent schemas already did.
- **Verified on real PostgreSQL 17:** the shared prompt, tool and invocation contracts; concurrent call allocation, concurrent announcements and resolutions, resolution against reconciliation in both lock orders, announcement against a finishing execution, a late completion after reconciliation or finishing; a failed announcement (a real lock timeout) with no call; upgrade from a populated `0002` schema with unchanged rows; constraints, triggers and runtime-role privileges; Alembic drift; guarded downgrade and re-upgrade.
- **Verified with real processes and HTTP** (`tests/integration/postgres/test_pg_m5_restart.py`): through the demo host (`scripts/demo/m5_tool_host.py --backend postgresql-test`), definitions, pins and execution records read back identically by ID after a restart before anything new ran, and the pinned agents executed again; through `tests/support/pg_tool_host.py` (a host with one handler), killed during a REST call, followed by `python -m run_agentic serve`, whose startup recovery recorded `outcome_unknown` while the service had received exactly one request. `python -m run_agentic serve` registers no Python handler, so it cannot execute a tool-calling agent.
- **Not covered:** a database server failure during a write (the unknown-commit path is the shared one of M3); `run_agentic_db`; the privilege re-verification in `scripts/db/bootstrap.sql`, which lists the three M3 tables only (grants are issued by the migrations).
- **Manual check:** see `docs/testing/m5-manual-walkthrough.md`.

## 22. Acceptance review (Phase 9)

Scope of "verified": real PostgreSQL 17 (`run_agentic_test`), real processes and loopback HTTP, the offline fake model provider, and REST and MCP servers on 127.0.0.1. "STEP n" is a line of `m5_demo.ps1`; "A n" and "B n" are rows of the Swagger walkthrough.

### 22.1 Roadmap criteria

| Roadmap criterion | Named tests | Demonstration |
|---|---|---|
| Prompt registry, system prompts, variables | `test_prompts_api.py`: `test_register_returns_201_location_and_draft_version_one`, `test_render_preview_returns_the_intended_text_for_a_draft`, `test_render_rejects_invalid_variables_without_echoing_them`; `PromptRepositoryContract` on memory and PostgreSQL | STEP 1-2; A1-A5 |
| User prompt templates | `test_user_templates_adapters.py`: `test_the_sdk_sends_the_exact_rendered_system_and_user_text` (mocked transports); `test_prompt_pinning_api.py`: `test_execution_input_stays_in_the_user_role_and_cannot_override_a_constant` | STEP 2; A5 |
| Versioning, published versions, prompt testing | `test_prompts_api.py`: `test_published_version_cannot_be_edited_or_republished`, `test_second_draft_flow_and_one_draft_rule`; `test_prompt_pinning_api.py`: `test_pins_resolve_to_the_exact_version_through_publication_and_archival` | STEP 3-4; A6-A10 |
| Tool registry | `test_tools_api.py`: `test_register_publish_version_and_archive`; `ToolRepositoryContract` on memory and PostgreSQL | STEP 5-6 |
| Python function tools | `test_agent_tools_api.py`: `test_a_pinned_tool_is_called_once_and_recorded` | STEP 7; B1 |
| REST API tools | `test_rest_tools_api.py`: `test_one_request_validated_output_and_one_succeeded_record` | STEP 7; B2 |
| MCP server integrations | `test_mcp_tools_api.py`: `test_publish_discovers_and_execution_calls_once` | STEP 5, 7; B3 |
| Tool input and output validation | `test_tool_invoker.py`: `test_invalid_arguments_call_the_tool_zero_times`, `test_invalid_output_is_detected_after_one_call_and_never_retried`; `test_rest_tools_api.py`: `test_an_unusable_answer_is_output_invalid_after_one_request` | STEP 8-9; B4-B9 |
| Tool permissions and allowlists | `test_agent_tools_api.py`: `test_the_same_handler_without_a_pin_is_refused`; `test_tool_invoker.py`: `test_only_pinned_keys_are_permitted_whether_or_not_they_exist`; `test_tools_api.py`: `test_there_is_no_way_to_invoke_a_tool_over_http` | STEP 10; B10-B12 |
| Tool execution policies | `test_agent_tools_api.py`: `test_current_operator_policy_applies_to_an_already_published_agent`, `test_an_approval_required_pin_never_dispatches`; `test_tool_invoker.py`: `test_the_per_execution_invocation_limit`, `test_the_execution_deadline_bounds_the_call` | tests only |
| Tool output is untrusted; no payloads in logs or history | `test_agent_tools_api.py`: `test_arguments_and_results_stay_out_of_history_and_logs`; `test_tool_invoker.py`: `test_arguments_and_results_never_reach_logs_errors_or_records`; `test_mcp_tools_api.py`: `test_nothing_private_reaches_logs_or_history_at_debug` | B1-B13: records hold byte counts only |
| Record before dispatch, never replay | `test_pg_tool_invocations.py`: `test_no_transaction_is_open_while_the_tool_runs_and_the_record_is_committed`, `test_if_the_announcement_cannot_be_stored_nothing_is_sent`; `test_pg_m5_restart.py`: `test_a_host_killed_during_a_call_leaves_outcome_unknown_and_nothing_is_replayed` | STEP 11; B13 |
| Persistence across restart | `test_pg_m5_restart.py`: `test_definitions_pins_and_history_survive_a_restart_of_the_demo_host`; `test_pg_m5_demo.py`: `test_the_demonstration_is_repeatable_without_clearing_data` | STEP 12-15; restart section |

**Verdict:** the M5 acceptance sentence (section 1) is met within the scope above. Both user stories of section 2 are demonstrated.

### 22.2 What each launcher proves

`python -m run_agentic serve` reads all M5 records, executes `llm` agents with pinned prompts and runs startup recovery (STEP 13-14 and the process-kill test). It registers no Python handler or function, so **tool-calling agents need a host that does**: the demo host (STEP 1-11 and 15) or `tests/support/pg_tool_host.py`.

`dispatched: true` is recorded **intent**: it is committed before the call and is not evidence that the other side received it. In the demonstration and in the kill test the loopback server's own counter is the evidence of receipt.

### 22.3 Skipped tests

Besides the three opt-in live-provider tests, two contract tests are skipped in their PostgreSQL run: `test_two_repositories_do_not_share_state` in the prompt and tool contracts. It states that two in-memory repositories are independent, which is false by design for two adapters on one database. The same tests run and pass in `TestInMemoryPromptRepository` and `TestInMemoryToolRepository`. Shared state across PostgreSQL connections is what the restart tests rely on.

### 22.4 Database privilege checks

`scripts/db/bootstrap.sql` (run by an administrator, never by a test) verifies role memberships, that the runtime role has no `CREATE` or `TEMPORARY` right, that the migration login has no direct DDL right, that login roles have passwords, and the table privileges of `agents`, `agent_versions`, `agent_executions` and `alembic_version` **only**. It neither grants nor re-checks `agent_execution_attempts` or the five tables of revision `0003`.

Those grants are issued by migrations `0002` and `0003` and asserted on `run_agentic_test` with the test roles: `test_migration_0001.py` `test_catalog_privileges_of_the_app_role` (the four M3/M4 tables and `alembic_version`), `test_migration_0003.py` `test_runtime_role_privileges_on_the_new_tables` and `test_migration_login_has_no_rights_of_its_own_on_the_new_tables`. They say nothing about the grants in any other database.

### 22.5 Limitations

- No live model provider has been called. User templates are verified against mocked transports only.
- REST and MCP are verified against loopback servers: no TLS, remote host, proxy or third-party server. MCP stdio is not supported.
- A database server failure in the middle of a write is **not tested** for the new tables. The unknown-commit handling is the one shared with M3.
- `run_agentic_db` has not been migrated to `0003`.
- `bootstrap.sql` covers only the tables listed in 22.4.
- No authentication, roles, tenants or approval workflow (M8); no model-driven tool loop (M6); no tool traces or metrics (M9).
