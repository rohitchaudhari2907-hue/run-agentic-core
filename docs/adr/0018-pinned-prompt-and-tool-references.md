# ADR-0018: Versioned prompts and tools, pinned by exact version

Status: Accepted (M5 Phase 0)

## Context
M4 agents carry their instructions as one inline string and cannot call tools. M5 adds a Prompt Registry and a Tool Registry that agents reference. A published agent version is immutable (ADR-0007) and executions must be reproducible, so a reference that silently changes meaning (`latest`) would break that guarantee. Operators must still be able to restrict what runs, including for agents published earlier.

## Decision
- **Prompts and tools are versioned like agents**: stable identity (immutable key; a tool also has an immutable kind), numbered versions, the DRAFT, PUBLISHED, ARCHIVED lifecycle, optimistic revisions, one draft at a time, immutable once published. The lifecycle enum and transitions move to a shared `domain/lifecycle.py` and are re-exported, so M2 code and imports are unchanged. Prompt and tool aggregates are separate from `Agent`; no generic "artifact" base class.
- **Exact pins.** A reference is `{key, version}`. There is no `latest`. Pins are checked at **publish** of the agent version (the pin must resolve to a published version); drafts may hold unresolved pins so artifacts can be authored in any order.
- **Archiving blocks new references only.** An archived prompt or tool version cannot be newly pinned, but agent versions that already pin it keep executing, so archiving never silently breaks a published agent.
- **A pin is a candidate capability, not a grant that outlives operator policy.** Before every dispatch the *current* settings are applied (kind enabled, connection present, approval flag, invocation, size, time and rendered-size limits), including for older published agents. Operators restrict at any time; they cannot redirect a pin to something else.
- **Prompt references live inside the `llm` `runtime_config`** (`prompt: {key, version, variables}`, exactly one of it and `instructions`); **tool references are a runtime-agnostic `AgentConfig.tools`**, because Python agents and, in M6, supervisors use them as well. Prompt text is resolved asynchronously at execution by a `PromptResolver` inside the runtime, so the synchronous `RuntimeProvider.create_runtime` and the `AgentRuntime` protocol are unchanged.
- **`config_schema_version` is 2 only when `tools` is non-empty**, so a configuration using neither tools nor a prompt reference is identical to v0.4.0 and existing M4 inline configurations run unchanged on M5. `llm_config_version` stays 1 because the `prompt` field is additive, but that is not a compatibility promise: a configuration with a prompt reference requires an M5-aware runtime whatever its outer schema version (a v0.4.0 runtime refuses the unknown field rather than ignoring it).
- **Inline instructions are preserved**: a configuration with `instructions` behaves and is sent to providers exactly as in v0.4.0.
- **Prompt engine**: a strict `{{name}}` substitution with declared, typed, bounded variables; no Jinja or any expression language (no server-side template injection surface); values are never re-scanned. System-template variables accept only constants bound in the pinned configuration; runtime input never enters the system role.
- **No new execution column for prompts**: the prompt a run used follows from the immutable pinned agent version recorded in history.

## Consequences
+ Executions are reproducible; publishing a new prompt or tool version changes nothing until an agent is republished.
+ Operators keep control after publication; M6 reuses the same pin-and-resolve pattern for specialist agents.
+ Existing agents, histories and configurations are untouched.
- Updating a prompt means publishing a new agent version.
- Pins held by archived artifacts keep working, so removing a capability for good needs an operator restriction, not archiving; a hard revoke is later work.
- Draft pins can be unresolved until publish, so some errors appear only at publish.
