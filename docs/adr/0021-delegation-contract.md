# ADR-0021: Delegation contract: pins, execution and availability

Status: Accepted (M6 Phase 0)

## Context
M2 reserved the `supervisor` and `specialist` roles. ADR-0018 established exact pins for prompts and tools and said M6 would reuse the pattern for specialists. ADR-0007 says archived agents never execute. ADR-0016 reserved the OpenAI Agents SDK for tools and handoffs.

## Decision
- **Exact pins.** `AgentConfig.delegates` holds `{key, version}` pins, resolved at publication to published `specialist` or `supervisor` versions; `config_schema_version` is 3 only when it is non-empty.
- **Deterministic delegation.** A published `workflow` supervisor or a trusted Python supervisor chooses. A model can influence the choice only through a validated enum in structured output, read by a condition. The multi-turn model tool loop and model-selected delegation are a later roadmap item.
- **One execution path.** `AgentDelegator` runs every delegate through `ExecuteRegisteredAgentUseCase`, so a child is an ordinary execution with its own record, attempts and tool calls. Children inherit the correlation ID; the parent/child link is a durable record.
- **No Agents SDK in orchestration.** Its handoffs run inside the SDK, outside RUN's pins, records, schemas and deadline, and the RUN gateway already serves all providers. The existing SDK fidelity tests and the dependency setup stay as they are. This replaces the sentence in ADR-0016 that kept the SDK for M5 and M6.
- **Availability is checked before each delegation.** Publication validates only the direct pins (and self-reference and depth over the graph); the target of every delegation is validated again when it is about to run. Unlike prompt and tool pins, an **archived** agent or version is refused, following ADR-0007.
- **Operator disablement** (`RUN_AGENTIC_DISABLED_AGENTS`) covers every execution of the key: direct, delegated, handed off and resumed. It does not block publication.
- **Limits:** depth 3, 16 delegations per run, 4 parallel branches, a key once on the call stack. Operator settings are caps: a `workflow` supervisor may lower them with `runtime_config.limits` (`max_depth`, `max_delegations`, `max_parallel`, `max_cost_usd`) and never raise them; the root supervisor's limits apply to its whole tree. The concurrency limit counts delegates that do work (leaves) across the whole tree; a supervisor waiting for its own children holds no place, so nesting cannot deadlock at a cap of one (Phase 3). Python supervisors have no `limits` field.
- **Handoff** is a terminal delegation whose output becomes the supervisor's output.
- **Python supervisors** may delegate with the same records and limits but are not resumable.

## Consequences
+ Runs are reproducible, and an operator can stop any agent without editing published versions.
+ No provider adapter changes.
- Publishing a new specialist version requires a new supervisor version.
- Archiving a specialist breaks the supervisors that pin it, by design.
- A stored configuration with delegates has schema version 3, which v0.5.0 cannot read, without any change of the database revision (specification 006, section 14).
- Routing by free-form model judgement is not available in M6.
