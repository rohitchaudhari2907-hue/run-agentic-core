# ADR-0016: LLM runtime, gateway and provider SDK strategy

Status: Accepted (M4; D3 approved after the Phase 1 fidelity evidence). ADR-0021 replaces the statement that the Agents SDK is kept for M5/M6.

## Context
M2 left a factory of runtime providers; M4 needs an LLM-backed runtime without coupling the
engine, the domain or orchestration to any vendor, and without letting retries multiply or a
refused, truncated or invalid answer ever count as a success.

## Decision
- One runtime type, `llm`, registered through the existing `AgentFactory`. `AgentRuntime`,
  `ExecuteAgentUseCase` and the registered-agent use case are reused; the provider and model are fields of the immutable `runtime_config` (a published version fully describes its routes).
- An application-layer `LlmGateway` owns routing, retries, fallback, deadline slicing, budgets and cost. Provider adapters implement the `LlmProviderClient` port (`invoke` = exactly one request, classified `LlmProviderError`s) and live in `infrastructure/llm/<provider>/`. Vendor SDKs are optional extras, imported lazily only for an enabled provider.
- **The gateway is the only place that retries.** SDK retries are disabled (`max_retries=0`); one attempt is one provider request. Ambiguous outcomes after dispatch are never retried and never fall back. Fallback needs the published version to list it and the operator to enable it.
- One deadline: attempts, back-off and a validation reserve all draw on `ExecutionContext.deadline`.
- **D3 - OpenAI adapter uses the Responses API directly**, not the Agents SDK, for the single-turn path. Evidence (locked `openai-agents` 0.27.0 / `openai` 3.66.0, synthetic responses over a mocked transport, `tests/unit/test_openai_sdk_fidelity.py`): through the Agents SDK a missing `usage` becomes 0 (unknown is indistinguishable from zero), a truncation and a content filter are the same `ModelBehaviorError` distinguishable only by message text, invalid JSON and a schema mismatch are the same error with no usage, and the response id and model are lost on errors. The Responses API exposes `usage` (or `None`), `status`, `incomplete_details.reason`, the refusal item, `id` and `model`. The Agents SDK is kept for tools and handoffs (M5/M6).
- **Bedrock (Phase 5)** uses the Converse API through `aiobotocore` (async, so a deadline really cancels the request; no worker thread). Strict structured output uses Converse's native JSON-schema output, gated on the installed SDK supporting it, instead of the planned forced tool use (newer models reject forced tool choice, and a per-family table cannot be verified offline). Retries are disabled in the SDK (`total_max_attempts = 1`), the region is an explicit setting, credentials come from the AWS default chain resolved lazily, and botocore's DEBUG request-body logging is forced off.
- External tracing stays disabled in code, not only by environment; `RUN_AGENTIC_TRACING_ENABLED=true` is still rejected. Provider messages, refusal text and model output are never logged or stored; adapters log exception types and status codes only.

## Consequences
+ Providers are interchangeable behind one port; fakes make the whole matrix deterministic and offline.
+ Usage fidelity (unknown vs zero) and finish reasons are read from the source, not parsed from text.
- Two OpenAI code paths will exist (Responses now, Agents SDK later); both share the same credentials and policy.
- OpenAI, Anthropic and Bedrock all follow the same port and are verified offline only; the live behaviour of every provider stays unverified until a separately approved live check.
