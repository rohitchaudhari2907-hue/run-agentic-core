# ADR-0003: Provider-independent asynchronous AgentRuntime port

Status: Accepted (M1)

## Context
The framework must support OpenAI, Anthropic, Bedrock and a mock runtime, and keep orchestration independent of model providers.

## Decision
`application.ports.AgentRuntime` is a `typing.Protocol` with one method: `async execute(definition, agent_input, context) -> AgentResult`. Inputs and outputs are domain dataclasses; `ExecutionContext` is an immutable per-execution object (execution ID, correlation ID, deadline, read-only metadata) that can gain optional fields later. Implementations must be stateless per execution, safe for concurrent use and must let `CancelledError` propagate. `ExecuteAgentUseCase` enforces the deadline and normalises failures to domain errors. There is no registry or factory yet; they are introduced in M2.

## Consequences
+ Vendor SDKs stay in `infrastructure`; tests use fakes.
+ Structural typing: adapters need no base class.
− The contract will evolve (streaming, tool calls, structured output) and must be extended compatibly.
