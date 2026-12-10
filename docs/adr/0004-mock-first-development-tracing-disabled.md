# ADR-0004: Mock-first development, external tracing disabled

Status: Accepted (M1)

## Context
OpenAI billing is deferred to the first live-integration milestone, and CLAUDE.md forbids enabling external telemetry containing sensitive data without approval.

## Decision
Develop against `MockAgentRuntime` (deterministic, offline). The foundation imports no vendor SDK (verified by a test). `RUN_AGENTIC_TRACING_ENABLED` defaults to `false` and validation rejects `true` until tracing is designed and approved. `.env.example` sets `OPENAI_AGENTS_DISABLE_TRACING=1` as defence in depth. FastAPI installs the inert `opentelemetry-api` package as a dependency; no SDK or exporter is present, so nothing is emitted.

## Consequences
+ No cost, secrets or data egress during development.
− Live-provider behaviour (latency, errors, token usage) is untested until its milestone.
