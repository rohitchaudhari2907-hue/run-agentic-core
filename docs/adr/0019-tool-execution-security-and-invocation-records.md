# ADR-0019: Tool execution security, invocation records and revision 0003

Status: Accepted (M5 Phase 0)

## Context
Tools reach outside the process (REST services, MCP servers) and may have side effects. The service has no authentication until M8 and runs on localhost. M4 established a crash boundary for model calls (ADR-0017): record before dispatch, fail closed, resolve once, never replay, never report "not sent" without evidence. Tool output is attacker-influenced data.

## Decision
- **Operator-owned connections.** REST and MCP tools name a connection defined in an operator file (`RUN_AGENTIC_TOOLS_CONNECTIONS_FILE`). Tool configurations contain no URL, host, header value or secret; auth refers to an environment variable by name. No agent author can point a tool at an arbitrary host (SSRF). `http` is allowed only for loopback and never in production; redirects are not followed; response size and time are capped. This rule is also recorded in CLAUDE.md section 9.
- **Kinds.** Python tools are code-registered in a frozen allowlist (ADR-0010 pattern; no dynamic imports). REST uses an HTTP client declared explicitly as a runtime dependency (the checkout has only `httpx2` in the dev group and transitively). MCP uses the `mcp` SDK as an optional extra over **streamable HTTP only**; stdio is excluded because subprocess transport under the Windows selector-loop launcher is untested.
- **Permissions in M5.** The invoker is scoped per execution to the pinned allowlist of that agent version; every other key is refused. `requires_approval` tools fail closed. Approval workflows, roles and tenants are M8.
- **No standalone invoke endpoint** (changed from the proposal): there is no tool-invocation surface that bypasses an agent's allowlist and the normal execute endpoint, and no unauthenticated way to trigger side effects directly.
- **Single deadline.** Each invocation takes a slice of the execution's deadline; none starts with too little time; the use case alone maps expiry to `AGENT_TIMEOUT`.
- **Crash boundary.** After all pre-dispatch checks, an `in_flight` invocation row is committed in its own short transaction **before** dispatch; if it cannot be stored nothing is sent (`PERSISTENCE_UNAVAILABLE`). The row is resolved once (trigger-enforced). A crash leaves `in_flight`; reconciliation resolves it `outcome_unknown`, `dispatched = true`.
- **Denied versus unknown.** Pre-dispatch denials (not permitted, kind disabled, invalid input, limits, no time, approval required, schema drift, connection refused with positive evidence) are written once as `not_dispatched`, never `in_flight`; losing such a write is logged and the denial is returned. Anything that may have reached the tool without a definitive result is `outcome_unknown` and is never retried or replayed; a `write` tool treats any response that cannot prove non-processing (for example a 5xx) the same way.
- **No retries in M5.** Retry policy, idempotency keys and compensation belong to M6.
- **Untrusted output.** Results are wrapped as `trust = "untrusted"`, size-capped, validated against the output schema, never logged or stored (byte counts only), and never placed in system instructions or interpreted as configuration. M5 has no path from a tool result to a model.
- **Revision 0003** (specified in specification 005, implemented in Phase 8) adds `prompts`, `prompt_versions`, `tools`, `tool_versions` and `tool_invocations`; it changes no existing table. Agent references need no DDL (JSONB `config` and its CHECKs allow the extra key). Downgrade is destructive and guarded by the disposable-database check. The application requires exactly `0003` from Phase 8; a v0.4.0 build refuses a `0003` database, so migrate before deploying.
- Invocation rows hold identifiers, tool key and version, kind, outcome, a safe code, timestamps, duration and byte counts; never arguments, results, URLs, headers or messages.

## Consequences
+ A crash never hides that a side effect may have happened and never fabricates a result; the same pattern as model attempts, reusable by M6 for specialist calls.
+ The attack surface is the operator's connection list, not agent-author input.
+ Older published agents are constrained by today's policy.
- Adding a REST or MCP backend needs an operator file change and a restart.
- Ambiguous calls surface as failures rather than being retried; M6 must add idempotency before retrying.
- One extra short write per dispatched invocation.
- The REST and MCP clients are proven on loopback sockets under the Windows selector loop (Phases 6 and 7); TLS and remote hosts are not. Because the MCP SDK follows same-origin redirects, can resend a tool call and logs whole messages, the MCP adapter sends the call once below the SDK's convenience layer, enforces the network rules in an HTTP transport under it and silences its loggers. An SDK upgrade must rerun the Phase 7 socket tests.
