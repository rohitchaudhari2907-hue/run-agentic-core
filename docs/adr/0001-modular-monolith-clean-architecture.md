# ADR-0001: Modular monolith with pragmatic Clean Architecture

Status: Accepted (M1)

## Context
A single engineer is building a framework that must stay maintainable, vendor-independent and testable, with a large planned scope (CLAUDE.md §6).

## Decision
One deployable FastAPI application organised in layers: `api → application → domain`, with `infrastructure` implementing application ports and `core` for cross-cutting concerns. Domain models are stdlib dataclasses; Pydantic is used only at API and configuration boundaries. Dependency injection through FastAPI `Depends`; no DI container.

## Consequences
+ Vendors and persistence can be swapped behind ports; domain and use cases are testable without HTTP.
+ No distributed-systems overhead; modules can be extracted later if needed.
− Some mapping code between API schemas and domain models.
− Layer rules rely on convention and review (no import-linter yet).
