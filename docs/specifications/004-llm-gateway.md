# Specification 004 - LLM Gateway and Providers (M4)

Status: **in progress** on `feature/m4-llm-gateway`. Phases 1-5 are implemented and verified **offline** (memory and PostgreSQL): the gateway with a fake provider, and the OpenAI Responses API, Anthropic Messages and Amazon Bedrock Converse adapters, each against a mocked transport with dummy credentials. **No live provider call has been made**; live behaviour of any provider is unverified. Decisions: ADR-0016 (runtime, gateway, provider SDKs) and ADR-0017 (attempt history, crash boundary, revision 0002).

## 1. Goal

Register and publish a standalone LLM-backed agent, execute it through the existing
`POST /api/v1/agents/{id}/execute`, and read back the exact agent version, the provider and model
actually used, the outcome, every attempt, and the available usage. The M1-M3 guarantees stay: one
deadline, history that fails closed, no prompts or outputs in logs or history, no external tracing.

## 2. Configuration (`runtime_type: "llm"`, inside the immutable `runtime_config`)

```json
{
  "llm_config_version": 1,
  "model": {"provider": "openai", "name": "<model>"},
  "fallbacks": [],
  "instructions": "Classify the support ticket in the user message.",
  "structured_output": "strict",
  "generation": {"max_output_tokens": 200, "temperature": 0},
  "limits": {"max_attempts": 2, "max_cost_usd": "0.01"}
}
```

| Stage | Checks |
|---|---|
| Draft save | strict shape and bounds; known provider; model syntax; operator caps; no credential-looking text; schemas compile. No allowlist or credential is needed, so drafts can be authored offline. |
| Publish | provider enabled and model allowlisted; fallbacks only if the operator enabled them; provider capabilities (output limit, temperature, strict output); the output schema is enforceable by the provider; a price exists for every route if a cost budget is set. |
| Execution | route still enabled and allowed; credentials configured; budget pre-flight; enough deadline left. Any failure sends **nothing** and is recorded as a `not_dispatched` attempt. |

Credentials are never part of an agent configuration, a log line or PostgreSQL.

## 3. Execution outcomes (the error matrix)

Only a complete provider answer that RUN parsed and validated against the output schema can produce
`completed`. Every other outcome raises a typed error and records a failed attempt.

| Condition | Attempt outcome | Retry same route | Fallback (operator opt-in) | Execution | Error code | HTTP |
|---|---|---|---|---|---|---|
| Success, RUN validation passes | `succeeded` | - | - | completed | - | 200 |
| Refusal | `refused` | no | no | failed | `LLM_REFUSED` | 422 |
| Content filter | `content_filtered` | no | no | failed | `LLM_CONTENT_FILTERED` | 422 |
| Truncated / incomplete | `incomplete` | no | no | failed | `LLM_OUTPUT_INCOMPLETE` | 502 |
| Not JSON or fails the output schema | `invalid_output` | no | no | failed | `AGENT_OUTPUT_INVALID` | 500 |
| Authentication failure | `auth_failed` | no | no | failed | `LLM_PROVIDER_AUTH_FAILED` | 503 |
| Rate limit | `rate_limited` | yes, if the wait fits | yes | failed | `LLM_RATE_LIMITED` (+`Retry-After`) | 503 |
| Quota exhausted | `quota_exhausted` | no | yes | failed | `LLM_QUOTA_EXHAUSTED` | 503 |
| Provider outage | `unavailable` | yes, bounded | yes | failed | `LLM_PROVIDER_UNAVAILABLE` | 503 |
| Request rejected | `rejected` | no | no | failed | `LLM_REQUEST_REJECTED` | 502 |
| Input too large | `input_too_large` | no | no | failed | `LLM_INPUT_TOO_LARGE` | 422 |
| Connection lost after dispatch | `outcome_unknown` | **no** | **no** | failed | `LLM_OUTCOME_UNKNOWN` | 502 |
| Deadline during the call | `timed_out` | no | no | timed_out | `AGENT_TIMEOUT` | 504 |
| Caller cancels | `cancelled` | no | no | cancelled | `EXECUTION_CANCELLED` | - |
| Pre-flight refusal (route, credentials, budget) | `not_dispatched` | no | no | failed | `LLM_ROUTE_NOT_ALLOWED` etc. | 409/503/422 |

Rules: the **gateway** owns every retry (SDK retries are disabled); an ambiguous outcome after
dispatch is never retried because it may have been billed; one deadline covers all attempts and the
validation reserve; fallback needs the published version to list it **and** the operator flag; the
attempt cap is shared by all routes and one attempt is kept back for each later route.

## 4. Usage and cost

Token counts are **as the provider reported them**. `null` means "not reported" and is never shown
as zero; a measured zero is `0`. The execution total sums reported attempts, with
`usage_status` = `reported` (every dispatched attempt reported), `partial` (a lower bound),
`unknown` (nothing reported) or `none` (nothing was dispatched). A **cost is an estimate** computed
from reported tokens and the operator price table, always labelled with the table identifier; it is
`null` when usage or a price is unknown, and a partial sum is never presented as the cost.

### 4.1 The price table and the budget policy

`RUN_AGENTIC_LLM_PRICE_TABLE_PATH` names a JSON file of USD prices per one million tokens, as
decimal strings with at most six decimals (no sign, exponent, `NaN`, `Infinity` or JSON number;
duplicate keys, unknown fields, an oversized file and a price above 1,000,000 USD are refused).
Prices are held as integer micro-USD per million tokens, so
`cost_micros = ceil((input_tokens x input_price + output_tokens x output_price) / 1,000,000)`;
rounding is always **up**, so a fraction of a micro-USD never becomes zero. Example: 1,000 input and
500 output tokens at 0.40 / 1.60 USD per million cost 400 + 800 = **1,200 micro-USD**.

* `"0"` is a real, explicit price (a free model) and gives a **known** cost of 0.
* **A missing entry is not zero.** The model has no price: its cost is `null`, and no summary or
  table identifier is shown for it.
* *Without* a cost budget (neither `limits.max_cost_usd` nor the operator cap) a missing price does
  not stop anything: the run proceeds and its cost is unknown.
* *With* a cost budget a price is **mandatory**: publication is refused (`price_missing`, per route)
  and an execution that would reach a route without a price is refused before anything is sent
  (`LLM_BUDGET_EXCEEDED`, attempt `not_dispatched`).
* An invalid table stops startup with a sanitised error that names the setting, the entry number and
  the field (`RUN_AGENTIC_LLM_PRICE_TABLE_PATH: models entry 2 input_per_million must be ...`), never
  the file contents, a model name or the value.

## 5. Persistence and the crash boundary (revision 0002)

`agent_executions` gains nullable `provider`, `model`, `response_model`, `attempt_count`,
`fallback_used`, `usage_status`, `estimated_cost_micros`, `price_table_id`; the token CHECK is
widened so failed runs can carry reported tokens. The new table `agent_execution_attempts`
(`execution_id`, `attempt_number`, route, `dispatched`, `outcome`, `started_at`, `duration_ms`,
reported tokens, estimated cost and its table, safe `error_code`, opaque provider request id) never
holds a prompt, input, output, refusal text or provider error message.

**When an attempt becomes durable**

1. *Before* the provider is called, the attempt is inserted as `in_flight` in its own short
   transaction (the execution row is locked `FOR SHARE`). If this write fails, nothing is sent.
2. *No transaction is open* while the provider runs.
3. The result of the attempt (outcome, usage, cost, duration) becomes durable **at finalisation**,
   in the same transaction as the execution's terminal state. Only the winner of the compare-and-swap
   writes attempts, so repeated or racing finalisation cannot duplicate an attempt or its usage.

**What is knowable if the process dies first**

* That attempt *N* was started on route *X* at time *T* and **may have been sent**.
* Reconciliation (startup or `reconcile-executions`) resolves it as `outcome_unknown` with
  `dispatched = true`, unknown usage, no cost and no duration, and marks the execution `interrupted`.
* **Not knowable:** whether the provider received the call, what it answered, what it billed. The
  results of attempts that finished earlier in the same execution are not durable until finalisation,
  so after a crash they also read as unknown (a lower bound is never invented).
* `dispatched = false` is recorded only on positive evidence (a pre-flight refusal, or the announcement
  could not be stored). It is never inferred from a missing response. Nothing is ever replayed.

**The window between announcement and invocation.** The announcement commits *before* the request
leaves, so a process that dies after the commit but before sending leaves exactly the history of one
that died while the provider was answering. Reconciliation cannot tell the two apart and does not try
(a contract test proves both histories are identical on both adapters): the attempt is
`outcome_unknown`, `dispatched = true` ("sent or possibly sent"), usage and cost unknown, no
duration. This over-reports possibility rather than hiding a billable call, and the call is never
replayed.

**Two different unknowns (API).** An *execution* with status `interrupted` means nobody knows how the
run ended. An *attempt* with outcome `outcome_unknown` means nobody knows whether that call reached the
provider, what it returned or what it cost. A crash produces both; a live process that sees the
connection break after sending produces a `failed` execution (`LLM_OUTCOME_UNKNOWN`) with an
`outcome_unknown` attempt.

## 6. History API (additive)

`GET /api/v1/executions/{id}` adds `usage_status`, `model {provider, name, response_model,
fallback_used}`, `attempt_count`, `cost {estimated_usd, price_table}` and ordered `attempts[]`; list
responses carry the summary fields without `attempts`. For mock and Python executions and every
revision-0001 row the new fields are `null`. `usage` is `null` when usage is unknown.

```json
{
  "execution_id": "6f1c...", "status": "completed", "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
  "usage_status": "partial", "attempt_count": 2, "cost": null,
  "model": {"provider": "openai", "name": "secondary", "response_model": "secondary-2026", "fallback_used": true},
  "attempts": [
    {"number": 1, "provider": "fake", "model": "primary", "dispatched": true, "outcome": "quota_exhausted",
     "usage": null, "estimated_cost": null, "error_code": "LLM_QUOTA_EXHAUSTED"},
    {"number": 2, "provider": "openai", "model": "secondary", "dispatched": true, "outcome": "succeeded",
     "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}, "error_code": null}
  ]
}
```

## 7. Compatibility and rollout

* Revision 0002 only adds nullable columns, widens a CHECK and adds a table: all M3 rows stay valid
  and unchanged, are never backfilled and read back with `model_run = null` and no attempts.
* The application requires revision `0002` exactly (startup and readiness); an M3 schema (`0001`) is
  refused with `DATABASE_SCHEMA_INCOMPATIBLE` until migrated. Migrations are explicit; back up first.
* Downgrade `0002 -> 0001` is destructive (attempts and the usage of failed runs are lost) and runs
  only behind the disposable-database guard.

## 8. Provider SDKs and the OpenAI adapter

Decision D3 (ADR-0016): the Phase 3 OpenAI adapter calls the **Responses API directly**
(`openai.AsyncOpenAI().responses.create`, `max_retries=0`, `store=false`). The OpenAI Agents SDK
stays reserved for tool use and handoffs (M5/M6). Evidence (`openai-agents` 0.27.0, `openai` 3.66.0,
mocked transport, no credentials): the Agents SDK reports a missing `usage` as 0, hides truncation
versus content filter inside exception text, and loses the response id on errors, while the
Responses API exposes `usage` (or `None`), `status`, `incomplete_details.reason`, the refusal item,
the response id and model. Tracing was verified silent when disabled, with a control that detects
leakage. SDKs are optional extras (`openai`); the base install never imports them.

**The adapter** (`infrastructure/llm/openai_responses.py`; the only module that imports `openai`):

* *Request.* One HTTP request per call, never retried by the client. The remaining execution
  deadline is the request timeout (the gateway also cancels the call at that deadline). Instructions
  go in `instructions`, the input in one JSON user message; `store` is `false`; strict mode sends the
  output schema as `json_schema` with `strict: true`; no tools. The base URL is fixed to the public
  API, so an ambient `OPENAI_BASE_URL` cannot redirect traffic or the key.
* *Classification (structured fields only).* `completed` + text -> complete; a `refusal` content item
  -> refused (its text is never read); `incomplete` with reason `content_filter` -> content filtered,
  any other reason -> incomplete (partial text is dropped); `failed` by `error.code`
  (`rate_limit_exceeded` -> rate limited, `server_error` -> unavailable, else rejected); not finished ->
  unknown. HTTP: 401/403 auth, 429 rate limit (`retry-after-ms` or numeric `retry-after`) or quota
  (`insufficient_quota`), 5xx unavailable, `context_length_exceeded` input too large, other 4xx
  rejected. A connection that could not be opened (connect error or timeout, pool timeout) is **not
  dispatched**; a read or write timeout, reset or protocol error after sending began is
  **`outcome_unknown`**, so it is never retried and never falls back. Valid JSON that fails the
  output schema is rejected by RUN (`invalid_output`), not by the adapter.
* *Identity and usage.* The requested model comes from the published route; the model the provider
  reports is kept separately (`response_model`). `usage` absent is unknown, `0` is a measured zero,
  and tokens of refused, truncated or failed responses are kept.
* *Secrets.* The key comes only from `OPENAI_API_KEY` (environment or untracked `.env`), is a
  `SecretStr`, is masked in logs, and appears in no error, response or history. Messages from the
  provider, refusal text and model output are never read into errors, logs or history. Tracing stays
  off; the adapter does not use the Agents SDK.
* *Strict-schema check at publish.* Root must be an object; every object needs
  `additionalProperties: false` and every property required (an optional value is modelled as a union
  with `null`); `allOf`, `not`, `oneOf`, `prefixItems`, `minProperties` and `maxProperties` are
  refused. Other keyword support is the provider's: a schema it rejects surfaces at call time as
  `LLM_REQUEST_REJECTED`. `structured_output: "validated"` skips provider-side enforcement; RUN
  validates either way.
* *Limits of what was verified.* All of the above is verified against synthetic responses over a
  mocked transport. Real API behaviour (exact error codes, model-specific parameter support such as
  `temperature`, strict-schema acceptance) is **not verified**; the opt-in live smoke test is the only
  planned check and has not been run.

### 8.1 The Anthropic adapter (Phase 4)

`infrastructure/llm/anthropic_messages.py` (the only module that imports `anthropic`; locked at
`anthropic` 1.17.0, optional extra `anthropic`; the plan's `infrastructure/llm/anthropic/` package is
a single module, as for OpenAI). It implements the same port and the same contract as the OpenAI
adapter: **one HTTP request per call**, `max_retries=0` so the gateway alone retries and falls back,
the remaining execution deadline as the request timeout (the gateway also cancels at that deadline),
a base URL fixed to `https://api.anthropic.com` (an ambient `ANTHROPIC_BASE_URL` is ignored),
credentials only from `ANTHROPIC_API_KEY` (a `SecretStr`, masked in logs), and fixed-text errors that
never carry provider messages, refusal explanations or model output.

* *Request.* `system` holds the instructions, one user message holds the JSON input, `max_tokens` is
  the configured limit. Strict mode sends native structured output
  (`output_config.format = {type: json_schema, schema}`); forced tool use is **not** used because newer
  models reject it. No tools, no streaming, no sampling parameters. The schema is prepared first: types
  of untyped `enum`/`const` nodes are inferred and `type` arrays become `anyOf` (the SDK transformer
  supports neither), objects are closed, and constraints the provider cannot enforce (numeric ranges,
  string lengths, ...) are moved into the description for the model and enforced only by RUN's own
  validation, which stays authoritative. Optional properties are allowed (unlike OpenAI strict mode).
* *Classification (structured fields only).* `stop_reason: end_turn` -> complete (text blocks joined,
  thinking blocks ignored); `refusal` -> refused (the explanation is never read); `max_tokens`,
  `pause_turn`, `tool_use`, `stop_sequence`, an unknown value or none -> incomplete, partial text
  dropped. HTTP: 401/403 auth, 402 or body type `billing_error` quota exhausted, 413 or
  `request_too_large` input too large, 429 rate limited (numeric `retry-after` seconds), 5xx (including
  529 `overloaded_error`) and 408 unavailable, any other 4xx rejected. A connection that could not be
  opened (connect error or timeout, pool timeout) is **not dispatched**; a read or write timeout, a
  reset or a protocol error after sending began is **`outcome_unknown`** (never retried, never a
  fallback).
* *Identity and usage.* Requested model (the route) and reported model (`response.model`) are kept
  separately. Usage is the provider's: input tokens are the sum of `input_tokens`,
  `cache_creation_input_tokens` and `cache_read_input_tokens` (RUN sends no `cache_control`, so the
  cache counts are 0 or absent); `usage` absent, `null`, incomplete, non-integer or negative is
  **unknown**, never zero; a measured `0` stays `0`. Tokens of refused, truncated and failed answers are
  kept.
* *Capabilities.* `temperature` is **not supported**: `anthropic` 1.x has no sampling parameters and
  the API rejects them, so publication refuses `generation.temperature` for an Anthropic route
  (`unsupported`) and the adapter refuses to send one. Output limit declared: 64,000 tokens (the API
  enforces the per-model value and answers 400 beyond it).
* *Publish check.* The root must be an object and every node must have, or allow inferring, a type
  (`untyped` otherwise, by location). Everything else is accepted: it is described to the model and
  validated by RUN.

**Distinctions the SDK or API cannot reliably expose** (each has a named test in
`test_anthropic_sdk_fidelity.py`): (1) "prompt is too long" and "credit balance too low" are both HTTP
400 `invalid_request_error`; only the message text differs, which RUN never reads, so both are
`rejected` (413 and 402 are classified exactly); (2) there is no separate content-filter finish reason:
every safety stop is `stop_reason: refusal`, with an open-ended category; (3) the SDK validates
neither `stop_reason` nor the types inside `usage`, so the adapter does; (4) the SDK schema transformer
raises on untyped nodes and asserts on `type` arrays (the adapter prepares them); (5) a refusal
explanation exists on the response but is deliberately never used; (6) the SDK cannot send
`temperature` at all.

**Live-only questions (unverified: no provider call has been made):** which models accept
`output_config.format` and what each does with a schema node the transformer folded into the
description; the real body of a context-length or low-credit error; whether `retry-after` is always
present on 429 and 529; whether refusals always carry `stop_details`; the per-model `max_tokens`
ceilings; and thinking: models that think by default count thinking tokens against `max_tokens`, so a
small `generation.max_output_tokens` can end in `max_tokens` (an `incomplete` outcome) before any text.
Operators should size it with headroom until a live check fixes the numbers. The opt-in live smoke
test for this provider is not written into the suite and has not been run.

### 8.2 The Amazon Bedrock adapter (Phase 5)

`infrastructure/llm/bedrock_converse.py` (the only module that imports `aiobotocore` / `botocore`;
locked at `aiobotocore` 3.10.0 and `botocore` 1.43.117; optional extra `bedrock`). Same port and same
contract as the other adapters.

**Confirmed from the approved plan:** the **Converse API**; **`aiobotocore`** (async and cancellable,
no worker thread); retries disabled with `retries = {"total_max_attempts": 1}`; credentials from the
AWS default chain; capability-gated structured output; live smoke written but not run. **Not
specified by the plan, decided here:** the region is an explicit, required setting
(`RUN_AGENTIC_LLM_BEDROCK_REGION`, validated, needed only when `bedrock` is enabled; an ambient
`AWS_REGION` and `AWS_ENDPOINT_URL*` are ignored), and the model identifier is the Bedrock `modelId`
or inference-profile id in the route's `model.name` (existing pattern; no new field).
**Deviations from the plan, with reasons:**

* *Structured output is native, not forced tool use.* The locked service model has Converse
  `outputConfig.textFormat` (JSON schema), so strict mode uses it. Forced tool choice is rejected by
  newer models (Phase 4 finding) and would need a per-model-family table that cannot be verified
  offline. The plan's "capability gate" is now a real, tested gate: the provider declares
  `strict_output` only if the installed SDK's Converse model has the feature, and otherwise
  publication demands `structured_output: validated`. *Which models accept it* is live-only.
* *Offline transport.* The plan named botocore `Stubber`; `Stubber` bypasses signing, the retry loop
  and the transport layer, so it cannot show request counts or retry configuration. Tests instead
  replace only the HTTP send through the SDK's own `before-send` event on the **real** client:
  parameter validation, SigV4 signing, the retry loop and response parsing are the SDK's.

* *Request.* One user message with the JSON input, instructions in `system`,
  `inferenceConfig.maxTokens` (and `temperature` when configured; Converse accepts it, per model), no
  tools, no guardrail. The schema is prepared with the shared `schema_prep` module (types inferred,
  `type` arrays as `anyOf`, closed objects, keywords the provider cannot enforce folded into the
  description and left to RUN's authoritative validation), sent as JSON text.
* *Classification (structured fields only).* `stopReason: end_turn` -> complete (text blocks joined;
  reasoning and tool blocks ignored); `content_filtered` and `guardrail_intervened` -> content
  filtered; `max_tokens`, `model_context_window_exceeded`, `malformed_model_output`,
  `malformed_tool_use`, `tool_use`, `stop_sequence`, unknown or absent -> incomplete (text dropped).
  Errors by code first, then HTTP status: `AccessDenied`, `UnrecognizedClient`, `ExpiredToken`,
  invalid signature or 401/403 -> auth; `ServiceQuotaExceeded` -> quota exhausted;
  `ModelNotReady` (HTTP 429, so it is matched before throttling), `InternalServer`,
  `ServiceUnavailable` or 5xx -> unavailable; `ModelTimeoutException` or 408 -> **outcome unknown**;
  `Throttling` or 429 -> rate limited (numeric `retry-after` only); 413 -> input too large;
  `Validation`, `ResourceNotFound`, `ModelError` and other 4xx -> rejected.
* *Dispatch certainty.* Not sent: no credentials, parameter validation, no region, connect error or
  timeout, proxy error, TLS failure. Possibly sent: read timeout, closed connection, an unparseable
  response, any other SDK failure (never retried, never a fallback).
* *Identity and usage.* **Converse reports no model identity**, so the reported model is always
  unknown (`null`) and only the requested `modelId` is recorded. Usage is the provider's: input tokens
  are `inputTokens` plus the optional cache counts (RUN sends no cache points); absent, incomplete,
  non-integer or negative usage is **unknown**, never zero; a measured `0` stays `0`.
* *Deadline and the SDK's work.* botocore has no per-call timeout, so the deadline is enforced by
  cancelling the awaiting coroutine (the gateway does this). Tested: cancellation or a timeout
  cancels the in-flight SDK request, no thread is added (`aiobotocore` has no worker thread), the
  provider's pool stays usable afterwards, and it closes cleanly. Client-level connect/read timeouts
  only bound a call the deadline would not. **Local cancellation is not remote completion:** the
  tests prove that *this process* abandons the request and closes its connection. They cannot show
  whether Bedrock stopped the inference, finished it, generated tokens or bills for it (AWS may bill
  for work done before the disconnect); only a live account can. The attempt is therefore recorded
  `outcome_unknown` with usage and cost `null`, never retried, never replaced by a fallback. The
  same applies to a timeout of any provider. Credential resolution (environment, profile, role,
  metadata) is lazy and async; it runs inside the deadline.
* *Secrets and logs.* No key is configured by RUN (the AWS chain is used); explicit test keys and the
  ambient `AWS_SECRET_ACCESS_KEY` / `AWS_SESSION_TOKEN` are masked in logs. **botocore logs request
  bodies at DEBUG** (unlike the OpenAI and Anthropic SDKs; a control test shows it), so the adapter
  forces the `botocore`, `aiobotocore` and `aiohttp` loggers to WARNING and a test proves nothing
  private reaches the logs at root DEBUG.

**Evidence, by kind** (all of it offline; no AWS service has been contacted):

| Evidence | What it shows | Where |
|---|---|---|
| **Real SDK, mocked AWS** | request shape, SigV4 signing, one-attempt retry configuration, request counts (control: default retries make 3), response parsing, error and stop-reason mapping, cancellation and timeout of the SDK's work, a genuine refused connection to a closed loopback port (one connect attempt, no AWS), the capability gate, logging and redaction | `test_bedrock_sdk_fidelity.py`, `test_bedrock_converse_adapter.py`, `test_bedrock_adapter_api.py` |
| **Real PostgreSQL 17** (`run_agentic_test`) | the same executions stored and read back by a fresh application: ambiguous timeout with fallback enabled is one SDK request, zero fallback calls, one durable `outcome_unknown` attempt; known-zero versus unknown usage in the tables; a filtered answer with its tokens; fallback after a pre-send failure (attempt not dispatched, totals `reported`); missing credentials (not dispatched, no fallback); the deadline | `test_pg_bedrock_adapter.py` |
| **Live-only (unverified)** | see below | none |

**Distinctions Converse cannot express** (named tests in `test_bedrock_sdk_fidelity.py`): no model
identity in the response; no refusal stop reason (a prose refusal is an ordinary `end_turn`, caught
only by RUN's validation); "input too long" and "feature unsupported" are both `ValidationException`
(HTTP 400, message only); `Throttling` and `ModelNotReady` share HTTP 429 (only the code differs).

**Live-only questions:** which models accept `outputConfig.textFormat`, and which schema subset
Bedrock enforces (the Anthropic subset is assumed); whether `inputTokens` excludes cached tokens when
caching is used; which model and region actually serve an inference profile (the response cannot say);
what `ThrottlingException` and `ServiceQuotaExceededException` mean for token-per-day limits and
whether `retry-after` is ever sent; the real body of an input-too-long error; per-model
`maxTokens` ceilings and `temperature` support; credential-chain behaviour and latency on real
infrastructure (instance role, SSO); whether `ModelTimeoutException` is billed; real read-timeout
behaviour. The opt-in live smoke test for this provider is not written into the suite and has not
been run.

## 9. Delivery status

| Phase | Scope | Status |
|---|---|---|
| 0 | Specification, ADRs, offline SDK checks | done (this document, ADR-0016/0017, `test_openai_sdk_fidelity.py`) |
| 1 | Domain, gateway, fake provider, runtime, config checks, error matrix | verified offline |
| 2 | Revision 0002, durable attempts, history API, reconciliation | verified on memory and on `run_agentic_test` |
| 3 | OpenAI adapter (Responses API), verified against a mocked transport; one opt-in live smoke test | adapter verified offline; **live smoke test not run** |
| 4 | Anthropic Messages adapter, verified against a mocked transport (SDK fidelity, adapter, API, PostgreSQL) | adapter verified offline; **live smoke test not run** |
| 5 | Bedrock Converse adapter on `aiobotocore`, verified against the real SDK with mocked AWS (SDK fidelity, adapter, API, PostgreSQL) | adapter verified offline; **live smoke test not run** |
| 6 | End-to-end demo (`scripts/demo/m4_demo.py`), opt-in live smoke harness (written, never run), acceptance review (section 10), docs, version 0.4.0 on the branch | verified offline; **not committed, merged or tagged** (awaiting approval) |

## 10. Acceptance review (Phase 6)

Demo steps refer to `scripts/demo/m4_demo.py` (run through the normal launcher, over HTTP on localhost;
part A uses the `fake` provider, part B the real adapters over mocked transports). "Live" means a call
to a real provider, which has never been made.

| # | Criterion | Verdict | Evidence |
|---|---|---|---|
| 1 | Register, publish and execute a standalone LLM agent through the existing endpoints; read back version, provider, model and outcome | met (fake and mocked transports) | demo A: publish, execute, history read; `test_llm_agents_api.py`, `test_llm_execution.py`, `test_*_adapter_api.py` |
| 2 | One provider-independent gateway; the runtime, use cases and domain never import a vendor SDK | met | `test_llm_gateway.py` (62 tests), `test_architecture.py` (import allow-lists per adapter), `test_packaging.py` |
| 3 | Serves the mock and **at least one live provider** (roadmap acceptance) | **NOT met** | OpenAI, Anthropic and Bedrock are verified only offline; no live call has been made; live smoke tests exist and are skipped (section 11) |
| 4 | Routing and fallback are configuration-driven; fallback needs the published version **and** the operator flag, and happens only after rate limit, quota or outage | met | demo A "permitted fallback"; demo B per provider; `test_llm_gateway.py`, `test_llm_config.py` |
| 5 | An ambiguous call after dispatch is never retried and never falls back, even with fallback enabled | met (offline) | demo A and B "ambiguous": one transport request, zero fallback calls, one durable `outcome_unknown` attempt; `test_pg_*_adapter.py` |
| 6 | Token usage per execution and per attempt; unknown is distinct from zero | met | demo A "known-zero vs unknown"; `test_llm_domain.py`, `test_pg_llm_history.py` |
| 7 | Cost is an estimate from an operator price table, labelled, never shown when usage or price is unknown; budgets refuse a call whose worst case exceeds the cap before anything is sent | met against synthetic prices | demo A/B (`m4-demo-prices`); `test_llm_price_table.py` (90), `test_llm_gateway.py`; **no real provider prices were loaded or checked** |
| 8 | One deadline across attempts, back-off and validation; no attempt starts without time | met | `test_llm_gateway.py` (controlled clock), `test_pg_llm_live.py`, adapter tests (cancellation) |
| 9 | Every row of the error matrix (section 3) has a deterministic test | met | `test_llm_gateway.py`, `test_llm_agents_api.py` |
| 10 | Attempts are durable before dispatch; a crash leaves `in_flight`, reconciled to `outcome_unknown`; executions are `interrupted` | met | `test_pg_llm_history.py`, `test_migration_0002.py`, ADR-0017 |
| 11 | History survives a restart and is identical when read by another process | met on `run_agentic_test` | demo A restart step, demo B launcher readback; `test_pg_m4_demo.py` |
| 12 | Revision 0002: M3 rows unchanged, startup refuses `0001`, downgrade only on the disposable database | met | `test_migration_0002.py`, `test_migration_downgrade.py`; `run_agentic_db` **not migrated** (operator step) |
| 13 | No prompt, input, output, refusal text, provider error body or credential reaches logs, history or responses; no external tracing | met offline | `test_*_sdk_fidelity.py`, `test_*_adapter.py` (sentinel tests), `test_env_secrets.py`, `test_secret_redaction.py` |
| 14 | SDKs are optional extras; the base install imports none and passes its suite | met | base-install run (release report), `test_packaging.py` |
| 15 | Live smoke tests are opt-in, capped and impossible to run by accident | met (harness) | section 11; `test_live_smoke_harness.py` |
| 16 | Maximum turns | met: fixed at one (no tools before M5); recursion limits move to M6 | section 2 |

M4 is therefore **not marked complete** in the roadmap: criterion 3 needs a live provider call that
requires explicit billing approval.

## 11. The opt-in live smoke harness (written, never run)

`tests/live/` holds one test per provider (`live_openai`, `live_anthropic`, `live_bedrock`). The body
(`tests/live/smoke.py`) registers a one-field agent, executes it once (at most 32 output tokens, one
attempt, a cost cap the gateway checks before sending) and asserts a completed execution with
provider, model, usage, an estimated cost and one succeeded attempt. It never prints model output.
`tests/unit/test_live_smoke_harness.py` runs the same body against the mocked adapters and proves the
gate. A live test runs only when **all** hold: `--run-live=<provider>`; the provider's credential is
present (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `RUN_AGENTIC_LLM_BEDROCK_REGION` with an AWS
identity); `RUN_AGENTIC_LIVE_BILLING_APPROVED=yes`; `RUN_AGENTIC_LIVE_<PROVIDER>_MODEL` (chosen by the
operator, no default); `RUN_AGENTIC_LIVE_MAX_COST_USD` (at most 0.05); and the model's two prices
`RUN_AGENTIC_LIVE_PRICE_INPUT_PER_MILLION` / `..._OUTPUT_PER_MILLION`. Otherwise the test **skips** and
names what is missing (never a value); `--require-live` turns that skip into a failure for a *selected*
provider. Example (PowerShell, after approving the spend):

```powershell
$env:RUN_AGENTIC_LIVE_BILLING_APPROVED = "yes"; $env:RUN_AGENTIC_LIVE_OPENAI_MODEL = "<model>"
$env:RUN_AGENTIC_LIVE_MAX_COST_USD = "0.01"
$env:RUN_AGENTIC_LIVE_PRICE_INPUT_PER_MILLION = "<usd>"; $env:RUN_AGENTIC_LIVE_PRICE_OUTPUT_PER_MILLION = "<usd>"
uv run pytest tests/live/test_live_openai.py --run-live=openai --require-live
```

**Questions only a live run can answer** (everything else above was settled offline): that the real
service accepts each request shape and schema subset; real error bodies, status codes and
`Retry-After` behaviour; whether usage fields match what the SDK models say; whether a timed-out
call is billed or completed remotely; real model identities (Bedrock reports none); real prices and
rounding against invoices; credential-chain behaviour on real infrastructure.

Out of scope for M4: tool registration (M5), supervisor and sub-agent orchestration (M6), prompt
templates (M5), per-tenant budgets (M8), cost dashboards and traces (M9).
